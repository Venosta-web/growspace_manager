"""Unattributed Flow on a running coordinator (#906, ADR-0064 item 10).

Real pump cycles on a real Home Assistant with frozen time, as in
``test_flow_metering``: the pump is a switch that follows its commands, and
each meter is a sensor state the test writes as a meter integration would. A
restart is a new ``DeliveryAttemptStore`` reading what the last one wrote.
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
    CLOSE_SAVE_DELAY_SECONDS,
    DeliveryAttemptStore,
)
from custom_components.growspace_manager.irrigation_coordinator import (
    IrrigationCoordinator,
)
from custom_components.growspace_manager.models import (
    EnvironmentConfig,
    FlowMeter,
    Growspace,
    IrrigationConfig,
    IrrigationZone,
)
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

GROWSPACE_ID = "gs1"
ENTRY_ID = "entry1"
KEY = f"growspace_manager.deliveries_{ENTRY_ID}_{GROWSPACE_ID}"
PUMP = "switch.pump"
SUPPLY_METER = "sensor.supply_total"
ZONE_METER = "sensor.zone_total"
OTHER_METER = "sensor.other_zone_total"
RATE_METER = "sensor.supply_rate"
# 30 s at 10 ml/s: 0.3 L estimated and charged a shot.
SHOT_S = 30
CUMULATIVE = {
    "device_class": "water",
    "state_class": "total_increasing",
    "unit_of_measurement": "L",
}
RATE = {"device_class": "volume_flow_rate", "unit_of_measurement": "L/min"}
TODAY = "2026-11-28"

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
    freezer.move_to(datetime.fromisoformat(f"{TODAY}T09:00:00+00:00"))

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
    growspace = Growspace(
        id=GROWSPACE_ID,
        name="Tent",
        environment_config=EnvironmentConfig(flow_meters=list(meters)),
        irrigation_config=IrrigationConfig(
            irrigation_pump_entity=PUMP,
            irrigation_duration=SHOT_S,
            pump_flow_rate_ml_per_sec=10.0,
        ),
    )
    growspace.irrigation_zones.append(IrrigationZone(id="other", name="Other"))
    return growspace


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
    # The minute tick is what follows the configured meters.
    coordinator._watch_calibration()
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


async def _tick(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, coordinator: Any
) -> None:
    await _after(hass, clock, 60)
    coordinator._watch_calibration()
    await hass.async_block_till_done()


def _flow(coordinator: IrrigationCoordinator) -> dict[str, list[dict[str, Any]]]:
    return {
        meter["entity_id"]: meter["days"]
        for meter in coordinator.calibration_payload()["unattributed_flow"]
    }


def _litres(coordinator: IrrigationCoordinator, meter: str) -> float:
    return sum(day["unattributed_l"] for day in _flow(coordinator)[meter])


async def test_flow_no_shot_explains_is_unattributed_and_nothing_else(
    hass: HomeAssistant, clock: FrozenDateTimeFactory
) -> None:
    """Counted, shown, and never in Dispensed Volume, water use or an alert."""
    hass.states.async_set(SUPPLY_METER, "100.0", CUMULATIVE)
    growspace = _growspace(FlowMeter(SUPPLY_METER, "supply"))
    coordinator = await _start(hass, growspace)

    await _after(hass, clock, 120)
    hass.states.async_set(SUPPLY_METER, "101.5", CUMULATIVE)
    await _tick(hass, clock, coordinator)

    assert coordinator.calibration_payload()["unattributed_flow"] == [
        {
            "entity_id": SUPPLY_METER,
            "placement": "supply",
            "days": [{"date": TODAY, "unattributed_l": 1.5}],
        }
    ]
    dispensed = coordinator._deliveries.dispensed()
    assert (dispensed.cycles, dispensed.liters) == (0, 0)
    assert growspace.water_usage.daily_readings == []
    assert not hass.states.async_all("persistent_notification")
    assert not ir.async_get(hass).issues


async def test_a_shots_own_water_is_its_windows_and_what_follows_is_not(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, mid_shot: list[Any]
) -> None:
    hass.states.async_set(SUPPLY_METER, "100.0", CUMULATIVE)
    mid_shot.append(lambda: hass.states.async_set(SUPPLY_METER, "100.2", CUMULATIVE))
    coordinator = await _start(hass, _growspace(FlowMeter(SUPPLY_METER, "supply")))

    await _shot(hass, coordinator)
    # The end-of-run total, inside the tail.
    await _after(hass, clock, 5)
    hass.states.async_set(SUPPLY_METER, "100.3", CUMULATIVE)
    await _after(hass, clock, 60)
    # Water after the tail ended has no shot to belong to.
    hass.states.async_set(SUPPLY_METER, "100.7", CUMULATIVE)
    await _tick(hass, clock, coordinator)

    (attempt,) = coordinator._deliveries.attempts
    assert attempt.metered_l == pytest.approx(0.3)
    assert _litres(coordinator, SUPPLY_METER) == pytest.approx(0.4)


async def test_a_zone_meter_reading_during_another_zones_shot_is_unattributed(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, mid_shot: list[Any]
) -> None:
    """The supply meter's window is every shot; a zone meter's only its zone's."""
    for meter in (SUPPLY_METER, ZONE_METER, OTHER_METER):
        hass.states.async_set(meter, "10.0", CUMULATIVE)
    mid_shot.extend(
        [
            lambda: hass.states.async_set(SUPPLY_METER, "10.3", CUMULATIVE),
            lambda: hass.states.async_set(ZONE_METER, "10.25", CUMULATIVE),
            # A valve of the other zone letting by.
            lambda: hass.states.async_set(OTHER_METER, "10.05", CUMULATIVE),
        ]
    )
    coordinator = await _start(
        hass,
        _growspace(
            FlowMeter(SUPPLY_METER, "supply"),
            FlowMeter(ZONE_METER, "default"),
            FlowMeter(OTHER_METER, "other"),
        ),
    )

    await _shot(hass, coordinator)
    await _after(hass, clock, 61)
    await _tick(hass, clock, coordinator)

    assert _litres(coordinator, SUPPLY_METER) == 0
    assert _litres(coordinator, ZONE_METER) == 0
    assert _litres(coordinator, OTHER_METER) == pytest.approx(0.05)


