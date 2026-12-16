"""Tests for the Irrigation Change write seam."""

from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.growspace_manager.const import (
    ShotSizingMode,
    SteeringMode,
    SubstrateMediaType,
)
from custom_components.growspace_manager.domain.irrigation_zone import (
    apply_effective_irrigation,
    effective_config,
    effective_strategy,
)
from custom_components.growspace_manager.exceptions import GrowspaceNotFoundError
from custom_components.growspace_manager.models import Growspace, SubstrateProfile
from custom_components.growspace_manager.models.types import IrrigationScheduleItem
from custom_components.growspace_manager.services.irrigation_change import (
    IrrigationChange,
    IrrigationChangeError,
    IrrigationChangeOperation,
    async_apply_irrigation_change,
)


def _coordinator(growspace: Growspace) -> SimpleNamespace:
    """Return the effect shell needed by the public Irrigation Change seam."""
    coordinator = SimpleNamespace(
        growspaces={growspace.id: growspace},
        cache=MagicMock(),
        async_commit=AsyncMock(),
        async_request_refresh=AsyncMock(),
        hass=MagicMock(),
    )
    return coordinator


@pytest.mark.parametrize(
    "field",
    [
        "unknown_field",
        "applied_recipe",
        "recipe_applied_at",
        "irrigation_times",
        "drain_times",
        "active_steering_phase",
        "phase_changed_at",
        "detected_lights_on_time",
        "planned_lights_on_time",
        "declared_steering_mode",
    ],
)
@pytest.mark.asyncio
async def test_change_rejects_fields_the_grower_does_not_own(field: str) -> None:
    """Unknown, derived, and runtime-owned fields fail instead of disappearing."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)

    with pytest.raises(IrrigationChangeError, match=field):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.OPTIONS,
                values={field: "replacement"},
            ),
        )

    coordinator.async_commit.assert_not_awaited()
    coordinator.async_request_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_change_atomically_replaces_candidate_state_and_describes_it() -> None:
    """One mixed options change returns canonical immutable changed-field sets."""
    growspace = Growspace(id="tent", name="Tent")
    prior_config = effective_config(growspace)
    prior_strategy = effective_strategy(growspace)
    coordinator = _coordinator(growspace)

    result = await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.OPTIONS,
            values={
                "irrigation_duration": 45,
                "target_vwc_percent": 58.0,
            },
        ),
    )

    assert effective_config(growspace) != prior_config
    assert effective_strategy(growspace) != prior_strategy
    assert growspace.default_zone.irrigation_duration == 45
    assert growspace.default_zone.strategy.target_vwc_percent == 58.0
    assert result.operation is IrrigationChangeOperation.OPTIONS
    assert result.changed_config_fields == frozenset({"irrigation_duration"})
    assert result.changed_strategy_fields == frozenset({"target_vwc_percent"})
    with pytest.raises(FrozenInstanceError):
        result.operation = IrrigationChangeOperation.SETTINGS  # type: ignore[misc]
    coordinator.cache.invalidate.assert_called_once_with("tent")
    coordinator.async_commit.assert_awaited_once()
    coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_change_normalizes_compatibility_fields_to_canonical_state() -> None:
    """Pump clears, form aliases, and partial profiles keep public behavior."""
    growspace = Growspace(id="tent", name="Tent")
    growspace.irrigation_config.irrigation_pump_entity = "switch.pump"
    growspace.default_zone.strategy.substrate_profile = SubstrateProfile(
        media_type=SubstrateMediaType.ROCKWOOL,
        liters_per_pot=4.0,
    )
    coordinator = _coordinator(growspace)

    result = await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.OPTIONS,
            values={
                "irrigation_pump_entity": "",
                "use_vwc_steering": True,
                "shot_duration_seconds": 12,
                "substrate_liters_per_pot": 6.0,
            },
        ),
    )

    assert growspace.irrigation_config.irrigation_pump_entity is None
    assert growspace.default_zone.strategy.enabled is True
    assert growspace.default_zone.strategy.p1_shot_duration_seconds == 12
    assert growspace.default_zone.strategy.p2_shot_duration_seconds == 12
    assert growspace.default_zone.strategy.substrate_profile == SubstrateProfile(
        media_type=SubstrateMediaType.ROCKWOOL,
        liters_per_pot=6.0,
    )
    assert result.changed_config_fields == frozenset({"irrigation_pump_entity"})
    assert result.changed_strategy_fields == frozenset(
        {
            "enabled",
            "p1_shot_duration_seconds",
            "p2_shot_duration_seconds",
            "substrate_profile",
        }
    )


@pytest.mark.asyncio
async def test_change_accepts_a_typed_substrate_profile() -> None:
    """Callers may supply the canonical model value without re-encoding it."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)
    profile = SubstrateProfile(
        media_type=SubstrateMediaType.COCO,
        liters_per_pot=8.0,
    )

    await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.OPTIONS,
            values={"substrate_profile": profile},
        ),
    )

    assert growspace.default_zone.strategy.substrate_profile == profile


