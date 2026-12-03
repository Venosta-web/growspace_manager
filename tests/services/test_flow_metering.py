"""A shot's flow meters are read over its Metering Window (#903, ADR-0064).

Real pump cycles on a real Home Assistant with frozen time: the pump is a
switch that follows its commands, and each meter is a sensor state the test
writes while the shot runs and after it, as a meter integration would.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.growspace_manager.delivery_attempt_store import (
    DeliveryAttemptStore,
)
from custom_components.growspace_manager.domain.delivery_attempt import (
    AttemptOutcome,
    AttemptTrigger,
    DeliveryAttempt,
    MeterAbsence,
    MeterEvidence,
)
from custom_components.growspace_manager.domain.water_aggregation import (
    WaterUseFigures,
    compute_growspace_water,
    record_daily_water,
)
from custom_components.growspace_manager.flow_metering import start_metering
from custom_components.growspace_manager.irrigation_coordinator import (
    IrrigationCoordinator,
)
from custom_components.growspace_manager.models import (
    EnvironmentConfig,
    FlowMeter,
    Growspace,
    IrrigationConfig,
    IrrigationTank,
    IrrigationZone,
)
from custom_components.growspace_manager.services.growspace_facade import (
    GrowspaceFacade,
)
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.util import dt as dt_util

GROWSPACE_ID = "gs1"
ENTRY_ID = "entry1"
PUMP = "switch.pump"
ZONE_METER = "sensor.zone_water_total"
SUPPLY_METER = "sensor.supply_flow"
# 30 s at 10 ml/s: 0.3 L estimated and charged a shot.
SHOT_S = 30
CUMULATIVE = {
    "device_class": "water",
    "state_class": "total_increasing",
    "unit_of_measurement": "L",
}
RATE = {"device_class": "volume_flow_rate", "unit_of_measurement": "L/min"}

_REAL_SLEEP = asyncio.sleep


@pytest.fixture(autouse=True)
async def pump(hass: HomeAssistant) -> list[str]:
    """A switch that reads back whatever it was last told."""
    commands: list[str] = []
    hass.states.async_set(PUMP, "off")

    async def command(call: ServiceCall) -> None:
        commands.append(call.service)
        hass.states.async_set(PUMP, "on" if call.service == "turn_on" else "off")

    hass.services.async_register("switch", "turn_on", command)
    hass.services.async_register("switch", "turn_off", command)
    return commands


@pytest.fixture
def mid_shot() -> list[Callable[[], None]]:
    """What happens halfway through a shot, as the meters report it."""
    return []


@pytest.fixture
def clock(freezer: FrozenDateTimeFactory, mid_shot: list[Callable[[], None]]) -> Any:
    """A shot's sleep takes its seconds on the frozen clock, instantly."""
    freezer.move_to(datetime.fromisoformat("2026-11-28T09:00:00+00:00"))

    async def sleep(seconds: float, *_: Any) -> None:
        if seconds == SHOT_S:
            freezer.tick(seconds / 2)
            for event in mid_shot:
                event()
            freezer.tick(seconds / 2)
        else:
            freezer.tick(seconds)
        await _REAL_SLEEP(0)

    with patch(
        "custom_components.growspace_manager.irrigation_coordinator.asyncio.sleep",
        new=sleep,
    ):
        yield freezer


def _growspace(*meters: FlowMeter) -> Growspace:
    return Growspace(
        id=GROWSPACE_ID,
        name="Tent",
        environment_config=EnvironmentConfig(flow_meters=list(meters)),
        irrigation_config=IrrigationConfig(
            irrigation_pump_entity=PUMP,
            irrigation_duration=SHOT_S,
            pump_flow_rate_ml_per_sec=10.0,
        ),
    )


async def _start(hass: HomeAssistant, growspace: Growspace) -> IrrigationCoordinator:
    main = MagicMock()
    main.growspaces = {GROWSPACE_ID: growspace}
    main.async_commit = AsyncMock()
    main.async_project_water = AsyncMock()
    main.deliveries = DeliveryAttemptStore(hass, ENTRY_ID)
    entry = MagicMock()
    entry.entry_id = ENTRY_ID
    entry.runtime_data = main
    coordinator = IrrigationCoordinator(hass, entry, GROWSPACE_ID, main)
    await coordinator._async_load_deliveries()
    return coordinator