async def test_a_rate_meter_is_integrated_outside_its_windows(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, mid_shot: list[Any]
) -> None:
    # A slow leak of 0.6 L/min, then the shot's own 6 L/min.
    hass.states.async_set(RATE_METER, "0.6", RATE)
    mid_shot.append(lambda: hass.states.async_set(RATE_METER, "6.0", RATE))
    coordinator = await _start(hass, _growspace(FlowMeter(RATE_METER, "supply")))

    await _after(hass, clock, 60)
    await _shot(hass, coordinator)
    hass.states.async_set(RATE_METER, "0.0", RATE)
    await _after(hass, clock, 61)
    await _tick(hass, clock, coordinator)

    # The minute before the shot only; the shot ran on its own window, and the
    # meter read nothing after it.
    assert _litres(coordinator, RATE_METER) == pytest.approx(0.6, abs=0.02)


async def test_unattributed_flow_never_holds_a_shot(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, pump: list[str]
) -> None:
    hass.states.async_set(SUPPLY_METER, "0", CUMULATIVE)
    coordinator = await _start(hass, _growspace(FlowMeter(SUPPLY_METER, "supply")))
    hass.states.async_set(SUPPLY_METER, "500", CUMULATIVE)
    await _tick(hass, clock, coordinator)
    assert _litres(coordinator, SUPPLY_METER) == 500

    await _shot(hass, coordinator)

    assert pump == ["turn_on", "turn_off"]
    (attempt,) = coordinator._deliveries.attempts
    assert attempt.charges
    await coordinator.async_unload()