@pytest.mark.asyncio
async def test_change_merges_a_partial_substrate_profile_mapping() -> None:
    """A nested partial profile retains the stored value for its missing half."""
    growspace = Growspace(id="tent", name="Tent")
    growspace.default_zone.strategy.substrate_profile = SubstrateProfile(
        media_type=SubstrateMediaType.ROCKWOOL,
        liters_per_pot=4.0,
    )
    coordinator = _coordinator(growspace)

    await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.OPTIONS,
            values={"substrate_profile": {"liters_per_pot": 6.0}},
        ),
    )

    assert growspace.default_zone.strategy.substrate_profile == SubstrateProfile(
        media_type=SubstrateMediaType.ROCKWOOL,
        liters_per_pot=6.0,
    )


@pytest.mark.asyncio
async def test_change_rejects_a_non_mapping_substrate_profile() -> None:
    """Malformed profile input fails before state or persistence is touched."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)

    with pytest.raises(IrrigationChangeError, match="must be a mapping"):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.OPTIONS,
                values={"substrate_profile": "rockwool"},
            ),
        )

    coordinator.async_commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_change_validates_volume_mode_against_effective_state() -> None:
    """A settings-only change cannot remove a prerequisite from active Volume Mode."""
    growspace = Growspace(id="tent", name="Tent")
    growspace.default_zone.pump_flow_rate_ml_per_sec = 20.0
    growspace.default_zone.strategy.shot_sizing_mode = ShotSizingMode.VOLUME
    growspace.default_zone.strategy.substrate_profile = SubstrateProfile(
        liters_per_pot=4.0
    )
    prior_config = effective_config(growspace)
    prior_strategy = effective_strategy(growspace)
    coordinator = _coordinator(growspace)

    with pytest.raises(IrrigationChangeError, match="Volume Mode requires"):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.SETTINGS,
                values={"pump_flow_rate_ml_per_sec": 0.0},
            ),
        )

    assert effective_config(growspace) == prior_config
    assert effective_strategy(growspace) == prior_strategy
    coordinator.async_commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_change_accepts_volume_mode_prerequisites_in_the_same_change() -> None:
    """The effective-state candidate includes config and strategy values together."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)

    await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.OPTIONS,
            values={
                "shot_sizing_mode": "volume",
                "pump_flow_rate_ml_per_sec": 12.0,
                "substrate_media_type": "rockwool",
                "substrate_liters_per_pot": 6.0,
            },
        ),
    )

    assert growspace.default_zone.strategy.shot_sizing_mode is ShotSizingMode.VOLUME
    assert growspace.default_zone.pump_flow_rate_ml_per_sec == 12.0
    assert growspace.default_zone.strategy.substrate_profile == SubstrateProfile(
        media_type=SubstrateMediaType.ROCKWOOL,
        liters_per_pot=6.0,
    )


