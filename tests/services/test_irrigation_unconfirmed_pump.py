"""Every pump command is read back, and a disagreement fails closed (#785).

The pump here is a scripted fake switch on a clock only the test advances: it
reports ON and OFF a chosen number of seconds after each command, or never, or
refuses the command outright. The OFF readback is the real one, with its real
1 s / 0.5 s / 6 s window, so these tests measure the timing the issue specifies
rather than a stub's.
"""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from freezegun import freeze_time
import pytest

from custom_components.growspace_manager import actuator_driver
from custom_components.growspace_manager.const import DOMAIN
from custom_components.growspace_manager.domain.delivery_attempt import (
    AttemptOutcome,
    DeliveryAttempt,
)
from custom_components.growspace_manager.domain.irrigation_safety import (
    FaultRecord,
    SafetyReason,
)
from custom_components.growspace_manager.irrigation_coordinator import (
    OFF_RETRY_INTERVAL,
    IrrigationCoordinator,
)
from custom_components.growspace_manager.irrigation_safety_store import (
    IrrigationSafetyStore,
)
from custom_components.growspace_manager.models import Growspace, IrrigationConfig
from custom_components.growspace_manager.reliability_store import (
    AbortCause,
    ReliabilityCounter,
    ReliabilityStore,
    aborted,
    automated_seconds,
    inhibited,
    skipped,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

GROWSPACE_ID = "test_growspace"
ENTRY_ID = "test_entry_id"
PUMP = "switch.irrigation_pump"
FLOW_ML_PER_SEC = 100.0
START_TIME = "2026-01-12 12:00:00"
ON_WAIT = 10.0
_COORDINATOR = "custom_components.growspace_manager.irrigation_coordinator"


@dataclass
class FakeSwitch:
    """A pump that reports each commanded state after a scripted delay.

    ``on_after`` / ``off_after`` are the seconds between a command and the
    report; ``None`` means the report never comes. ``on_error`` / ``off_error``
    make that command raise instead of being accepted. ``state`` is what it reports
    before any command.
    """

    on_after: float | None = 0.0
    off_after: float | None = 0.0
    on_error: Exception | None = None
    off_error: Exception | None = None
    now: float = 0.0
    state: str = "off"
    pending: list[tuple[float, str]] = field(default_factory=list)
    commands: list[tuple[float, str]] = field(default_factory=list)

    def advance(self, seconds: float) -> None:
        """Move the clock, delivering every report that falls due."""
        self.now += seconds
        for due, state in sorted(self.pending):
            if due <= self.now:
                self.state = state
        self.pending = [(due, s) for due, s in self.pending if due > self.now]

    def command(self, service: str) -> None:
        """Receive turn_on / turn_off."""
        self.commands.append((self.now, service))
        error = self.on_error if service == "turn_on" else self.off_error
        if error is not None:
            raise error
        delay = self.on_after if service == "turn_on" else self.off_after
        target = "on" if service == "turn_on" else "off"
        # A new command supersedes a report still in flight for the old one.
        self.pending = []
        if delay is not None:
            self.pending.append((self.now + delay, target))
        self.advance(0)


@pytest.fixture
def coordinator() -> IrrigationCoordinator:
    """Build a coordinator over a growspace with a known pump flow rate."""
    hass = MagicMock(spec=HomeAssistant)
    type(hass).loop = property(lambda self: asyncio.get_running_loop())
    hass.services = AsyncMock()
    hass.bus = MagicMock()
    hass.states = MagicMock()
    hass.data = {DOMAIN: {}}

    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = ENTRY_ID
    entry.options = {}

    main = MagicMock()
    main.growspaces = {
        GROWSPACE_ID: Growspace(
            id=GROWSPACE_ID,
            name="Test Growspace",
            irrigation_config=IrrigationConfig(
                irrigation_pump_entity=PUMP,
                pump_flow_rate_ml_per_sec=FLOW_ML_PER_SEC,
            ),
        )
    }
    main.async_commit = AsyncMock()
    main.async_project_water = AsyncMock()
    safety = IrrigationSafetyStore.__new__(IrrigationSafetyStore)
    safety.overrides = {}
    safety._override_timers = {}
    safety._override_listeners = []
    safety.faults = {}
    safety.emergency_stops = {}
    safety.controls = {GROWSPACE_ID: {"automation": True, "irrigation_armed": True}}
    safety.ledger = deque(maxlen=500)
    safety.pending_facts = []
    safety.project_pending = None
    safety._write_lock = asyncio.Lock()
    safety.unreadable = False
    safety._store = MagicMock()
    safety._store.async_save = AsyncMock()
    main.irrigation_safety = safety
    entry.runtime_data = main

    return IrrigationCoordinator(hass, entry, GROWSPACE_ID, main)


@dataclass
class CycleRun:
    """What one or more cycles did."""

    slept: list[float]
    record_water: AsyncMock
    retry_ticks: list[Any]
    services: list[tuple[str, str]]
    latched_at: list[float]


async def _run_cycles(
    coordinator: IrrigationCoordinator,
    switch: FakeSwitch,
    *,
    cycles: int = 1,
    duration: int = 30,
    during_cycle: Callable[[], None] | None = None,
    manual: bool = False,
    then: Callable[[], Awaitable[None]] | None = None,
) -> CycleRun:
    """Run scheduled irrigation cycles against ``switch`` and a fake clock."""
    record_water = AsyncMock()
    slept: list[float] = []
    retry_ticks: list[Any] = []
    services: list[tuple[str, str]] = []
    latched_at: list[float] = []

    with freeze_time(START_TIME) as clock:

        def advance(seconds: float) -> None:
            clock.tick(seconds)
            switch.advance(seconds)

        async def fake_sleep(seconds: float) -> None:
            slept.append(seconds)
            if during_cycle is not None and seconds == duration:
                during_cycle()
            advance(seconds)

        async def fake_on_wait(
            entity_id: str, target_state: str, timeout: float = ON_WAIT
        ) -> bool:
            # The event-driven ON wait: returns as soon as ON is reported.
            if switch.state == target_state:
                return True
            due = [d for d, s in switch.pending if s == target_state]
            if due and due[0] - switch.now <= timeout:
                advance(due[0] - switch.now)
                return True
            advance(timeout)
            return False

        async def fake_service_call(domain: str, service: str, *_a, **_k) -> None:
            services.append((domain, service))
            if domain == "switch":
                switch.command(service)

        coordinator.hass.services.async_call = AsyncMock(side_effect=fake_service_call)
        coordinator.hass.states.get.side_effect = lambda entity_id: (
            SimpleNamespace(state=switch.state) if entity_id == PUMP else None
        )
        real_latch = coordinator._latch_fault

        async def timed_latch(*args: Any) -> bool:
            latched_at.append(switch.now)
            return await real_latch(*args)

        with (
            patch("asyncio.sleep", new=fake_sleep),
            patch(
                f"{_COORDINATOR}.async_confirm_state",
                new=actuator_driver.async_confirm_state,
            ),
            patch(f"{_COORDINATOR}.async_call_later", return_value=lambda: None),
            patch(
                f"{_COORDINATOR}.async_track_time_interval",
                side_effect=lambda _h, action, interval: (
                    retry_ticks.append((action, interval)) or (lambda: None)
                ),
            ),
            patch.object(coordinator, "_async_wait_for_switch_state", new=fake_on_wait),
            patch.object(coordinator, "_async_record_pump_water", new=record_water),
            patch.object(coordinator, "_async_spawn_settling_report", MagicMock()),
            patch.object(coordinator, "_latch_fault", new=timed_latch),
            patch("homeassistant.helpers.issue_registry.async_create_issue"),
        ):
            for _ in range(cycles):
                await coordinator._run_pump_cycle(
                    "irrigation",
                    PUMP,
                    duration,
                    {"time": "10:00:00", "manual": manual},
                )
            if then is not None:
                await then()

    return CycleRun(slept, record_water, retry_ticks, services, latched_at)


def _liters(seconds: float) -> float:
    """Litres a pump at the fixture's flow rate delivers in ``seconds``."""
    return seconds * FLOW_ML_PER_SEC / 1000.0


def _window_seconds(attempt: DeliveryAttempt) -> tuple[float, float | None]:
    """The attempt's not-delivered window, as seconds from the ON command."""
    window = attempt.not_delivered_window
    assert window is not None
    start, end = window
    assert start == attempt.on_commanded_at
    return 0.0, None if end is None else (end - start).total_seconds()


def _not_delivered(coordinator: IrrigationCoordinator) -> list[dict[str, Any]]:
    store = coordinator._safety_store
    assert store is not None
    return [row for row in store.ledger if row["action"] == "cycle_not_delivered"]


def _turn_ons(run: CycleRun) -> int:
    return run.services.count(("switch", "turn_on"))


def _reliability_for(coordinator: IrrigationCoordinator) -> ReliabilityStore:
    """Attach an in-memory reliability store to the scripted pump."""
    reliability = ReliabilityStore.__new__(ReliabilityStore)
    reliability._hass = coordinator.hass
    reliability._entry_id = ENTRY_ID
    reliability._data = {}
    reliability._pruned = {}
    reliability.unreadable = False
    reliability._store = MagicMock()
    coordinator._main_coordinator.reliability = reliability
    return reliability


def _counters(reliability: ReliabilityStore) -> dict[str, Any]:
    return reliability.snapshot(GROWSPACE_ID)["lifetime"]


@pytest.mark.parametrize(
    ("switch", "expected"),
    [
        (
            FakeSwitch(),
            {
                ReliabilityCounter.FIRED: 1,
                ReliabilityCounter.COMPLETED_VERIFIED: 1,
                ReliabilityCounter.ESTIMATED_WATER_L: _liters(30),
                automated_seconds(PUMP): 30,
            },
        ),
        (
            FakeSwitch(on_error=HomeAssistantError("relay refused")),
            {ReliabilityCounter.COMMAND_FAILURE_ON: 1},
        ),
        (FakeSwitch(on_after=None), {ReliabilityCounter.ON_UNCONFIRMED: 1}),
        (
            FakeSwitch(off_after=None),
            {
                ReliabilityCounter.OFF_UNCONFIRMED: 1,
                ReliabilityCounter.COMPLETED_UNVERIFIED: 1,
                ReliabilityCounter.FAULT_LATCHED: 1,
            },
        ),
        (
            FakeSwitch(off_error=HomeAssistantError("relay refused")),
            {
                ReliabilityCounter.COMMAND_FAILURE_OFF: 1,
                ReliabilityCounter.OFF_UNCONFIRMED: 1,
            },
        ),
    ],
)
async def test_reliability_counts_pump_effect_paths(
    coordinator: IrrigationCoordinator, switch: FakeSwitch, expected: dict[str, float]
) -> None:
    """Each observed command and readback outcome has one durable counter."""
    reliability = _reliability_for(coordinator)
    await _run_cycles(coordinator, switch)
    counters = _counters(reliability)
    assert counters[ReliabilityCounter.REQUESTED] == 1
    for key, value in expected.items():
        assert counters[key] == value


async def test_reliability_water_is_the_booked_pump_cycle_estimate(
    coordinator: IrrigationCoordinator,
) -> None:
    """The evidence books the same Pump-Cycle Water Estimate as water usage."""
    reliability = _reliability_for(coordinator)
    run = await _run_cycles(coordinator, FakeSwitch())
    (booked,) = run.record_water.await_args.args
    assert _counters(reliability)[ReliabilityCounter.ESTIMATED_WATER_L] == booked


async def test_reliability_manual_cycle_is_not_automated_runtime(
    coordinator: IrrigationCoordinator,
) -> None:
    """A manual run fires and completes, but is not automated runtime."""
    reliability = _reliability_for(coordinator)
    await _run_cycles(coordinator, FakeSwitch(), manual=True)
    counters = _counters(reliability)
    assert counters[ReliabilityCounter.COMPLETED_VERIFIED] == 1
    assert automated_seconds(PUMP) not in counters


async def test_reliability_off_retries_are_not_command_failures(
    coordinator: IrrigationCoordinator,
) -> None:
    """Only the stop attempt counts a refused OFF, not each minute's re-send."""
    reliability = _reliability_for(coordinator)
    run = await _run_cycles(
        coordinator, FakeSwitch(off_error=HomeAssistantError("relay refused"))
    )
    retry, _interval = run.retry_ticks[0]
    for _ in range(3):
        await retry(None)
    assert _counters(reliability)[ReliabilityCounter.COMMAND_FAILURE_OFF] == 1


async def test_reliability_watchdog_and_cycle_count_one_off_mismatch(
    coordinator: IrrigationCoordinator,
) -> None:
    """A watchdog reading the pump its cycle left ON adds no second mismatch."""
    reliability = _reliability_for(coordinator)

    async def watchdog() -> None:
        await coordinator._async_watchdog_off("irrigation", PUMP, None)

    await _run_cycles(coordinator, FakeSwitch(off_after=None), then=watchdog)
    counters = _counters(reliability)
    assert counters[ReliabilityCounter.OFF_UNCONFIRMED] == 1
    assert counters[ReliabilityCounter.FAULT_LATCHED] == 1


async def test_reliability_marks_the_pump_in_flight_only_while_it_runs(
    coordinator: IrrigationCoordinator,
) -> None:
    """The marker is saved at once on ON and cleared once the cycle closes."""
    reliability = _reliability_for(coordinator)
    seen: list[tuple[str, ...]] = []

    await _run_cycles(
        coordinator,
        FakeSwitch(),
        during_cycle=lambda: seen.append(reliability.active_outputs(GROWSPACE_ID)),
    )

    assert seen == [(PUMP,)]
    assert reliability.active_outputs(GROWSPACE_ID) == ()
    delays = [
        call.args[1] for call in reliability._store.async_delay_save.call_args_list
    ]
    assert 0 in delays


@pytest.mark.parametrize(
    ("hold", "expected"),
    [
        ("automation_off", "automation_off"),
        ("disarmed", "irrigation_disarmed"),
        ("emergency_stop", "emergency_stop"),
        ("fault", "fault"),
    ],
)
async def test_reliability_counts_skip_reason(
    coordinator: IrrigationCoordinator, hold: str, expected: str
) -> None:
    """Operator holds and gate refusals are one skip counter, by reason."""
    reliability = _reliability_for(coordinator)
    safety = coordinator._safety_store
    assert safety is not None
    controls = safety.controls[GROWSPACE_ID]
    if hold == "automation_off":
        controls["automation"] = False
    elif hold == "disarmed":
        controls["irrigation_armed"] = False
    elif hold == "emergency_stop":
        controls["automation"] = False
        safety.emergency_stops[GROWSPACE_ID] = MagicMock()
    else:
        safety.faults[GROWSPACE_ID] = FaultRecord(
            "f1", SafetyReason("fault_x", "stuck", "2026-01-12T12:00:00+00:00"), (PUMP,)
        )

    run = await _run_cycles(coordinator, FakeSwitch())

    assert _turn_ons(run) == 0
    counters = _counters(reliability)
    assert counters[skipped(expected)] == 1
    assert [key for key in counters if key.startswith("irrigation.skipped.")] == [
        skipped(expected)
    ]


async def test_reliability_counts_inhibit_transition_once(
    coordinator: IrrigationCoordinator,
) -> None:
    """Repeated reporting of one inhibited state is one reliability event."""
    reliability = _reliability_for(coordinator)

    await coordinator._record_safety_transition("inhibited", "sensor_stale")
    await coordinator._record_safety_transition("inhibited", "sensor_stale")

    assert _counters(reliability)[inhibited("sensor_stale")] == 1


async def test_reliability_counts_override_before_pump_on(
    coordinator: IrrigationCoordinator,
) -> None:
    """A safety toggle after admission prevents ON and counts an abort."""
    reliability = _reliability_for(coordinator)
    safety = coordinator._safety_store
    assert safety is not None

    async def disable_automation(state: str, _reason: str | None = None) -> None:
        if state == "running":
            safety.controls[GROWSPACE_ID]["automation"] = False

    with patch.object(coordinator, "_record_safety_transition", new=disable_automation):
        run = await _run_cycles(coordinator, FakeSwitch())

    assert _turn_ons(run) == 0
    assert _counters(reliability)[aborted(AbortCause.OVERRIDE)] == 1


@pytest.mark.parametrize("cause", list(AbortCause))
async def test_reliability_counts_interrupted_cycle_cause(
    coordinator: IrrigationCoordinator, cause: AbortCause
) -> None:
    """A started cycle records its cancellation or error cause once."""
    reliability = _reliability_for(coordinator)

    def interrupt() -> None:
        task = asyncio.current_task()
        assert task is not None
        if cause is AbortCause.OVERRIDE:
            coordinator._override_cancelled_tasks.add(task)
        elif cause is AbortCause.WATCHDOG:
            coordinator._watchdog_cancelled_tasks.add(task)
        elif cause is AbortCause.E_STOP:
            safety = coordinator._safety_store
            assert safety is not None
            safety.emergency_stops[GROWSPACE_ID] = MagicMock()
        if cause is AbortCause.ERROR:
            raise ValueError("sensor failed")
        raise asyncio.CancelledError

    await _run_cycles(coordinator, FakeSwitch(), during_cycle=interrupt)

    counters = _counters(reliability)
    assert counters[aborted(cause)] == 1
    assert [key for key in counters if key.startswith("irrigation.aborted.")] == [
        aborted(cause)
    ]
    assert ReliabilityCounter.COMPLETED_VERIFIED not in counters


async def test_confirmed_cycle_is_delivered(
    coordinator: IrrigationCoordinator,
) -> None:
    """A pump that confirms both ways books the whole shot and nothing else."""
    run = await _run_cycles(coordinator, FakeSwitch(on_after=2.0, off_after=0.3))

    assert run.slept[0] == 30
    run.record_water.assert_awaited_once()
    (booked,) = run.record_water.await_args.args
    assert booked == pytest.approx(_liters(30))
    assert coordinator.cycles_today == 1
    assert coordinator.last_cycle_timestamp is not None
    assert not coordinator.controller_snapshot().requires_ack
    assert _not_delivered(coordinator) == []


async def test_slow_pump_off_report_does_not_latch_false_fault(
    coordinator: IrrigationCoordinator,
) -> None:
    """A Zigbee plug that reports OFF 1.6 s late is read back, not faulted."""
    run = await _run_cycles(coordinator, FakeSwitch(off_after=1.6))

    assert not coordinator.controller_snapshot().requires_ack
    assert run.latched_at == []
    # Read at 1.0 and 1.5 (still ON), confirmed at 2.0.
    assert run.slept[1:] == [1.0, 0.5, 0.5]
    assert coordinator.cycles_today == 1


async def test_a_pump_that_never_reports_off_still_latches_and_within_seconds(
    coordinator: IrrigationCoordinator,
) -> None:
    """A switch that refuses OFF latches within 6 s, and no cycle starts after."""
    switch = FakeSwitch(off_after=None)
    run = await _run_cycles(coordinator, switch, cycles=2)

    off_commanded_at = next(t for t, s in switch.commands if s == "turn_off")
    assert run.latched_at == [pytest.approx(off_commanded_at + 6.0)]
    snapshot = coordinator.controller_snapshot()
    assert snapshot.requires_ack
    assert snapshot.reasons[0].code == f"fault_off_unconfirmed:{PUMP}"
    # The second scheduled cycle never commanded the pump.
    assert _turn_ons(run) == 1


async def test_unconfirmed_off_retries_notifies_and_keeps_retrying(
    coordinator: IrrigationCoordinator,
) -> None:
    """OFF is re-sent at once, a notification goes out, and a minute loop starts."""
    run = await _run_cycles(coordinator, FakeSwitch(off_after=None))

    # The cycle's own OFF, then the immediate retry.
    assert run.services.count(("switch", "turn_off")) == 2
    notification = next(
        call.args[2]
        for call in coordinator.hass.services.async_call.await_args_list
        if call.args[:2] == ("persistent_notification", "create")
    )
    assert PUMP in notification["message"]
    assert [interval for _, interval in run.retry_ticks] == [OFF_RETRY_INTERVAL]


async def test_minute_retry_resends_off_until_the_pump_reads_off(
    coordinator: IrrigationCoordinator,
) -> None:
    """Each tick re-sends OFF while the pump is ON and stops once it reads OFF."""
    switch = FakeSwitch(off_after=None)
    run = await _run_cycles(coordinator, switch)
    retry, _interval = run.retry_ticks[0]
    cancelled = MagicMock()
    coordinator._off_retries[PUMP] = cancelled
    services = coordinator.hass.services.async_call

    services.reset_mock()
    await retry(None)
    assert [call.args[1] for call in services.await_args_list] == ["turn_off"]
    cancelled.assert_not_called()

    switch.state = "off"
    services.reset_mock()
    await retry(None)
    services.assert_not_awaited()
    cancelled.assert_called_once()
    assert PUMP not in coordinator._off_retries
    # Reading OFF again re-arms nothing: the fault waits for an acknowledgement.
    assert coordinator.controller_snapshot().requires_ack


async def test_turn_on_raising_is_stopped_read_back_and_not_counted(
    coordinator: IrrigationCoordinator,
) -> None:
    """A refused ON commands OFF, reads it back and books nothing."""
    switch = FakeSwitch(on_error=HomeAssistantError("relay unavailable"))
    run = await _run_cycles(coordinator, switch)

    assert [s for _, s in switch.commands] == ["turn_on", "turn_off"]
    # The OFF readback ran: its first read waited a second.
    assert run.slept == [1.0]
    run.record_water.assert_not_awaited()
    assert coordinator.cycles_today == 0
    assert coordinator.volume_dispensed_today == 0
    assert coordinator.last_cycle_timestamp is None
    (row,) = _not_delivered(coordinator)
    assert row["reason_code"] == "on_command_failed"
    assert row["output"] == PUMP
    assert row["consecutive"] == 1
    assert row["off_confirmed"] is True
    assert "relay unavailable" in row["detail"]
    assert not coordinator.controller_snapshot().requires_ack


async def test_unconfirmed_on_is_stopped_and_not_delivered(
    coordinator: IrrigationCoordinator,
) -> None:
    """ON that never reports within the wait commands OFF and books nothing."""
    switch = FakeSwitch(on_after=None)
    run = await _run_cycles(coordinator, switch)

    assert [s for _, s in switch.commands] == ["turn_on", "turn_off"]
    assert switch.commands[1][0] == pytest.approx(ON_WAIT)
    assert 30 not in run.slept
    run.record_water.assert_not_awaited()
    assert coordinator.cycles_today == 0
    assert coordinator.last_cycle_timestamp is None
    (row,) = _not_delivered(coordinator)
    assert row["reason_code"] == "on_unconfirmed"
    assert not coordinator.controller_snapshot().requires_ack


async def test_an_unconfirmed_cycle_records_its_window_and_charges_nothing(
    coordinator: IrrigationCoordinator,
) -> None:
    """ON commanded at 0, the 10 s wait, OFF read back at the first 1 s read."""
    await _run_cycles(coordinator, FakeSwitch(on_after=None))

    (attempt,) = coordinator._deliveries.attempts
    assert attempt.outcome is AttemptOutcome.NOT_DELIVERED
    assert attempt.reason == "on_unconfirmed"
    assert attempt.charged_l == 0.0
    assert attempt.estimated_l is None
    assert _window_seconds(attempt) == (0.0, pytest.approx(ON_WAIT + 1.0))
    assert coordinator.cycles_today == 0
    assert coordinator.volume_dispensed_today == 0


async def test_the_window_is_at_most_about_sixteen_seconds(
    coordinator: IrrigationCoordinator,
) -> None:
    """A pump slow to read OFF stretches it to the readback's 6 s, and no further."""
    await _run_cycles(
        coordinator, FakeSwitch(state="unavailable", on_after=None, off_after=5.8)
    )

    (attempt,) = coordinator._deliveries.attempts
    _, end = _window_seconds(attempt)
    assert end is not None
    assert ON_WAIT + 5.8 <= end <= 16.0
    assert not coordinator.controller_snapshot().requires_ack


async def test_a_refused_turn_on_is_not_delivered_from_its_command(
    coordinator: IrrigationCoordinator,
) -> None:
    """The command may still have reached the relay, so it has a window too."""
    await _run_cycles(coordinator, FakeSwitch(on_error=HomeAssistantError("gone")))

    (attempt,) = coordinator._deliveries.attempts
    assert attempt.outcome is AttemptOutcome.NOT_DELIVERED
    assert attempt.reason == "on_command_failed"
    assert _window_seconds(attempt) == (0.0, pytest.approx(1.0))


async def test_a_window_whose_off_never_reads_back_stays_open(
    coordinator: IrrigationCoordinator,
) -> None:
    """No OFF readback, no end: the OFF-unconfirmed fault answers for the rest."""
    await _run_cycles(
        coordinator, FakeSwitch(state="unavailable", on_after=None, off_after=None)
    )

    (attempt,) = coordinator._deliveries.attempts
    assert attempt.outcome is AttemptOutcome.NOT_DELIVERED
    assert _window_seconds(attempt) == (0.0, None)
    assert coordinator.controller_snapshot().reasons[0].code == (
        f"fault_off_unconfirmed:{PUMP}"
    )


async def test_third_consecutive_unconfirmed_on_latches_a_fault(
    coordinator: IrrigationCoordinator,
) -> None:
    """N consecutive on_unconfirmed cycles latch; the fault then holds the pump."""
    run = await _run_cycles(coordinator, FakeSwitch(on_after=None), cycles=4)

    assert [row["consecutive"] for row in _not_delivered(coordinator)] == [1, 2, 3]
    snapshot = coordinator.controller_snapshot()
    assert snapshot.requires_ack
    assert snapshot.reasons[0].code == f"fault_on_unconfirmed:{PUMP}"
    assert "3 consecutive cycles" in snapshot.reasons[0].detail
    assert _turn_ons(run) == 3
    # Three not-delivered attempts, none charged, and the fourth held by the fault.
    *undelivered, held = coordinator._deliveries.attempts
    assert [a.outcome for a in undelivered] == [AttemptOutcome.NOT_DELIVERED] * 3
    assert all(a.not_delivered_window is not None for a in undelivered)
    assert held.outcome is AttemptOutcome.SUPPRESSED
    assert coordinator.cycles_today == 0
    assert coordinator.volume_dispensed_today == 0


async def test_repeated_turn_on_refusals_latch_under_their_own_code(
    coordinator: IrrigationCoordinator,
) -> None:
    """The latched code names the last failure's kind."""
    await _run_cycles(
        coordinator, FakeSwitch(on_error=HomeAssistantError("gone")), cycles=3
    )
    assert coordinator.controller_snapshot().reasons[0].code == (
        f"fault_on_command_failed:{PUMP}"
    )


async def test_a_confirmed_cycle_between_resets_the_count(
    coordinator: IrrigationCoordinator,
) -> None:
    """Two failures, a delivered cycle, two failures: never three in a row."""
    await _run_cycles(coordinator, FakeSwitch(on_after=None), cycles=2)
    await _run_cycles(coordinator, FakeSwitch())
    await _run_cycles(coordinator, FakeSwitch(on_after=None), cycles=2)

    assert [row["consecutive"] for row in _not_delivered(coordinator)] == [1, 2, 1, 2]
    assert not coordinator.controller_snapshot().requires_ack
    assert coordinator.cycles_today == 1


async def test_unconfirmed_on_whose_off_also_fails_latches_the_off_fault(
    coordinator: IrrigationCoordinator,
) -> None:
    """An offline pump answers neither command and is held on the OFF one."""
    await _run_cycles(
        coordinator, FakeSwitch(state="unavailable", on_after=None, off_after=None)
    )

    assert coordinator.controller_snapshot().reasons[0].code == (
        f"fault_off_unconfirmed:{PUMP}"
    )
    (row,) = _not_delivered(coordinator)
    assert row["off_confirmed"] is False


async def test_refused_turn_off_latches_when_the_pump_stays_on(
    coordinator: IrrigationCoordinator,
) -> None:
    """A refused OFF is judged by the readback, and this pump is still ON."""
    switch = FakeSwitch(off_error=HomeAssistantError("switch unavailable"))
    await _run_cycles(coordinator, switch)

    assert coordinator.controller_snapshot().reasons[0].code == (
        f"fault_off_unconfirmed:{PUMP}"
    )


async def test_refused_turn_off_is_no_fault_when_the_pump_reads_off(
    coordinator: IrrigationCoordinator,
) -> None:
    """An OFF that errored but landed is what the readback says it is."""
    switch = FakeSwitch(off_error=HomeAssistantError("timed out"))
    original = switch.command

    def lands_then_raises(service: str) -> None:
        if service == "turn_off":
            switch.state = "off"
        original(service)

    switch.command = lands_then_raises  # type: ignore[method-assign]
    await _run_cycles(coordinator, switch)

    assert not coordinator.controller_snapshot().requires_ack


async def test_open_failures_are_counted_without_a_safety_store(
    coordinator: IrrigationCoordinator,
) -> None:
    """A legacy fixture without a store still fails closed and still counts."""
    coordinator._main_coordinator.irrigation_safety = None
    await _run_cycles(coordinator, FakeSwitch(on_after=None), cycles=3)
    assert coordinator._open_failures[PUMP] == 3


def _latched(
    coordinator: IrrigationCoordinator, code: str, outputs: tuple[str, ...]
) -> None:
    store = coordinator._safety_store
    assert store is not None
    store.faults[GROWSPACE_ID] = FaultRecord(
        "f1", SafetyReason(code, "stuck", "2026-01-12T12:00:00+00:00"), outputs
    )


@pytest.mark.parametrize(
    ("code", "pump_state", "resumes"),
    [
        (f"fault_off_unconfirmed:{PUMP}", "on", True),
        (f"fault_watchdog_off_unconfirmed:{PUMP}", "unavailable", True),
        (f"fault_off_unconfirmed:{PUMP}", "off", False),
        (f"fault_on_unconfirmed:{PUMP}", "on", False),
    ],
)
def test_restart_resumes_off_retry_only_for_a_pump_not_reading_off(
    coordinator: IrrigationCoordinator, code: str, pump_state: str, resumes: bool
) -> None:
    """A latched OFF disagreement keeps being stopped across a restart."""
    _latched(coordinator, code, (PUMP,))
    coordinator.hass.states.get.return_value = SimpleNamespace(state=pump_state)
    with patch(
        f"{_COORDINATOR}.async_track_time_interval", return_value=lambda: None
    ) as track:
        coordinator._resume_off_retries()
        coordinator._resume_off_retries()
    assert track.call_count == (1 if resumes else 0)


def test_restart_without_a_fault_starts_no_retry(
    coordinator: IrrigationCoordinator,
) -> None:
    """Nothing latched, nothing to keep stopping."""
    coordinator._resume_off_retries()
    assert coordinator._off_retries == {}


def test_teardown_cancels_off_retries(coordinator: IrrigationCoordinator) -> None:
    """Unloading the coordinator stops its retry loops; a schedule reload does not."""
    cancel = MagicMock()
    coordinator._off_retries[PUMP] = cancel
    coordinator.async_cancel_listeners(cancel_tasks=False)
    cancel.assert_not_called()
    coordinator.async_cancel_listeners(cancel_tasks=True)
    cancel.assert_called_once()
    assert coordinator._off_retries == {}


def test_controller_snapshot_tracks_idle_ready_inhibited_and_running(
    coordinator: IrrigationCoordinator,
) -> None:
    """Transient state and reason codes come from the same cycle gate."""
    assert coordinator.controller_snapshot().state.value == "idle"
    coordinator.growspace.default_zone.irrigation_times = [{"time": "10:00:00"}]
    ready = coordinator.controller_snapshot()
    assert ready.state.value == "ready"
    assert ready.since is None
    coordinator.growspace.irrigation_config.max_cycles_per_day = 0
    inhibited = coordinator.controller_snapshot()
    assert inhibited.state.value == "inhibited"
    assert inhibited.reasons[0].code == "cap_cycles"
    assert (
        coordinator.controller_snapshot().reasons[0].since == inhibited.reasons[0].since
    )
    coordinator._active_events["irrigation"] = {"start": "now", "duration": 5}
    assert coordinator.controller_snapshot().state.value == "running"