async def test_it_is_kept_seven_days_in_the_delivery_store_across_a_restart(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, hass_storage: dict[str, Any]
) -> None:
    hass.states.async_set(SUPPLY_METER, "0", CUMULATIVE)
    growspace = _growspace(FlowMeter(SUPPLY_METER, "supply"))
    coordinator = await _start(hass, growspace)
    hass.states.async_set(SUPPLY_METER, "2", CUMULATIVE)
    await _tick(hass, clock, coordinator)
    await _after(hass, clock, CLOSE_SAVE_DELAY_SECONDS + 1)

    assert hass_storage[KEY]["data"]["unattributed_flow"] == {
        "days": [{"entity_id": SUPPLY_METER, "date": TODAY, "unattributed_l": 2.0}]
    }
    await coordinator.async_unload()
    restarted = await _start(hass, growspace)
    assert _flow(restarted)[SUPPLY_METER] == [{"date": TODAY, "unattributed_l": 2.0}]

    clock.move_to(datetime.fromisoformat("2026-12-04T12:00:00+00:00"))
    restarted._watch_calibration()
    assert [day["date"] for day in _flow(restarted)[SUPPLY_METER]] == [
        TODAY,
        "2026-12-04",
    ]

    clock.move_to(datetime.fromisoformat("2026-12-05T12:00:00+00:00"))
    restarted._watch_calibration()
    assert [day["date"] for day in _flow(restarted)[SUPPLY_METER]] == [
        "2026-12-04",
        "2026-12-05",
    ]
    await restarted.async_unload()


async def test_an_unreadable_record_starts_again_and_holds_nothing(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, hass_storage: dict[str, Any]
) -> None:
    hass_storage[KEY] = {
        "version": 1,
        "key": KEY,
        "data": {
            "growspace_id": GROWSPACE_ID,
            "attempts": [],
            "unattributed_flow": {"days": "garbage"},
        },
    }

    coordinator = await _start(hass, _growspace(FlowMeter(SUPPLY_METER, "supply")))

    assert not coordinator._deliveries.unreadable
    assert _flow(coordinator) == {SUPPLY_METER: []}


async def test_meters_are_followed_as_configured_and_dropped_on_unload(
    hass: HomeAssistant, clock: FrozenDateTimeFactory
) -> None:
    hass.states.async_set(SUPPLY_METER, "0", CUMULATIVE)
    hass.states.async_set(ZONE_METER, "0", CUMULATIVE)
    growspace = _growspace(FlowMeter(SUPPLY_METER, "supply"))
    coordinator = await _start(hass, growspace)

    growspace.environment_config.flow_meters = [FlowMeter(ZONE_METER, "default")]
    await _tick(hass, clock, coordinator)
    hass.states.async_set(SUPPLY_METER, "3", CUMULATIVE)
    hass.states.async_set(ZONE_METER, "1", CUMULATIVE)
    await _tick(hass, clock, coordinator)

    assert set(_flow(coordinator)) == {ZONE_METER}
    assert _litres(coordinator, ZONE_METER) == 1
    # A meter no longer configured is no longer read; its days age out.
    assert (
        sum(
            day.liters
            for day in coordinator._deliveries.unattributed_flow.days
            if day.entity_id == SUPPLY_METER
        )
        == 0
    )

    await coordinator.async_unload()
    hass.states.async_set(ZONE_METER, "4", CUMULATIVE)
    await hass.async_block_till_done()

    assert _litres(coordinator, ZONE_METER) == 1


async def test_a_meter_the_window_cannot_open_on_still_counts_nothing_twice(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, mid_shot: list[Any]
) -> None:
    """A Metering Window that fails to open leaves its shot's water unattributed."""
    hass.states.async_set(SUPPLY_METER, "0", CUMULATIVE)
    mid_shot.append(lambda: hass.states.async_set(SUPPLY_METER, "0.3", CUMULATIVE))
    coordinator = await _start(hass, _growspace(FlowMeter(SUPPLY_METER, "supply")))

    with patch(
        "custom_components.growspace_manager.irrigation_coordinator.start_metering",
        side_effect=RuntimeError("boom"),
    ):
        await _shot(hass, coordinator)
    await _tick(hass, clock, coordinator)

    (attempt,) = coordinator._deliveries.attempts
    assert attempt.metered_l is None
    assert _litres(coordinator, SUPPLY_METER) == pytest.approx(0.3)