@pytest.mark.asyncio
async def test_change_validates_partial_pore_ec_band_against_effective_state() -> None:
    """One supplied band edge is ordered against the retained opposite edge."""
    growspace = Growspace(id="tent", name="Tent")
    growspace.default_zone.strategy.pore_ec_target_min = 2.0
    growspace.default_zone.strategy.pore_ec_target_max = 4.0
    prior_strategy = effective_strategy(growspace)
    coordinator = _coordinator(growspace)

    with pytest.raises(IrrigationChangeError, match=r"min \(5.0\).*max \(4.0\)"):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.STRATEGY,
                values={"pore_ec_target_min": 5.0},
            ),
        )

    assert effective_strategy(growspace) == prior_strategy
    coordinator.async_commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_change_restores_prior_state_when_persistence_fails() -> None:
    """The candidate is never left live when the persistence effect rejects it."""
    growspace = Growspace(id="tent", name="Tent")
    prior_config = effective_config(growspace)
    prior_strategy = effective_strategy(growspace)
    coordinator = _coordinator(growspace)
    coordinator.async_commit.side_effect = OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.OPTIONS,
                values={
                    "irrigation_duration": 90,
                    "target_vwc_percent": 61.0,
                },
            ),
        )

    assert effective_config(growspace) == prior_config
    assert effective_strategy(growspace) == prior_strategy
    assert growspace.default_zone.irrigation_duration is None
    assert growspace.default_zone.strategy.target_vwc_percent == 55.0
    coordinator.async_commit.assert_awaited_once()
    coordinator.async_request_refresh.assert_not_awaited()


# --- Dripper Throughput (ADR-0045) -----------------------------------------


@pytest.mark.asyncio
async def test_dripper_throughput_stores_only_the_derived_flow_rate() -> None:
    """L/h × emitters is an input spelling of ml/s; neither input is stored."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)

    await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.SETTINGS,
            values={"dripper_liters_per_hour": 2.0, "emitter_count": 9},
        ),
    )

    # 2 L/h × 9 emitters = 18 L/h = 18000 ml / 3600 s = 5 ml/s.
    assert growspace.default_zone.pump_flow_rate_ml_per_sec == pytest.approx(5.0)
    stored = growspace.irrigation_config.to_dict()
    assert "dripper_liters_per_hour" not in stored
    assert "emitter_count" not in stored


@pytest.mark.asyncio
async def test_dripper_throughput_needs_both_halves() -> None:
    """One number alone does not name a flow rate, so it is refused."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)

    with pytest.raises(IrrigationChangeError, match="emitter_count"):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.SETTINGS,
                values={"dripper_liters_per_hour": 2.0},
            ),
        )

    coordinator.async_commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_dripper_throughput_and_a_direct_flow_rate_conflict() -> None:
    """One stored value, so two answers for it are refused rather than ranked."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)

    with pytest.raises(IrrigationChangeError, match="not both"):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.SETTINGS,
                values={
                    "pump_flow_rate_ml_per_sec": 12.0,
                    "dripper_liters_per_hour": 2.0,
                    "emitter_count": 9,
                },
            ),
        )

    coordinator.async_commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["p1", "p2", "p3"])
async def test_steering_phase_change_writes_the_phase(phase: str) -> None:
    """The steering-phase operation writes the one field it owns."""
    growspace = Growspace(id="tent", name="Tent")
    growspace.default_zone.active_steering_phase = "p1"
    coordinator = _coordinator(growspace)

    result = await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.STEERING_PHASE,
            values={"active_steering_phase": phase},
        ),
    )

    assert growspace.default_zone.active_steering_phase == phase
    # Re-selecting the phase already showing is not a change, exactly as it is
    # not for any other field the seam writes.
    expected_changed = {
        "p1": frozenset(),
        "p2": frozenset({"active_steering_phase"}),
        "p3": frozenset({"active_steering_phase", "phase_changed_at"}),
    }[phase]
    assert result.changed_config_fields == expected_changed
    assert result.changed_strategy_fields == frozenset()
    coordinator.async_commit.assert_awaited_once()
    coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_steering_phase_change_stamps_the_timestamp_only_for_p3() -> None:
    """The dryback readout's clock starts on entry to P3, as it does on a tick."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)

    await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.STEERING_PHASE,
            values={"active_steering_phase": "p1"},
        ),
    )
    assert growspace.default_zone.phase_changed_at is None

    await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.STEERING_PHASE,
            values={"active_steering_phase": "p3"},
        ),
    )
    assert growspace.default_zone.phase_changed_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["irrigation_duration", "phase_changed_at"])
