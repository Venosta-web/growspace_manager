"""Calibration Confidence and the meter-sourced proposal on a running coordinator.

ADR-0064 items 6, 7 and 13 (#904). Each zone's stage is read off the supply's
Delivery Attempt store on the minute tick; a Disputed zone files its own
Repairs issue, and **Apply** runs through Home Assistant's Repairs flow
manager and writes that zone's rate through Irrigation Change.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.growspace_manager.const import DOMAIN
from custom_components.growspace_manager.delivery_attempt_store import (
    DeliveryAttemptStore,
)
from custom_components.growspace_manager.domain.delivery_attempt import (
    AttemptTrigger,
    DeliveryAttempt,
    MeterEvidence,
    ValveReadback,
)
from custom_components.growspace_manager.irrigation_coordinator import (
    IrrigationCoordinator,
)
from custom_components.growspace_manager.models import (
    EnvironmentConfig,
    Growspace,
    IrrigationConfig,
    IrrigationTank,
)
from custom_components.growspace_manager.models.flow_meter import FlowMeter
from custom_components.growspace_manager.models.irrigation_zone import IrrigationZone
from custom_components.growspace_manager.repairs import calibration_proposal_issue_id
from homeassistant.components.repairs import DOMAIN as REPAIRS_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

GROWSPACE_ID = "gs1"
PUMP = "switch.pump"
VALVE = "switch.bench_valve"
TANK = "sensor.reservoir"
BENCH_METER = "sensor.bench_water"
SUPPLY_METER = "sensor.supply_water"
RATE = 10.0
DEFAULT_ISSUE = f"calibration_proposal_{GROWSPACE_ID}"
BENCH_ISSUE = f"calibration_proposal_{GROWSPACE_ID}__bench"


def _at(day: int, clock: str = "00:00:30") -> datetime:
    return datetime.fromisoformat(f"2026-09-{day:02d}T{clock}+00:00")


def _growspace(
    *, bench: bool = True, meters: list[FlowMeter] | None = None
) -> Growspace:
    growspace = Growspace(
        id=GROWSPACE_ID,
        name="Tent",
        rows=1,
        plants_per_row=2,
        irrigation_config=IrrigationConfig(
            irrigation_pump_entity=PUMP,
            irrigation_duration=60,
            pump_flow_rate_ml_per_sec=RATE,
        ),
        environment_config=EnvironmentConfig(
            irrigation_tanks=[
                IrrigationTank(
                    sensor_entity=TANK,
                    name="Reservoir",
                    volume_liters=100.0,
                    stale_after_minutes=0,
                )
            ],
            flow_meters=meters
            if meters is not None
            else [FlowMeter(BENCH_METER, "bench")],
        ),
    )
    if bench:
        growspace.irrigation_zones = [
            IrrigationZone(
                id="default", cells=[(1, 1)], pump_flow_rate_ml_per_sec=RATE
            ),
            IrrigationZone(
                id="bench",
                name="Bench",
                cells=[(1, 2)],
                valves=[VALVE],
                pump_flow_rate_ml_per_sec=RATE,
            ),
        ]
    return growspace


@pytest.fixture
async def main(hass: HomeAssistant, enable_custom_integrations: None) -> MagicMock:
    """The growspace coordinator, loaded under a config entry the flow can find."""
    await async_setup_component(hass, REPAIRS_DOMAIN, {})
    hass.config.components.add(DOMAIN)
    hass.states.async_set(TANK, "60")
    coordinator = MagicMock()
    coordinator.hass = hass
    coordinator.growspaces = {GROWSPACE_ID: _growspace()}
    coordinator.async_commit = AsyncMock()
    coordinator.async_request_refresh = AsyncMock()
    entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    entry.runtime_data = coordinator
    coordinator.deliveries = DeliveryAttemptStore(hass, entry.entry_id)
    return coordinator


@pytest.fixture
async def irrigation(hass: HomeAssistant, main: MagicMock) -> IrrigationCoordinator:
    entry = MagicMock()
    entry.entry_id = "entry1"
    coordinator = IrrigationCoordinator(hass, entry, GROWSPACE_ID, main)
    await coordinator._async_load_deliveries()
    return coordinator


def _metered(
    coordinator: IrrigationCoordinator,
    ratios: list[float],
    *,
    zone: str = "bench",
    meter: str = BENCH_METER,
    day: int = 27,
) -> None:
    """Deliver one 60 s shot per ratio into ``zone``, metered at ratio × its estimate."""
    zone_model = next(z for z in coordinator.growspace.irrigation_zones if z.id == zone)
    rate = zone_model.pump_flow_rate_ml_per_sec
    attempts = coordinator._deliveries.attempts
    for ratio in ratios:
        on = _at(day, "06:00:00") + timedelta(minutes=10 * len(attempts))
        attempt = (
            DeliveryAttempt.requested(
                attempt_id=f"shot-{len(attempts)}",
                growspace_id=GROWSPACE_ID,
                output=PUMP,
                trigger=AttemptTrigger.SCHEDULE,
                planned_s=60,
                flow_rate_ml_per_sec=rate,
                requested_at=on,
                zone_id=zone,
            )
            .commanded(on)
            .confirmed_on(on, on.date())
        )
        attempt = DeliveryAttempt.from_dict(
            {
                **attempt.as_dict(),
                "valves": [
                    ValveReadback(valve, on, on).as_dict()
                    for valve in zone_model.valves
                ],
            }
        )
        closed = attempt.closed(off_commanded_at=on + timedelta(seconds=60))
        assert closed.estimated_l is not None
        attempts.append(
            closed.metered(
                MeterEvidence(meter, "cumulative_total", "L"),
                closed.estimated_l * ratio,
            )
        )


async def _tick(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    coordinator: IrrigationCoordinator,
    at: datetime | None = None,
) -> None:
    freezer.move_to(at or _at(27, "12:00:00"))
    coordinator._watch_calibration()
    await hass.async_block_till_done()


def _issue(hass: HomeAssistant, issue_id: str = BENCH_ISSUE) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


def _zones(coordinator: IrrigationCoordinator) -> dict[str, dict[str, Any]]:
    return {
        zone["zone_id"]: zone for zone in coordinator.calibration_payload()["zones"]
    }


# ── The calibration block ──────────────────────────────────────────────────


async def test_each_zone_reports_its_stage_and_evidence(
    irrigation: IrrigationCoordinator,
) -> None:
    """The metered zone is judged; the zone no meter sees stays Unverified."""
    _metered(irrigation, [1.02, 0.98, 1.0, 1.05, 0.97])

    assert irrigation.calibration_payload()["zones"] == [
        {
            "zone_id": "default",
            "stage": "unverified",
            "evidence_count": 0,
            "median_ratio": None,
            "meter": None,
        },
        {
            "zone_id": "bench",
            "stage": "verified",
            "evidence_count": 5,
            "median_ratio": 1.0,
            "meter": BENCH_METER,
        },
    ]


async def test_a_supply_meter_judges_every_zone_it_sees(
    hass: HomeAssistant,
    main: MagicMock,
    irrigation: IrrigationCoordinator,
) -> None:
    main.growspaces[GROWSPACE_ID].environment_config.flow_meters = [
        FlowMeter(SUPPLY_METER, "supply")
    ]
    _metered(irrigation, [1.4] * 5, meter=SUPPLY_METER)
    _metered(irrigation, [1.0] * 5, zone="default", meter=SUPPLY_METER)

    zones = _zones(irrigation)

    assert zones["bench"]["stage"] == "disputed"
    assert zones["default"]["stage"] == "verified"


async def test_the_tank_never_moves_a_stage(
    hass: HomeAssistant,
    main: MagicMock,
    freezer: FrozenDateTimeFactory,
    irrigation: IrrigationCoordinator,
) -> None:
    """A raised Tank–Pump Disagreement leaves a meter-less zone Unverified."""
    main.growspaces[GROWSPACE_ID] = _growspace(bench=False, meters=[])
    await _raise_tank_disagreement(hass, freezer, irrigation)
    assert irrigation.calibration_payload()["tank_pump_disagreement"]["state"] == (
        "raised"
    )

    assert _zones(irrigation)["default"]["stage"] == "unverified"


# ── Filing the meter-sourced proposal ──────────────────────────────────────


async def test_a_disputed_zone_files_its_own_fixable_proposal(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    irrigation: IrrigationCoordinator,
) -> None:
    _metered(irrigation, [1.4] * 4)
    await _tick(hass, freezer, irrigation)
    assert _issue(hass) is None

    _metered(irrigation, [1.4])
    await _tick(hass, freezer, irrigation)

    issue = _issue(hass)
    assert issue is not None
    assert issue.is_fixable
    assert issue.translation_key == "calibration_proposal_meter_zone"
    assert issue.translation_placeholders == {
        "growspace": "Tent",
        "zone": "Bench",
        "configured": "10",
        "proposed": "14",
        "evidence_count": "5",
        "median_ratio": "1.40",
        "entity": BENCH_METER,
    }
    assert issue.data == {
        "growspace_id": GROWSPACE_ID,
        "zone_id": "bench",
        "configured_ml_per_sec": RATE,
        "proposed_ml_per_sec": 14.0,
    }
    assert _issue(hass, DEFAULT_ISSUE) is None


async def test_a_meter_ratio_like_a_unit_mix_up_names_the_meter(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    irrigation: IrrigationCoordinator,
) -> None:
    _metered(irrigation, [0.2642] * 5)
    await _tick(hass, freezer, irrigation)

    issue = _issue(hass)
    assert issue is not None
    assert not issue.is_fixable
    assert issue.translation_key == "calibration_unit_suspect_meter_zone"
    assert issue.translation_placeholders["entity"] == BENCH_METER
    assert issue.translation_placeholders["factor"] == "0.264"


async def test_a_metered_zone_outranks_the_tank(
    hass: HomeAssistant,
    main: MagicMock,
    freezer: FrozenDateTimeFactory,
    irrigation: IrrigationCoordinator,
) -> None:
    """One zone with a meter: a raised disagreement proposes nothing for it."""
    main.growspaces[GROWSPACE_ID] = _growspace(
        bench=False, meters=[FlowMeter(BENCH_METER, "default")]
    )
    _metered(irrigation, [1.0] * 5, zone="default")
    await _raise_tank_disagreement(hass, freezer, irrigation)

    assert _issue(hass, DEFAULT_ISSUE) is None

    _metered(irrigation, [1.3] * 10, zone="default", day=27)
    await _tick(hass, freezer, irrigation, _at(27, "12:00:00"))

    issue = _issue(hass, DEFAULT_ISSUE)
    assert issue is not None
    # The implicit zone is invisible while it is the only one (ADR-0057).
    assert issue.translation_key == "calibration_proposal_meter"
    assert issue.translation_placeholders["entity"] == BENCH_METER


async def test_the_tank_still_speaks_for_one_zone_no_meter_sees(
    hass: HomeAssistant,
    main: MagicMock,
    freezer: FrozenDateTimeFactory,
    irrigation: IrrigationCoordinator,
) -> None:
    main.growspaces[GROWSPACE_ID] = _growspace(bench=False, meters=[])
    await _raise_tank_disagreement(hass, freezer, irrigation)

    issue = _issue(hass, DEFAULT_ISSUE)
    assert issue is not None
    assert issue.translation_key == "calibration_proposal"
    assert issue.data is not None
    assert issue.data["zone_id"] == "default"


# ── Apply, reset, and withdrawal ───────────────────────────────────────────


async def test_apply_writes_the_zones_rate_and_resets_its_confidence(
    hass: HomeAssistant,
    main: MagicMock,
    freezer: FrozenDateTimeFactory,
    irrigation: IrrigationCoordinator,
) -> None:
    _metered(irrigation, [1.4] * 5)
    await _tick(hass, freezer, irrigation)
    manager = hass.data[REPAIRS_DOMAIN]["flow_manager"]

    shown = await manager.async_init(DOMAIN, data={"issue_id": BENCH_ISSUE})
    assert shown["step_id"] == "confirm"
    done = await manager.async_configure(shown["flow_id"], {})

    assert done["type"] is FlowResultType.CREATE_ENTRY
    zones = {zone.id: zone for zone in main.growspaces[GROWSPACE_ID].irrigation_zones}
    assert zones["bench"].pump_flow_rate_ml_per_sec == 14.0
    assert zones["default"].pump_flow_rate_ml_per_sec == RATE
    assert _zones(irrigation)["bench"] == {
        "zone_id": "bench",
        "stage": "unverified",
        "evidence_count": 0,
        "median_ratio": None,
        "meter": BENCH_METER,
    }
    await _tick(hass, freezer, irrigation)
    assert _issue(hass) is None


async def test_a_zone_rate_changed_since_the_proposal_is_not_applied(
    hass: HomeAssistant,
    main: MagicMock,
    freezer: FrozenDateTimeFactory,
    irrigation: IrrigationCoordinator,
) -> None:
    _metered(irrigation, [1.4] * 5)
    await _tick(hass, freezer, irrigation)
    manager = hass.data[REPAIRS_DOMAIN]["flow_manager"]
    shown = await manager.async_init(DOMAIN, data={"issue_id": BENCH_ISSUE})
    main.growspaces[GROWSPACE_ID].irrigation_zones[1].pump_flow_rate_ml_per_sec = 12.0

    done = await manager.async_configure(shown["flow_id"], {})

    assert done["type"] is FlowResultType.ABORT
    assert done["reason"] == "proposal_stale"


async def test_a_proposal_for_a_zone_that_is_gone_is_withdrawn(
    hass: HomeAssistant,
    main: MagicMock,
    freezer: FrozenDateTimeFactory,
    irrigation: IrrigationCoordinator,
) -> None:
    """Applying finds no zone; the next tick drops the issue of a removed zone."""
    _metered(irrigation, [1.4] * 5)
    await _tick(hass, freezer, irrigation)
    manager = hass.data[REPAIRS_DOMAIN]["flow_manager"]
    shown = await manager.async_init(DOMAIN, data={"issue_id": BENCH_ISSUE})
    growspace = main.growspaces[GROWSPACE_ID]
    growspace.irrigation_zones = growspace.irrigation_zones[:1]

    done = await manager.async_configure(shown["flow_id"], {})

    assert done["type"] is FlowResultType.ABORT
    assert done["reason"] == "zone_missing"
    assert _issue(hass) is None


async def test_a_removed_zones_standing_issue_is_withdrawn_on_the_tick(
    hass: HomeAssistant,
    main: MagicMock,
    freezer: FrozenDateTimeFactory,
    irrigation: IrrigationCoordinator,
) -> None:
    _metered(irrigation, [1.4] * 5)
    await _tick(hass, freezer, irrigation)
    assert _issue(hass) is not None
    growspace = main.growspaces[GROWSPACE_ID]
    growspace.irrigation_zones = growspace.irrigation_zones[:1]

    await _tick(hass, freezer, irrigation)

    assert _issue(hass) is None


async def test_ignore_holds_until_the_zone_leaves_disputed_then_files_afresh(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    irrigation: IrrigationCoordinator,
) -> None:
    _metered(irrigation, [1.4] * 5)
    await _tick(hass, freezer, irrigation)
    ir.async_ignore_issue(hass, DOMAIN, BENCH_ISSUE, True)

    _metered(irrigation, [1.4])
    await _tick(hass, freezer, irrigation)
    issue = _issue(hass)
    assert issue is not None
    assert issue.dismissed_version is not None
    assert issue.translation_placeholders["evidence_count"] == "6"

    _metered(irrigation, [1.0] * 10)
    await _tick(hass, freezer, irrigation)
    assert _zones(irrigation)["bench"]["stage"] == "verified"
    assert _issue(hass) is None

    _metered(irrigation, [1.4] * 10)
    await _tick(hass, freezer, irrigation)
    refiled = _issue(hass)
    assert refiled is not None
    assert refiled.dismissed_version is None


def test_the_implicit_zone_keeps_the_growspace_issue_id() -> None:
    """A tank-sourced issue filed before zones had proposals stays the same issue."""
    assert calibration_proposal_issue_id(GROWSPACE_ID) == DEFAULT_ISSUE
    assert calibration_proposal_issue_id(GROWSPACE_ID, "default") == DEFAULT_ISSUE
    assert calibration_proposal_issue_id(GROWSPACE_ID, "bench") == BENCH_ISSUE


async def test_a_proposal_filed_before_zones_applies_to_the_implicit_zone(
    hass: HomeAssistant,
    main: MagicMock,
) -> None:
    """Its data names no zone, so it can only have been for the implicit one."""
    main.growspaces[GROWSPACE_ID] = _growspace(bench=False, meters=[])
    ir.async_create_issue(
        hass,
        DOMAIN,
        DEFAULT_ISSUE,
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="calibration_proposal",
        data={
            "growspace_id": GROWSPACE_ID,
            "configured_ml_per_sec": RATE,
            "proposed_ml_per_sec": 15.0,
        },
    )
    manager = hass.data[REPAIRS_DOMAIN]["flow_manager"]

    shown = await manager.async_init(DOMAIN, data={"issue_id": DEFAULT_ISSUE})
    done = await manager.async_configure(shown["flow_id"], {})

    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert main.growspaces[GROWSPACE_ID].default_zone.pump_flow_rate_ml_per_sec == 15.0


# ── Helpers that raise the tank's side ─────────────────────────────────────


async def _raise_tank_disagreement(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    coordinator: IrrigationCoordinator,
) -> None:
    """Two days on which the tank dropped 1.5 × what the pump delivered."""
    await _tick(hass, freezer, coordinator, _at(24, "10:00:00"))
    for day in (25, 26):
        on = _at(day, "08:00:00")
        coordinator._deliveries.attempts.append(
            DeliveryAttempt.requested(
                attempt_id=f"tank-shot-{day}",
                growspace_id=GROWSPACE_ID,
                output=PUMP,
                trigger=AttemptTrigger.SCHEDULE,
                planned_s=800,
                flow_rate_ml_per_sec=RATE,
                requested_at=on,
            )
            .commanded(on)
            .confirmed_on(on, on.date())
            .closed(off_commanded_at=on + timedelta(seconds=800))
        )
        coordinator.growspace.environment_config.irrigation_tanks[
            0
        ].water_history.events.append(
            {
                "timestamp": _at(day, "08:30:00").isoformat(),
                "event_type": "consumption",
                "pct_delta": -12.0,
                "liters": 12.0,
            }
        )
    await _tick(hass, freezer, coordinator, _at(27))