async def test_a_meter_removed_from_home_assistant_breaks_the_chain(
    hass: HomeAssistant, clock: FrozenDateTimeFactory
) -> None:
    """Whatever it read while it was gone is not counted; nothing is guessed."""
    hass.states.async_set(SUPPLY_METER, "100", CUMULATIVE)
    coordinator = await _start(hass, _growspace(FlowMeter(SUPPLY_METER, "supply")))

    hass.states.async_remove(SUPPLY_METER)
    await _after(hass, clock, 60)
    hass.states.async_set(SUPPLY_METER, "140", CUMULATIVE)
    await _after(hass, clock, 60)
    hass.states.async_set(SUPPLY_METER, "141", CUMULATIVE)
    await _tick(hass, clock, coordinator)

    assert _litres(coordinator, SUPPLY_METER) == 1


async def test_a_meter_reporting_the_same_total_on_a_new_day_marks_it_watched(
    hass: HomeAssistant, clock: FrozenDateTimeFactory
) -> None:
    """A report is a reading even when nothing changed: that day read 0 L."""
    hass.states.async_set(SUPPLY_METER, "100", CUMULATIVE)
    coordinator = await _start(hass, _growspace(FlowMeter(SUPPLY_METER, "supply")))

    clock.move_to(datetime.fromisoformat("2026-11-29T08:00:00+00:00"))
    hass.states.async_set(SUPPLY_METER, "100", CUMULATIVE)
    await hass.async_block_till_done()

    assert _flow(coordinator)[SUPPLY_METER] == [
        {"date": TODAY, "unattributed_l": 0.0},
        {"date": "2026-11-29", "unattributed_l": 0.0},
    ]


async def test_a_meter_that_cannot_be_followed_leaves_the_tick_running(
    hass: HomeAssistant, clock: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Evidence only: the calibration watch goes on without it."""
    coordinator = await _start(hass, _growspace(FlowMeter(SUPPLY_METER, "supply")))

    with patch.object(
        coordinator._unattributed_flow, "follow", side_effect=RuntimeError("boom")
    ):
        coordinator._watch_calibration()

    assert "Could not follow the flow meters of growspace gs1" in caplog.text
    assert coordinator.calibration_payload()["tank_pump_disagreement"]["days"] == []


async def test_a_meter_is_read_from_when_it_is_followed_not_before(
    hass: HomeAssistant, clock: FrozenDateTimeFactory
) -> None:
    """A rate held since before anyone watched it is not integrated back."""
    hass.states.async_set(RATE_METER, "6.0", RATE)
    await _after(hass, clock, 600)
    coordinator = await _start(hass, _growspace(FlowMeter(RATE_METER, "supply")))

    await _tick(hass, clock, coordinator)

    # One watched minute at 6 L/min, not the eleven since it last reported.
    assert _litres(coordinator, RATE_METER) == pytest.approx(6.0)


@pytest.mark.parametrize("edge", ["_opened", "_closed"])
async def test_a_window_edge_that_fails_never_reaches_the_attempt(
    hass: HomeAssistant,
    clock: FrozenDateTimeFactory,
    mid_shot: list[Any],
    pump: list[str],
    caplog: pytest.LogCaptureFixture,
    edge: str,
) -> None:
    """Evidence on the pump cycle's own path: the attempt runs and is metered."""
    hass.states.async_set(SUPPLY_METER, "0", CUMULATIVE)
    mid_shot.append(lambda: hass.states.async_set(SUPPLY_METER, "0.3", CUMULATIVE))
    coordinator = await _start(hass, _growspace(FlowMeter(SUPPLY_METER, "supply")))

    with patch.object(
        coordinator._unattributed_flow, edge, side_effect=RuntimeError("boom")
    ):
        await _shot(hass, coordinator)
        await _after(hass, clock, 5)
        hass.states.async_set(SUPPLY_METER, "0.3", CUMULATIVE, force_update=True)
        await _after(hass, clock, 60)

    assert pump == ["turn_on", "turn_off"]
    (attempt,) = coordinator._deliveries.attempts
    assert attempt.metered_l == pytest.approx(0.3)
    assert "Could not" in caplog.text