async def test_steering_phase_change_writes_nothing_else(field: str) -> None:
    """The phase operation is the phase alone: no settings ride along with it."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)

    with pytest.raises(IrrigationChangeError, match=field):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.STEERING_PHASE,
                values={"active_steering_phase": "p2", field: 45},
            ),
        )

    coordinator.async_commit.assert_not_awaited()


# --- Clear (ADR-0046) -------------------------------------------------------


def _configured_growspace() -> Growspace:
    """Return a growspace whose irrigation is configured in every direction."""
    growspace = Growspace(id="tent", name="Tent")
    config = effective_config(growspace)
    config.irrigation_pump_entity = "switch.pump"
    config.drain_pump_entity = "switch.drain"
    config.irrigation_duration = 45
    config.pump_flow_rate_ml_per_sec = 20.0
    config.daily_volume_cap_liters = 12.0
    config.halt_on_runoff_ec_threshold = 8.0
    config.active_steering_phase = "p3"
    config.irrigation_times = [IrrigationScheduleItem(time="08:00", duration=30)]
    config.ec_target_ranges = []
    strategy = effective_strategy(growspace)
    strategy.enabled = True
    strategy.shot_sizing_mode = ShotSizingMode.VOLUME
    strategy.substrate_profile = SubstrateProfile(liters_per_pot=6.0)
    strategy.target_vwc_percent = 62.0
    strategy.declared_steering_mode = SteeringMode.GENERATIVE
    apply_effective_irrigation(growspace, config, strategy)
    return growspace


@pytest.mark.asyncio
async def test_clear_resets_the_config_and_stops_the_strategy() -> None:
    """A clear restores the config defaults and leaves steering switched off."""
    growspace = _configured_growspace()
    coordinator = _coordinator(growspace)

    await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(operation=IrrigationChangeOperation.CLEAR, values={}),
    )

    config = effective_config(growspace)
    assert config.irrigation_pump_entity is None
    assert config.drain_pump_entity is None
    assert config.irrigation_duration is None
    assert config.pump_flow_rate_ml_per_sec == 0.0
    assert config.daily_volume_cap_liters == 20.0
    assert config.halt_on_runoff_ec_threshold is None
    assert config.active_steering_phase == "p2"
    # Times pointed at a pump that is no longer configured go with it.
    assert config.irrigation_times == []
    assert growspace.default_zone.strategy.enabled is False


@pytest.mark.asyncio
async def test_clear_keeps_the_rest_of_the_strategy() -> None:
    """Clearing stops the strategy; it does not rewrite what the grower tuned."""
    growspace = _configured_growspace()
    coordinator = _coordinator(growspace)

    await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(operation=IrrigationChangeOperation.CLEAR, values={}),
    )

    strategy = effective_strategy(growspace)
    assert strategy.target_vwc_percent == 62.0
    assert strategy.declared_steering_mode is SteeringMode.GENERATIVE
    assert strategy.substrate_profile == SubstrateProfile(liters_per_pot=6.0)


@pytest.mark.asyncio
async def test_clear_returns_shot_sizing_to_seconds() -> None:
    """Volume Mode cannot survive losing the flow rate the clear just removed."""
    growspace = _configured_growspace()
    coordinator = _coordinator(growspace)

    await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(operation=IrrigationChangeOperation.CLEAR, values={}),
    )

    assert growspace.default_zone.strategy.shot_sizing_mode is ShotSizingMode.SECONDS
    coordinator.async_commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_clear_reports_every_field_it_reset() -> None:
    """The result names what the reset actually changed, and nothing settled."""
    growspace = _configured_growspace()
    coordinator = _coordinator(growspace)

    result = await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(operation=IrrigationChangeOperation.CLEAR, values={}),
    )

    assert result.operation is IrrigationChangeOperation.CLEAR
    assert "irrigation_pump_entity" in result.changed_config_fields
    assert "irrigation_times" in result.changed_config_fields
    # Untouched because it already held its default.
    assert "skip_during_dark" not in result.changed_config_fields
    assert result.changed_strategy_fields == frozenset({"enabled", "shot_sizing_mode"})


@pytest.mark.asyncio
async def test_clear_of_an_untouched_growspace_reports_nothing_changed() -> None:
    """Clearing defaults is a valid no-op, not a silent half-write."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)

    result = await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(operation=IrrigationChangeOperation.CLEAR, values={}),
    )

    assert result.changed_config_fields == frozenset()
    assert result.changed_strategy_fields == frozenset()
    coordinator.async_commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_clear_refuses_to_carry_values() -> None:
    """A clear names no setpoint; a caller sending one is confusing two gestures."""
    growspace = _configured_growspace()
    coordinator = _coordinator(growspace)

    with pytest.raises(IrrigationChangeError, match="irrigation_duration"):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.CLEAR,
                values={"irrigation_duration": 30},
            ),
        )

    assert growspace.default_zone.irrigation_duration == 45
    coordinator.async_commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_clear_restores_prior_state_when_persistence_fails() -> None:
    """A refused clear leaves the growspace exactly as configured as it was."""
    growspace = _configured_growspace()
    prior_config = effective_config(growspace)
    prior_strategy = effective_strategy(growspace)
    coordinator = _coordinator(growspace)
    coordinator.async_commit.side_effect = OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(operation=IrrigationChangeOperation.CLEAR, values={}),
        )

    assert effective_config(growspace) == prior_config
    assert effective_strategy(growspace) == prior_strategy
    assert growspace.irrigation_config.irrigation_pump_entity == "switch.pump"
    assert growspace.default_zone.strategy.enabled is True
    coordinator.async_request_refresh.assert_not_awaited()