async def _shot(hass: HomeAssistant, coordinator: IrrigationCoordinator) -> None:
    await coordinator._run_pump_cycle("irrigation", PUMP, SHOT_S, {})
    await hass.async_block_till_done()


async def _after(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, seconds: float
) -> None:
    clock.tick(seconds)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


def _only(coordinator: IrrigationCoordinator) -> DeliveryAttempt:
    (attempt,) = coordinator._deliveries.attempts
    return attempt


def _zone_growspace() -> Growspace:
    return _growspace(FlowMeter(ZONE_METER, "default"))


@pytest.mark.parametrize(
    ("tank_present", "all_zones_metered", "count_attempt"),
    [
        (False, True, True),
        (False, False, True),
        (True, True, True),
        (True, False, False),
    ],
)
async def test_a_cumulative_meter_meters_the_shot_after_its_tail(
    hass: HomeAssistant,
    clock: FrozenDateTimeFactory,
    mid_shot: list[Any],
    tank_present: bool,
    all_zones_metered: bool,
    count_attempt: bool,
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    mid_shot.append(lambda: hass.states.async_set(ZONE_METER, "100.2", CUMULATIVE))
    growspace = _zone_growspace()
    if not all_zones_metered:
        growspace.irrigation_zones.append(IrrigationZone(id="other", name="Other"))
    if tank_present:
        growspace.environment_config.irrigation_tanks.append(
            IrrigationTank(sensor_entity="sensor.tank", volume_liters=50)
        )
        hass.states.async_set("sensor.tank", "80")
    coordinator = await _start(hass, growspace)

    await _shot(hass, coordinator)
    # The end-of-run total arrives 5 s after OFF was read back.
    await _after(hass, clock, 5)
    hass.states.async_set(ZONE_METER, "100.35", CUMULATIVE)
    assert _only(coordinator).meter is None

    await _after(hass, clock, 60)

    attempt = _only(coordinator)
    assert attempt.metered_l == pytest.approx(0.35)
    expected_readings = (
        [{"date": "2026-11-28", "liters": 0.35, "source": "metered"}]
        if count_attempt
        else []
    )
    assert growspace.water_usage.daily_readings == expected_readings
    assert growspace.water_usage.total_liters == pytest.approx(
        0.35 if count_attempt else 0
    )
    assert attempt.meter == MeterEvidence(ZONE_METER, "cumulative_total", "L")
    assert attempt.evidence == "metered"
    assert attempt.departure == "within"
    assert attempt.charged_l == pytest.approx(0.35)
    assert coordinator.volume_dispensed_today == pytest.approx(0.35)
    assert coordinator._metering_tail is None


@pytest.mark.parametrize(
    ("reset_during_tail", "trim_previous_day", "today", "cycle", "final_readings"),
    [
        (
            False,
            False,
            0.0,
            0.2,
            [{"date": "2026-11-28", "liters": 0.2, "source": "metered"}],
        ),
        (True, False, 0.0, 0.0, []),
        (
            False,
            True,
            1.0,
            1.2,
            [{"date": "2026-11-29", "liters": 1.0, "source": "manual"}],
        ),
    ],
)
async def test_metered_tail_crossing_midnight_keeps_its_day_unless_reset(
    hass: HomeAssistant,
    clock: FrozenDateTimeFactory,
    reset_during_tail: bool,
    trim_previous_day: bool,
    today: float,
    cycle: float,
    final_readings: list[dict[str, Any]],
) -> None:
    clock.move_to(datetime.fromisoformat("2026-11-28T23:59:10+00:00"))
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    growspace = _zone_growspace()
    growspace.water_usage.max_daily_readings = 1
    coordinator = await _start(hass, growspace)
    await _shot(hass, coordinator)

    if reset_during_tail:
        await GrowspaceFacade(coordinator._main_coordinator).reset_water_tracking(
            growspace.id
        )
    await _after(hass, clock, 10)
    if trim_previous_day:
        record_daily_water(growspace, 1.0, source="manual")
    hass.states.async_set(ZONE_METER, "100.2", CUMULATIVE)
    await _after(hass, clock, 60)

    assert _only(coordinator).metered_l == pytest.approx(0.2)
    assert compute_growspace_water(growspace, []) == WaterUseFigures(
        today=today, cycle=cycle, source="metered"
    )
    assert growspace.water_usage.daily_readings == final_readings


async def test_a_zero_meter_measurement_replaces_a_nonzero_estimate(
    hass: HomeAssistant, clock: FrozenDateTimeFactory
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    growspace = _zone_growspace()
    coordinator = await _start(hass, growspace)
    await _shot(hass, coordinator)
    assert compute_growspace_water(growspace, []) == WaterUseFigures(
        today=0.0, cycle=0.0, source="metered"
    )
    coordinator._main_coordinator.async_water_usage_updated.assert_not_called()
    await _after(hass, clock, 5)
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    await _after(hass, clock, 60)

    coordinator._main_coordinator.async_water_usage_updated.assert_called_once_with(
        growspace.id
    )
    assert _only(coordinator).metered_l == 0.0
    assert growspace.water_usage.total_liters == 0.0
    assert growspace.water_usage.daily_readings == [
        {"date": "2026-11-28", "liters": 0.0, "source": "metered"}
    ]


async def test_a_meter_reading_more_than_the_estimate_raises_the_cap(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, mid_shot: list[Any]
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    mid_shot.append(lambda: hass.states.async_set(ZONE_METER, "101.0", CUMULATIVE))
    coordinator = await _start(hass, _zone_growspace())

    await _shot(hass, coordinator)
    await _after(hass, clock, 2)
    hass.states.async_set(ZONE_METER, "101.2", CUMULATIVE)
    await _after(hass, clock, 60)

    attempt = _only(coordinator)
    assert attempt.metered_l == pytest.approx(1.2)
    assert attempt.departure == "over"
    assert coordinator.volume_dispensed_today == pytest.approx(1.2)


async def test_a_same_value_report_after_off_is_the_reading_that_closes_it(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, mid_shot: list[Any]
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    mid_shot.append(lambda: hass.states.async_set(ZONE_METER, "100.3", CUMULATIVE))
    coordinator = await _start(hass, _zone_growspace())

    await _shot(hass, coordinator)
    await _after(hass, clock, 3)
    hass.states.async_set(ZONE_METER, "100.3", CUMULATIVE)
    await _after(hass, clock, 60)

    assert _only(coordinator).metered_l == pytest.approx(0.3)


async def test_a_cumulative_meter_silent_after_off_is_stale(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, mid_shot: list[Any]
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    mid_shot.append(lambda: hass.states.async_set(ZONE_METER, "100.3", CUMULATIVE))
    coordinator = await _start(hass, _zone_growspace())

    await _shot(hass, coordinator)
    await _after(hass, clock, 61)

    attempt = _only(coordinator)
    assert attempt.metered_l is None
    assert attempt.meter is not None
    assert attempt.meter.absence is MeterAbsence.STALE
    assert coordinator.growspace.water_usage.daily_readings == [
        {"date": "2026-11-28", "liters": 0.3, "source": "pump_estimate"}
    ]
    assert attempt.evidence == "estimated"
    assert attempt.charged_l == pytest.approx(0.3)


async def test_an_unavailable_meter_reads_nothing(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, mid_shot: list[Any]
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    mid_shot.append(
        lambda: hass.states.async_set(ZONE_METER, STATE_UNAVAILABLE, CUMULATIVE)
    )
    coordinator = await _start(hass, _zone_growspace())

    await _shot(hass, coordinator)
    await _after(hass, clock, 2)
    hass.states.async_set(ZONE_METER, "100.3", CUMULATIVE)
    await _after(hass, clock, 60)

    attempt = _only(coordinator)
    assert attempt.metered_l is None
    assert attempt.meter is not None
    assert attempt.meter.absence is MeterAbsence.UNAVAILABLE


async def test_a_meter_that_no_longer_classifies_is_unavailable(
    hass: HomeAssistant, clock: FrozenDateTimeFactory
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", {"unit_of_measurement": "L"})
    coordinator = await _start(hass, _zone_growspace())

    await _shot(hass, coordinator)
    await _after(hass, clock, 61)

    assert _only(coordinator).meter == MeterEvidence(
        ZONE_METER, None, None, MeterAbsence.UNAVAILABLE
    )


async def test_a_removed_meter_entity_is_unavailable(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, mid_shot: list[Any]
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    mid_shot.append(lambda: hass.states.async_remove(ZONE_METER))
    coordinator = await _start(hass, _zone_growspace())

    await _shot(hass, coordinator)
    await _after(hass, clock, 61)

    meter = _only(coordinator).meter
    assert meter is not None
    assert meter.absence is MeterAbsence.UNAVAILABLE


async def test_a_rate_meter_is_integrated_over_the_window(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, mid_shot: list[Any]
) -> None:
    hass.states.async_set(SUPPLY_METER, "0.0", RATE)
    coordinator = await _start(hass, _growspace(FlowMeter(SUPPLY_METER, "supply")))
    # The pump confirms ON; the meter reports 0.6 L/min at once and 0 at OFF.
    mid_shot.append(lambda: hass.states.async_set(SUPPLY_METER, "0.0", RATE))

    with patch.object(
        coordinator,
        "_start_metering",
        side_effect=lambda attempt: _report_then_start(
            hass, coordinator, attempt, "0.6"
        ),
    ):
        await _shot(hass, coordinator)
    await _after(hass, clock, 61)

    attempt = _only(coordinator)
    # 0.6 L/min held for the first 15 s of the shot.
    assert attempt.metered_l == pytest.approx(0.15)
    assert attempt.meter == MeterEvidence(SUPPLY_METER, "rate", "L/min")
    assert attempt.departure == "short"


def _report_then_start(
    hass: HomeAssistant,
    coordinator: IrrigationCoordinator,
    attempt: DeliveryAttempt,
    value: str,
) -> Any:
    metering = IrrigationCoordinator._start_metering(coordinator, attempt)
    hass.states.async_set(SUPPLY_METER, value, RATE)
    return metering


async def test_the_zone_meter_gives_metered_l_and_the_supply_its_own(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, mid_shot: list[Any]
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    hass.states.async_set(SUPPLY_METER, "1.2", RATE)
    mid_shot.append(lambda: hass.states.async_set(ZONE_METER, "100.2", CUMULATIVE))
    mid_shot.append(lambda: hass.states.async_set(SUPPLY_METER, "0.0", RATE))
    growspace = _growspace(
        FlowMeter(SUPPLY_METER, "supply"), FlowMeter(ZONE_METER, "default")
    )
    coordinator = await _start(hass, growspace)

    await _shot(hass, coordinator)
    await _after(hass, clock, 1)
    hass.states.async_set(ZONE_METER, "100.25", CUMULATIVE)
    await _after(hass, clock, 60)

    attempt = _only(coordinator)
    assert attempt.metered_l == pytest.approx(0.25)
    assert attempt.meter is not None
    assert attempt.meter.entity_id == ZONE_METER
    # 1.2 L/min for the 15 s before the supply meter read 0.
    assert attempt.supply_metered_l == pytest.approx(0.3)
    assert attempt.supply_meter == MeterEvidence(SUPPLY_METER, "rate", "L/min")


async def test_the_next_on_command_cuts_the_tail_short(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, mid_shot: list[Any]
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    totals = iter(["100.3", "100.6"])
    mid_shot.append(lambda: hass.states.async_set(ZONE_METER, next(totals), CUMULATIVE))
    coordinator = await _start(hass, _zone_growspace())

    await _shot(hass, coordinator)
    await _after(hass, clock, 4)
    hass.states.async_set(ZONE_METER, "100.3", CUMULATIVE)
    await _after(hass, clock, 4)
    # The next shot is commanded 8 s after OFF, well inside the first's tail.
    await _shot(hass, coordinator)

    first, second = coordinator._deliveries.attempts
    assert first.metered_l == pytest.approx(0.3)
    assert second.meter is None
    assert coordinator._metering_tail is not None

    await _after(hass, clock, 2)
    hass.states.async_set(ZONE_METER, "100.6", CUMULATIVE)
    await _after(hass, clock, 60)

    first, second = coordinator._deliveries.attempts
    assert first.metered_l == pytest.approx(0.3)
    assert second.metered_l == pytest.approx(0.3)


async def test_a_growspace_without_a_meter_stays_estimated(
    hass: HomeAssistant, clock: FrozenDateTimeFactory
) -> None:
    coordinator = await _start(hass, _growspace(FlowMeter(ZONE_METER, "zone-b")))

    await _shot(hass, coordinator)
    await _after(hass, clock, 61)

    attempt = _only(coordinator)
    assert attempt.meter is None
    assert attempt.evidence == "estimated"
    assert coordinator._metering_tail is None


@pytest.mark.parametrize("publish_error", [None, RuntimeError("projection failed")])
async def test_off_never_read_back_reads_nothing(
    hass: HomeAssistant,
    clock: FrozenDateTimeFactory,
    mid_shot: list[Any],
    publish_error: RuntimeError | None,
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    mid_shot.append(lambda: hass.states.async_set(ZONE_METER, "100.3", CUMULATIVE))
    coordinator = await _start(hass, _zone_growspace())

    with (
        patch.object(coordinator, "_async_command_off", AsyncMock(return_value=False)),
        patch.object(coordinator, "_async_off_unconfirmed", AsyncMock()) as off_fault,
        patch.object(
            coordinator._main_coordinator,
            "async_water_usage_updated",
            side_effect=publish_error,
        ),
    ):
        await _shot(hass, coordinator)

    off_fault.assert_awaited_once()

    attempt = _only(coordinator)
    assert attempt.off_confirmed_at is None
    assert attempt.meter is not None
    assert attempt.meter.absence is MeterAbsence.STALE
    assert coordinator._metering_tail is None


async def test_unloading_ends_the_window_where_it_is(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, mid_shot: list[Any]
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    mid_shot.append(lambda: hass.states.async_set(ZONE_METER, "100.3", CUMULATIVE))
    coordinator = await _start(hass, _zone_growspace())

    await _shot(hass, coordinator)
    await _after(hass, clock, 2)
    hass.states.async_set(ZONE_METER, "100.35", CUMULATIVE)
    coordinator.async_cancel_listeners()

    assert coordinator._metering_tail is None
    assert _only(coordinator).metered_l == pytest.approx(0.35)
    hass.states.async_set(ZONE_METER, "109.0", CUMULATIVE)
    await _after(hass, clock, 60)
    assert _only(coordinator).metered_l == pytest.approx(0.35)


async def test_an_aborted_shot_is_metered(
    hass: HomeAssistant, clock: FrozenDateTimeFactory
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    coordinator = await _start(hass, _zone_growspace())
    cut = False

    async def cut_short(seconds: float, *_: Any) -> None:
        nonlocal cut
        if not cut:
            cut = True
            clock.tick(5)
            hass.states.async_set(ZONE_METER, "100.05", CUMULATIVE)
            raise asyncio.CancelledError
        clock.tick(seconds)

    with patch(
        "custom_components.growspace_manager.irrigation_coordinator.asyncio.sleep",
        new=cut_short,
    ):
        await _shot(hass, coordinator)
    await _after(hass, clock, 1)
    hass.states.async_set(ZONE_METER, "100.06", CUMULATIVE)
    await _after(hass, clock, 60)

    attempt = _only(coordinator)
    assert attempt.outcome is AttemptOutcome.ABORTED
    assert attempt.metered_l == pytest.approx(0.06)
    # The cap keeps the plan an aborted shot charged; the reading is below it.
    assert attempt.charged_l == pytest.approx(0.3)


async def test_a_metered_row_that_aged_out_is_not_brought_back(
    hass: HomeAssistant, clock: FrozenDateTimeFactory
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    coordinator = await _start(hass, _zone_growspace())

    await _shot(hass, coordinator)
    coordinator._deliveries.attempts.clear()
    await _after(hass, clock, 61)

    assert coordinator._deliveries.attempts == []


async def test_a_drain_or_an_unconfirmed_request_opens_no_window(
    hass: HomeAssistant,
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    meters = [FlowMeter(ZONE_METER, "default")]
    now = dt_util.utcnow()
    requested = DeliveryAttempt.requested(
        attempt_id="a1",
        growspace_id=GROWSPACE_ID,
        output=PUMP,
        trigger=AttemptTrigger.SCHEDULE,
        planned_s=SHOT_S,
        flow_rate_ml_per_sec=10.0,
        requested_at=now,
    )
    drain = DeliveryAttempt.requested(
        attempt_id="d1",
        growspace_id=GROWSPACE_ID,
        output="switch.drain",
        trigger=AttemptTrigger.DRAIN,
        planned_s=SHOT_S,
        flow_rate_ml_per_sec=None,
        requested_at=now,
    ).confirmed_on(now, now.date())

    assert start_metering(hass, meters, requested) is None
    assert start_metering(hass, meters, drain) is None


async def test_a_meter_that_cannot_be_read_never_stops_the_shot(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, pump: list[str]
) -> None:
    coordinator = await _start(hass, _zone_growspace())

    with patch(
        "custom_components.growspace_manager.irrigation_coordinator.start_metering",
        side_effect=RuntimeError("meter exploded"),
    ):
        await _shot(hass, coordinator)

    attempt = _only(coordinator)
    assert pump == ["turn_on", "turn_off"]
    assert attempt.outcome is AttemptOutcome.COMPLETED
    assert attempt.meter is None


async def test_a_reading_that_cannot_be_used_leaves_the_shot_estimated(
    hass: HomeAssistant, clock: FrozenDateTimeFactory
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    coordinator = await _start(hass, _zone_growspace())

    await _shot(hass, coordinator)
    with patch(
        "custom_components.growspace_manager.flow_metering.metered_liters",
        side_effect=TypeError("unorderable"),
    ):
        await _after(hass, clock, 61)

    attempt = _only(coordinator)
    assert attempt.meter is None
    assert attempt.evidence == "estimated"
    assert coordinator._metering_tail is None


async def test_a_shot_that_could_not_be_closed_stops_reading_its_meters(
    hass: HomeAssistant, clock: FrozenDateTimeFactory
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    coordinator = await _start(hass, _zone_growspace())

    with (
        patch.object(DeliveryAttempt, "closed", side_effect=ValueError("broken")),
        patch(
            "custom_components.growspace_manager.irrigation_coordinator.AttemptMetering.stop",
            autospec=True,
        ) as stop,
    ):
        await _shot(hass, coordinator)

    stop.assert_called_once()
    assert coordinator._metering_tail is None


async def test_an_unclassified_meter_whose_off_was_never_read_back(
    hass: HomeAssistant, clock: FrozenDateTimeFactory
) -> None:
    hass.states.async_set(ZONE_METER, "100.0", {"unit_of_measurement": "L"})
    coordinator = await _start(hass, _zone_growspace())

    with (
        patch.object(coordinator, "_async_command_off", AsyncMock(return_value=False)),
        patch.object(coordinator, "_async_off_unconfirmed", AsyncMock()),
    ):
        await _shot(hass, coordinator)

    assert _only(coordinator).meter == MeterEvidence(
        ZONE_METER, None, None, MeterAbsence.UNAVAILABLE
    )


async def test_the_baseline_is_kept_before_the_confirm_on_write(
    hass: HomeAssistant, clock: FrozenDateTimeFactory
) -> None:
    """A meter that reports while the charge is written still has its baseline."""
    hass.states.async_set(ZONE_METER, "100.0", CUMULATIVE)
    coordinator = await _start(hass, _zone_growspace())
    deliveries = coordinator._deliveries
    charge = deliveries.async_charge

    async def charge_while_the_meter_moves(attempt: DeliveryAttempt) -> None:
        clock.tick(1)
        hass.states.async_set(ZONE_METER, "100.1", CUMULATIVE)
        await charge(attempt)

    with patch.object(deliveries, "async_charge", charge_while_the_meter_moves):
        await _shot(hass, coordinator)
    await _after(hass, clock, 2)
    hass.states.async_set(ZONE_METER, "100.3", CUMULATIVE)
    await _after(hass, clock, 60)

    assert _only(coordinator).metered_l == pytest.approx(0.3)