# --- Steering Mode stamp (ADR-0012) ----------------------------------------


@pytest.mark.asyncio
async def test_steering_mode_stamps_the_volume_representation() -> None:
    """Volume Mode stamps percent shot sizes beside the agronomic levers."""
    growspace = Growspace(id="tent", name="Tent")
    growspace.default_zone.pump_flow_rate_ml_per_sec = 20.0
    growspace.default_zone.strategy.shot_sizing_mode = ShotSizingMode.VOLUME
    growspace.default_zone.strategy.substrate_profile = SubstrateProfile(
        media_type=SubstrateMediaType.COCO, liters_per_pot=5.0
    )
    coordinator = _coordinator(growspace)

    await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.STEERING_MODE,
            values={"steering_mode": SteeringMode.GENERATIVE},
        ),
    )

    strategy = effective_strategy(growspace)
    assert strategy.p2_shot_volume_percent == 4.0
    assert strategy.p2_shot_interval_minutes == 60
    assert strategy.maintenance_dryback_percent == 5.0
    assert strategy.p2_stop_before_lights_off_minutes == 210
    assert strategy.pore_ec_target_min == 4.0
    assert strategy.pore_ec_target_max == 6.5


@pytest.mark.asyncio
async def test_steering_mode_stamps_only_the_active_representation() -> None:
    """Seconds Mode writes seconds; the percent fields keep what they held."""
    growspace = Growspace(id="tent", name="Tent")
    growspace.default_zone.strategy.p2_shot_volume_percent = 9.9
    coordinator = _coordinator(growspace)

    result = await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.STEERING_MODE,
            values={"steering_mode": SteeringMode.GENERATIVE},
        ),
    )

    assert growspace.default_zone.strategy.p2_shot_duration_seconds == 12
    assert growspace.default_zone.strategy.p2_shot_volume_percent == 9.9
    assert "p2_shot_volume_percent" not in result.changed_strategy_fields


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("media_type", "expected_dryback"),
    [
        (SubstrateMediaType.COCO, 5.0),
        (SubstrateMediaType.ROCKWOOL, 4.0),
        (SubstrateMediaType.SOIL, 3.0),
    ],
)
async def test_steering_mode_resolves_the_preset_from_the_stored_media(
    media_type: SubstrateMediaType, expected_dryback: float
) -> None:
    """The media column comes from the growspace, never from the payload."""
    growspace = Growspace(id="tent", name="Tent")
    growspace.default_zone.strategy.substrate_profile = SubstrateProfile(
        media_type=media_type, liters_per_pot=5.0
    )
    coordinator = _coordinator(growspace)

    await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.STEERING_MODE,
            values={"steering_mode": SteeringMode.GENERATIVE},
        ),
    )

    assert (
        growspace.default_zone.strategy.maintenance_dryback_percent == expected_dryback
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", list(SteeringMode))
async def test_steering_mode_records_the_declared_intent(mode: SteeringMode) -> None:
    """Every mode stamps its values and records itself as the declared intent."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)

    result = await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.STEERING_MODE,
            values={"steering_mode": mode},
        ),
    )

    assert growspace.default_zone.strategy.declared_steering_mode is mode
    assert "declared_steering_mode" in result.changed_strategy_fields
    assert result.changed_config_fields == frozenset()
    assert growspace.default_zone.strategy.target_vwc_percent == 55.0


@pytest.mark.asyncio
async def test_steering_mode_re_stamp_overwrites_hand_tweaks() -> None:
    """Re-selecting the declared mode is a reset, not a skipped no-op."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)
    change = IrrigationChange(
        operation=IrrigationChangeOperation.STEERING_MODE,
        values={"steering_mode": SteeringMode.GENERATIVE},
    )
    await async_apply_irrigation_change(coordinator, "tent", change)
    growspace.default_zone.strategy.maintenance_dryback_percent = 99.0

    result = await async_apply_irrigation_change(coordinator, "tent", change)

    assert growspace.default_zone.strategy.maintenance_dryback_percent == 5.0
    assert result.changed_strategy_fields == frozenset({"maintenance_dryback_percent"})


@pytest.mark.asyncio
async def test_steering_mode_writes_the_logbook_entry_after_persistence() -> None:
    """The entry names the mode and media, and follows the commit that earned it."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)
    ordering: list[str] = []
    coordinator.async_commit.side_effect = lambda: ordering.append("commit")
    coordinator.hass.bus.async_fire.side_effect = lambda *_: ordering.append("logbook")
    coordinator.async_request_refresh.side_effect = lambda: ordering.append("refresh")

    await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.STEERING_MODE,
            values={"steering_mode": SteeringMode.GENERATIVE},
        ),
    )

    assert ordering == ["commit", "logbook", "refresh"]
    _event, data = coordinator.hass.bus.async_fire.call_args.args
    assert data["message"] == "Applied generative steering mode (coco)"
    assert data["category"] == "irrigation"


@pytest.mark.asyncio
async def test_steering_mode_respects_the_logbook_opt_out() -> None:
    """A growspace with logbook entries disabled is stamped but not narrated."""
    growspace = Growspace(id="tent", name="Tent")
    growspace.irrigation_config.log_to_logbook = False
    coordinator = _coordinator(growspace)

    await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.STEERING_MODE,
            values={"steering_mode": SteeringMode.BALANCED},
        ),
    )

    coordinator.hass.bus.async_fire.assert_not_called()
    assert (
        growspace.default_zone.strategy.declared_steering_mode is SteeringMode.BALANCED
    )


@pytest.mark.asyncio
async def test_steering_mode_leaves_no_stamp_or_entry_when_persistence_fails() -> None:
    """A failed stamp changes no strategy and narrates nothing that never was."""
    growspace = Growspace(id="tent", name="Tent")
    prior_strategy = effective_strategy(growspace)
    coordinator = _coordinator(growspace)
    coordinator.async_commit.side_effect = OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.STEERING_MODE,
                values={"steering_mode": SteeringMode.GENERATIVE},
            ),
        )

    assert effective_strategy(growspace) == prior_strategy
    assert growspace.default_zone.strategy.declared_steering_mode is None
    assert growspace.default_zone.strategy.maintenance_dryback_percent == 2.0
    coordinator.hass.bus.async_fire.assert_not_called()
    coordinator.async_request_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_calibration_writes_only_the_flow_rate_and_says_why() -> None:
    """An applied Calibration Proposal is narrated as one, after the commit."""
    growspace = Growspace(id="tent", name="Tent")
    growspace.default_zone.pump_flow_rate_ml_per_sec = 10.0
    prior_strategy = effective_strategy(growspace)
    coordinator = _coordinator(growspace)
    ordering: list[str] = []
    coordinator.async_commit.side_effect = lambda: ordering.append("commit")
    coordinator.hass.bus.async_fire.side_effect = lambda *_: ordering.append("logbook")
    coordinator.async_request_refresh.side_effect = lambda: ordering.append("refresh")

    result = await async_apply_irrigation_change(
        coordinator,
        "tent",
        IrrigationChange(
            operation=IrrigationChangeOperation.CALIBRATION,
            values={"pump_flow_rate_ml_per_sec": 15.25},
        ),
    )

    assert growspace.default_zone.pump_flow_rate_ml_per_sec == 15.25
    assert effective_strategy(growspace) == prior_strategy
    assert result.changed_config_fields == {"pump_flow_rate_ml_per_sec"}
    assert result.changed_strategy_fields == frozenset()
    assert ordering == ["commit", "logbook", "refresh"]
    _event, data = coordinator.hass.bus.async_fire.call_args.args
    assert data["message"] == (
        "Applied a Calibration Proposal: pump flow rate 10 → 15.25 ml/s"
    )
    assert data["category"] == "irrigation"


@pytest.mark.parametrize("field", ["irrigation_duration", "daily_volume_cap_liters"])
@pytest.mark.asyncio
async def test_calibration_writes_nothing_but_the_flow_rate(field: str) -> None:
    """No other setting can ride along on an applied proposal."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)

    with pytest.raises(IrrigationChangeError, match=field):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.CALIBRATION,
                values={"pump_flow_rate_ml_per_sec": 12.0, field: 60},
            ),
        )

    coordinator.async_commit.assert_not_awaited()


@pytest.mark.parametrize("rate", [None, 0.0, -1.0, float("nan"), True, "12"])
@pytest.mark.asyncio
async def test_calibration_needs_a_positive_flow_rate(rate: object) -> None:
    """A proposal never applies a rate that could not size a shot."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)
    values = {} if rate is None else {"pump_flow_rate_ml_per_sec": rate}

    with pytest.raises(IrrigationChangeError, match="positive pump flow rate"):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.CALIBRATION, values=values
            ),
        )

    coordinator.async_commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_steering_mode_needs_a_mode() -> None:
    """A stamp that names no mode is refused rather than stamping a default."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)

    with pytest.raises(IrrigationChangeError, match="must name the steering_mode"):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.STEERING_MODE, values={}
            ),
        )

    coordinator.async_commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_steering_mode_rejects_an_unknown_mode() -> None:
    """An unknown mode has no preset column, so it cannot be stamped."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)

    with pytest.raises(IrrigationChangeError, match="Unknown steering mode"):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.STEERING_MODE,
                values={"steering_mode": "aggressive"},
            ),
        )

    coordinator.async_commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["maintenance_dryback_percent", "target_vwc_percent"])
async def test_steering_mode_refuses_hand_written_preset_values(field: str) -> None:
    """A mode is named, never spelled out: the server owns the preset table."""
    growspace = Growspace(id="tent", name="Tent")
    coordinator = _coordinator(growspace)

    with pytest.raises(IrrigationChangeError, match=field):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.STEERING_MODE,
                values={"steering_mode": SteeringMode.BALANCED, field: 42.0},
            ),
        )

    coordinator.async_commit.assert_not_awaited()


@pytest.mark.parametrize("recipe_id", [None, "", "   ", 7])
@pytest.mark.asyncio
async def test_recipe_change_without_a_usable_id_refuses_before_any_write(
    recipe_id: object,
) -> None:
    """The recipe operation names a recipe or it does nothing at all.

    A blank or non-string id would otherwise reach the library as a lookup for
    nothing, so it is refused where every other malformed change is — before
    the live growspace is read for its values.
    """
    growspace = Growspace(id="tent", name="Tent")
    prior_config = effective_config(growspace)
    prior_strategy = effective_strategy(growspace)
    coordinator = _coordinator(growspace)
    coordinator._recipe_library = MagicMock()

    with pytest.raises(IrrigationChangeError, match="recipe_id"):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.RECIPE,
                values={"recipe_id": recipe_id},
            ),
        )

    coordinator._recipe_library.get_recipe.assert_not_called()
    assert effective_config(growspace) == prior_config
    assert effective_strategy(growspace) == prior_strategy
    coordinator.async_commit.assert_not_awaited()
    coordinator.async_request_refresh.assert_not_awaited()


@pytest.mark.parametrize(
    "advance",
    ["Irrigation program 'Full run' advanced", {"program_name": "Full run"}, 7],
)
@pytest.mark.asyncio
async def test_recipe_change_refuses_a_hand_written_advance_context(
    advance: object,
) -> None:
    """Only Program Progression's own context may retitle a Recipe Stamp.

    ``program_advance`` exists so the automatic path can say *which program
    advanced to which week*, which is the one fact this module cannot know. It
    is not a place for a caller to author a logbook entry, so anything that is
    not the typed context is refused with every other malformed change —
    before the growspace is read.
    """
    growspace = Growspace(id="tent", name="Tent")
    prior_strategy = effective_strategy(growspace)
    coordinator = _coordinator(growspace)
    coordinator._recipe_library = MagicMock()

    with pytest.raises(IrrigationChangeError, match="program_advance"):
        await async_apply_irrigation_change(
            coordinator,
            "tent",
            IrrigationChange(
                operation=IrrigationChangeOperation.RECIPE,
                values={"recipe_id": "recipe-1", "program_advance": advance},
            ),
        )

    coordinator._recipe_library.get_recipe.assert_not_called()
    assert effective_strategy(growspace) == prior_strategy
    coordinator.async_commit.assert_not_awaited()
    coordinator.async_request_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_change_refuses_an_unknown_growspace_before_any_write() -> None:
    """There is nothing to resolve a candidate against, so nothing happens."""
    coordinator = _coordinator(Growspace(id="tent", name="Tent"))

    with pytest.raises(GrowspaceNotFoundError):
        await async_apply_irrigation_change(
            coordinator,
            "nope",
            IrrigationChange(
                operation=IrrigationChangeOperation.SETTINGS,
                values={"max_cycles_per_day": 8},
            ),
        )

    coordinator.async_commit.assert_not_awaited()
    coordinator.async_request_refresh.assert_not_awaited()


def test_change_snapshots_the_transport_payload() -> None:
    """A caller's dict cannot keep editing the change after submitting it."""
    values = {"max_cycles_per_day": 8}
    change = IrrigationChange(
        operation=IrrigationChangeOperation.SETTINGS, values=values
    )
    values["max_cycles_per_day"] = 99

    assert change.values["max_cycles_per_day"] == 8
