"""Tests for the Steering Phase Machine seam (domain/steering_phase.py).

The machine is a stateful controller (the ShotComposer mould), so these drive
it with deterministic ``tick``/``reset`` sequences and plain-value
``SteeringTickInputs`` — no coordinator, no Home Assistant, no mocks. The
phase/boundary/cooldown/Volume Mode cases were previously only reachable
through the full VWC-coordinator fixture in
``tests/integration/test_vwc_irrigation_coordinator.py`` and
``tests/integration/test_vwc_volume_mode.py``.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from custom_components.growspace_manager.const import ShotSizingMode
from custom_components.growspace_manager.domain.infiltration import InfiltrationState
from custom_components.growspace_manager.domain.steering_phase import (
    INFILTRATION_HELD_MESSAGE,
    INFILTRATION_RELEASED_MESSAGE,
    PHASE_DISABLED,
    PHASE_IDLE,
    PHASE_P0,
    PHASE_P1,
    PHASE_P2,
    PHASE_P3,
    SUPPRESSED_BY_COOLDOWN,
    SUPPRESSED_BY_INFILTRATING,
    SUPPRESSED_BY_NO_PUMP,
    SUPPRESSED_BY_STARTUP,
    SUPPRESSED_BY_ZERO_VOLUME,
    ShotRequest,
    SteeringPhaseMachine,
    SteeringTickInputs,
    SteeringTickVerdict,
    determine_time_period,
    infiltration_gate_note,
    phase_boundary_times,
    resolve_day_hours,
    shot_params_for_phase,
    tomorrows_shot_window,
    volume_mode_active,
)
from custom_components.growspace_manager.models import IrrigationStrategy
from custom_components.growspace_manager.models.irrigation import SubstrateProfile


def _strategy(**overrides) -> IrrigationStrategy:
    """Build an enabled strategy with the model defaults, overridable per case.

    Defaults give lights-on 06:00, P0 until 07:00, a 12 h day (lights-off
    18:00) and a P2 stop at 16:00.
    """
    overrides.setdefault("enabled", True)
    return IrrigationStrategy(**overrides)


def _volume_strategy(**overrides) -> IrrigationStrategy:
    """Build a strategy in active Volume Mode (profile + percent sizes)."""
    overrides.setdefault("shot_sizing_mode", ShotSizingMode.VOLUME)
    overrides.setdefault("substrate_profile", SubstrateProfile(liters_per_pot=10.0))
    return _strategy(**overrides)


def _at(hour: int, minute: int = 0, day: int = 15) -> datetime:
    """A tz-aware datetime on a fixed reference day."""
    return datetime(2023, 6, day, hour, minute, tzinfo=UTC)


def _inputs(
    now: datetime,
    vwc: float,
    strategy: IrrigationStrategy | None = None,
    **overrides,
) -> SteeringTickInputs:
    """Build tick inputs with sensible test defaults, overridable per case."""
    defaults = {
        "strategy": strategy or _strategy(),
        "auto_advance_p2_to_p3": False,
        "soil_trigger_percent": None,
        "pump_flow_rate_ml_per_sec": 20.0,
        "pump_configured": True,
        "day_hours": 12,
        "live_plant_count": 3,
        "last_shot": None,
        "interval_factor": 1.0,
        "infiltration": InfiltrationState.UNKNOWN,
    }
    defaults.update(overrides)
    return SteeringTickInputs(now=now, vwc=vwc, **defaults)


# ── boundary math ─────────────────────────────────────────────────────────────


def test_boundaries_from_hms_time() -> None:
    boundaries = phase_boundary_times(_strategy(), 12, _at(12).date(), UTC)
    assert boundaries.lights_on == _at(6)
    assert boundaries.p0_end == _at(7)
    assert boundaries.lights_off == _at(18)
    assert boundaries.p2_stop == _at(16)


def test_boundaries_parse_hm_fallback() -> None:
    boundaries = phase_boundary_times(
        _strategy(lights_on_time="08:30"), 12, _at(12).date(), UTC
    )
    assert boundaries.lights_on == _at(8, 30)


def test_boundaries_prefer_detected_lights_on() -> None:
    strategy = _strategy(detected_lights_on_time="05:00:00")
    boundaries = phase_boundary_times(strategy, 12, _at(12).date(), UTC)
    assert boundaries.lights_on == _at(5)


def test_boundaries_prefer_planned_lights_on_over_detected() -> None:
    """A pre-dawn Supplemental Light can trip the sensor, so the plan wins."""
    strategy = _strategy(
        detected_lights_on_time="05:00:00", planned_lights_on_time="06:00"
    )
    boundaries = phase_boundary_times(strategy, 12, _at(12).date(), UTC)
    assert boundaries.lights_on == _at(6)


def test_boundaries_day_hours_shift_lights_off_and_p2_stop() -> None:
    boundaries = phase_boundary_times(_strategy(), 18, _at(12).date(), UTC)
    assert boundaries.lights_off == _at(0, 0, day=16)
    assert boundaries.p2_stop == _at(22)


def test_resolve_day_hours_defaults_to_12_without_config() -> None:
    assert resolve_day_hours(None, [], _at(12).date()) == 12


@pytest.mark.parametrize(
    ("starts", "expected"),
    [
        ([], 18),
        ([None], 18),
        (["invalid"], 18),
        (["2023-06-16"], 18),
        (["2023-06-15"], 11),
        (["2023-06-14T07:00:00+00:00"], 11),
        ([None, "2023-06-15"], 11),
    ],
)
def test_resolve_day_hours_tracks_flower_start(starts, expected) -> None:
    class _Env:
        flower_day_hours = 11
        veg_day_hours = 18

    plants = [SimpleNamespace(flower_start=start) for start in starts]
    assert resolve_day_hours(_Env(), plants, _at(12).date()) == expected


# ── time-period determination ─────────────────────────────────────────────────


def test_period_before_lights_on_is_p3() -> None:
    boundaries = phase_boundary_times(_strategy(), 12, _at(12).date(), UTC)
    assert determine_time_period(boundaries, False, _at(5, 59)) == "P3"


def test_period_p0_window() -> None:
    boundaries = phase_boundary_times(_strategy(), 12, _at(12).date(), UTC)
    assert determine_time_period(boundaries, False, _at(6, 30)) == "P0"


def test_period_window_between_p0_end_and_p2_stop() -> None:
    boundaries = phase_boundary_times(_strategy(), 12, _at(12).date(), UTC)
    assert determine_time_period(boundaries, False, _at(12)) == "WINDOW"


def test_period_after_p2_stop_stays_window_without_auto_advance() -> None:
    boundaries = phase_boundary_times(_strategy(), 12, _at(12).date(), UTC)
    assert determine_time_period(boundaries, False, _at(17)) == "WINDOW"


def test_period_after_p2_stop_is_p3_with_auto_advance() -> None:
    boundaries = phase_boundary_times(_strategy(), 12, _at(12).date(), UTC)
    assert determine_time_period(boundaries, True, _at(17)) == "P3"


def test_period_after_lights_off_is_p3() -> None:
    boundaries = phase_boundary_times(_strategy(), 12, _at(12).date(), UTC)
    assert determine_time_period(boundaries, False, _at(18, 1)) == "P3"


def test_shot_params_pick_the_phase_pair() -> None:
    strategy = _strategy(
        p1_shot_duration_seconds=30,
        p1_shot_interval_minutes=20,
        p2_shot_duration_seconds=8,
        p2_shot_interval_minutes=45,
    )
    assert shot_params_for_phase(strategy, "P1") == (30, 20)
    assert shot_params_for_phase(strategy, "P2") == (8, 45)


# ── Volume Mode gating ────────────────────────────────────────────────────────


def test_volume_mode_inactive_in_seconds_mode() -> None:
    assert volume_mode_active(_strategy(), 20.0) is False


def test_volume_mode_inactive_without_profile() -> None:
    strategy = _strategy(shot_sizing_mode=ShotSizingMode.VOLUME)
    assert volume_mode_active(strategy, 20.0) is False


def test_volume_mode_inactive_without_flow_rate() -> None:
    assert volume_mode_active(_volume_strategy(), 0.0) is False


def test_volume_mode_active_when_selected_and_capable() -> None:
    assert volume_mode_active(_volume_strategy(), 20.0) is True


# ── phase machine: transitions ────────────────────────────────────────────────


def test_machine_starts_in_safe_p3() -> None:
    machine = SteeringPhaseMachine("gs1")
    assert machine.current_phase == "P3"
    assert machine.canonical_phase == "p3"


def test_tick_p0_window_activates_p0() -> None:
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(_inputs(_at(6, 30), vwc=40.0))
    assert verdict.phase == PHASE_P0
    assert verdict.canonical == "p1"
    assert verdict.phase_changed is True
    assert verdict.transition_message == f"VWC phase transition: P3 → {PHASE_P0}"
    assert verdict.fire is None


def test_tick_before_lights_on_is_dry_back() -> None:
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(_inputs(_at(3), vwc=40.0))
    assert verdict.phase == PHASE_P3
    assert verdict.canonical == "p3"


def test_unchanged_phase_produces_no_transition() -> None:
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(6, 30), vwc=40.0))
    verdict = machine.tick(_inputs(_at(6, 31), vwc=40.0))
    assert verdict.phase_changed is False
    assert verdict.transition_message is None


def test_p1_ramp_fires_shot_below_target() -> None:
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(_inputs(_at(9), vwc=40.0))
    assert verdict.phase == PHASE_P1
    assert verdict.fire is not None
    assert verdict.fire.phase == "P1"
    assert verdict.fire.base_seconds == _strategy().p1_shot_duration_seconds


def test_p1_reaching_target_switches_state_without_firing() -> None:
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(_inputs(_at(9), vwc=56.0))  # target 55.0
    assert verdict.phase == PHASE_P1
    assert verdict.fire is None
    follow_up = machine.tick(_inputs(_at(9, 1), vwc=56.0))
    assert follow_up.phase == PHASE_P2


def test_p1_to_p2_transition_requests_composer_reset() -> None:
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=56.0))
    verdict = machine.tick(_inputs(_at(9, 1), vwc=56.0))
    assert verdict.reset_composer is True
    later = machine.tick(_inputs(_at(9, 2), vwc=56.0))
    assert later.reset_composer is False


def test_p2_fires_below_maintenance_trigger() -> None:
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=56.0))
    # target 55 − dryback 2 = trigger 53
    verdict = machine.tick(_inputs(_at(9, 1), vwc=52.5))
    assert verdict.phase == PHASE_P2
    assert verdict.fire is not None
    assert verdict.fire.phase == "P2"


def test_p2_holds_above_maintenance_trigger() -> None:
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=56.0))
    verdict = machine.tick(_inputs(_at(9, 1), vwc=54.0))
    assert verdict.fire is None


def test_p2_soil_trigger_percent_overrides_calculated_trigger() -> None:
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=56.0))
    # 54.0 is above the calculated trigger (53) but below the explicit 54.5
    verdict = machine.tick(_inputs(_at(9, 1), vwc=54.0, soil_trigger_percent=54.5))
    assert verdict.fire is not None


# ── Skip P2 (workspace#131) ───────────────────────────────────────────────────


def _skipping(**overrides) -> IrrigationStrategy:
    """A strategy that skips P2, carrying P2 values distinct from P1's.

    The distinct P2 pair is the point: every assertion below that P2 was
    bypassed rather than emptied is made against values the skip would have to
    have rewritten to be wrong.
    """
    overrides.setdefault("skip_p2_after_p1", True)
    overrides.setdefault("p2_shot_duration_seconds", 7)
    overrides.setdefault("p2_shot_interval_minutes", 20)
    return _strategy(**overrides)


def test_skip_off_keeps_the_ordinary_p1_to_p2_progression() -> None:
    strategy = _skipping(skip_p2_after_p1=False)
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=40.0, strategy=strategy))
    assert (
        machine.tick(_inputs(_at(9, 1), vwc=56.0, strategy=strategy)).phase == PHASE_P1
    )
    assert (
        machine.tick(_inputs(_at(9, 2), vwc=56.0, strategy=strategy)).phase == PHASE_P2
    )


def test_skip_sends_a_completed_p1_straight_to_p3() -> None:
    strategy = _skipping()
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=40.0, strategy=strategy))
    verdict = machine.tick(_inputs(_at(9, 1), vwc=56.0, strategy=strategy))
    assert verdict.phase == PHASE_P3
    assert verdict.canonical == "p3"
    assert (
        verdict.transition_message == f"VWC phase transition: {PHASE_P1} → {PHASE_P3}"
    )
    assert verdict.fire is None


def test_skip_leaves_p1_ramp_up_untouched() -> None:
    """Only the P1 completion boundary moves; the ramp itself waters as before."""
    strategy = _skipping()
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(_inputs(_at(9), vwc=40.0, strategy=strategy))
    assert verdict.phase == PHASE_P1
    assert verdict.fire is not None
    assert verdict.fire.phase == "P1"
    assert verdict.fire.base_seconds == strategy.p1_shot_duration_seconds


def test_skip_holds_p3_for_the_rest_of_the_shot_window() -> None:
    strategy = _skipping()
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=56.0, strategy=strategy))
    # Well below the maintenance trigger (55 − 2 = 53): P2 would have watered.
    verdict = machine.tick(_inputs(_at(15, 59), vwc=45.0, strategy=strategy))
    assert verdict.phase == PHASE_P3
    assert verdict.fire is None
    assert verdict.phase_changed is False


def test_skip_ignores_the_p2_direct_trigger() -> None:
    strategy = _skipping()
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=56.0, strategy=strategy))
    verdict = machine.tick(
        _inputs(_at(9, 1), vwc=40.0, strategy=strategy, soil_trigger_percent=54.5)
    )
    assert verdict.phase == PHASE_P3
    assert verdict.fire is None


def test_skip_does_not_mutate_the_p2_configuration() -> None:
    strategy = _skipping()
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=56.0, strategy=strategy))
    machine.tick(_inputs(_at(10), vwc=40.0, strategy=strategy))
    assert strategy.p2_shot_duration_seconds == 7
    assert strategy.p2_shot_interval_minutes == 20
    assert strategy.p2_stop_before_lights_off_minutes == 120
    assert strategy.maintenance_dryback_percent == 2.0
    assert shot_params_for_phase(strategy, "P2") == (7, 20)


def test_clearing_skip_restores_p2_with_the_configured_values() -> None:
    """Disabling the option mid-day hands the same day back to P2, unedited."""
    skipping = _skipping()
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=56.0, strategy=skipping))
    assert (
        machine.tick(_inputs(_at(9, 1), vwc=40.0, strategy=skipping)).phase == PHASE_P3
    )

    restored = _skipping(skip_p2_after_p1=False)
    verdict = machine.tick(_inputs(_at(9, 2), vwc=40.0, strategy=restored))
    assert verdict.phase == PHASE_P2
    assert verdict.fire is not None
    assert verdict.fire.phase == "P2"
    assert verdict.fire.base_seconds == 7


def test_skip_projects_tomorrows_window_once_p1_completes() -> None:
    """P3 fires nothing more today, so the projection rolls forward."""
    strategy = _skipping()
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=56.0, strategy=strategy))
    window = machine.projected_shot_window(strategy, 12, None, 1.0, _at(9, 1))
    assert window == {
        "start": _at(7, 0, day=16).isoformat(),
        "end": _at(16, 0, day=16).isoformat(),
    }


# ── daily reset guard ─────────────────────────────────────────────────────────


def test_target_flag_resets_on_new_day() -> None:
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9, 0, day=15), vwc=56.0))
    assert machine.tick(_inputs(_at(9, 1, day=15), vwc=50.0)).phase == PHASE_P2
    # Next day, first WINDOW tick: the date guard resets the flag → back to P1
    verdict = machine.tick(_inputs(_at(9, 0, day=16), vwc=50.0))
    assert verdict.phase == PHASE_P1


def test_reset_clears_daily_state() -> None:
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=56.0))
    machine.reset()
    verdict = machine.tick(_inputs(_at(9, 1), vwc=50.0))
    assert verdict.phase == PHASE_P1


# ── cooldown ──────────────────────────────────────────────────────────────────


def test_cooldown_blocks_shot_within_interval() -> None:
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(_inputs(_at(9), vwc=40.0, last_shot=_at(8, 50)))
    assert verdict.phase == PHASE_P1
    assert verdict.fire is None  # 10 min elapsed < 15 min interval


def test_cooldown_allows_shot_after_interval() -> None:
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(_inputs(_at(9), vwc=40.0, last_shot=_at(8, 44)))
    assert verdict.fire is not None  # 16 min elapsed >= 15 min interval


def test_interval_factor_lengthens_cooldown() -> None:
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(
        _inputs(_at(9), vwc=40.0, last_shot=_at(8, 44), interval_factor=1.5)
    )
    assert verdict.fire is None  # 16 min < 15 × 1.5 = 22.5 min


def test_p1_to_p2_transition_tick_uses_post_reset_interval_factor() -> None:
    """The tick that performs P1→P2 resets the composer before the shot
    composes, so its cooldown must use factor 1.0, not the stale value."""
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=56.0))
    # 16 min elapsed: allowed at factor 1.0, blocked at the stale 1.5
    verdict = machine.tick(
        _inputs(_at(9, 16), vwc=50.0, last_shot=_at(9), interval_factor=1.5)
    )
    assert verdict.reset_composer is True
    assert verdict.fire is not None
    # Next P2 tick the (fresh) factor applies normally again
    blocked = machine.tick(
        _inputs(_at(9, 32), vwc=50.0, last_shot=_at(9, 16), interval_factor=1.5)
    )
    assert blocked.fire is None


def test_no_pump_means_no_fire() -> None:
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(_inputs(_at(9), vwc=40.0, pump_configured=False))
    assert verdict.phase == PHASE_P1
    assert verdict.fire is None


# ── Volume Mode sizing + zero-plant suspend (ADR-0011) ────────────────────────


def test_volume_mode_base_seconds_from_percent() -> None:
    machine = SteeringPhaseMachine("gs1")
    # 4% of (10 L/pot × 3 plants) = 1200 ml; at 20 ml/s → 60 s
    verdict = machine.tick(_inputs(_at(9), vwc=40.0, strategy=_volume_strategy()))
    assert verdict.fire is not None
    assert verdict.fire.base_seconds == 60


def test_volume_mode_zero_plants_suspends_to_idle() -> None:
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(
        _inputs(_at(9), vwc=40.0, strategy=_volume_strategy(), live_plant_count=0)
    )
    assert verdict.phase == PHASE_IDLE
    assert verdict.canonical is None
    assert verdict.fire is None


def test_seconds_mode_zero_plants_still_fires() -> None:
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(_inputs(_at(9), vwc=40.0, live_plant_count=0))
    assert verdict.phase == PHASE_P1
    assert verdict.fire is not None


def test_volume_mode_zero_volume_suspends_shot() -> None:
    machine = SteeringPhaseMachine("gs1")
    strategy = _volume_strategy(p1_shot_volume_percent=0.0)
    verdict = machine.tick(_inputs(_at(9), vwc=40.0, strategy=strategy))
    assert verdict.phase == PHASE_P1
    assert verdict.fire is None


def test_volume_change_note_on_plant_count_change() -> None:
    machine = SteeringPhaseMachine("gs1")
    strategy = _volume_strategy()
    first = machine.tick(_inputs(_at(9), vwc=40.0, strategy=strategy))
    assert first.volume_change_note is None  # no previous tick to compare
    second = machine.tick(
        _inputs(_at(9, 20), vwc=40.0, strategy=strategy, live_plant_count=2)
    )
    assert second.volume_change_note == "shot volume 1200→800 ml: plant count 3→2"


def test_no_volume_change_note_when_count_unchanged() -> None:
    machine = SteeringPhaseMachine("gs1")
    strategy = _volume_strategy()
    machine.tick(_inputs(_at(9), vwc=40.0, strategy=strategy))
    second = machine.tick(_inputs(_at(9, 20), vwc=40.0, strategy=strategy))
    assert second.volume_change_note is None


# ── suppression reasons (ADR-0031) ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        pytest.param({"last_shot": _at(8, 50)}, SUPPRESSED_BY_COOLDOWN, id="cooldown"),
        pytest.param({"pump_configured": False}, SUPPRESSED_BY_NO_PUMP, id="no_pump"),
        pytest.param(
            {"strategy": _volume_strategy(p1_shot_volume_percent=0.0)},
            SUPPRESSED_BY_ZERO_VOLUME,
            id="zero_volume",
        ),
    ],
)
def test_suppressed_shot_names_its_reason(overrides: dict, expected: str) -> None:
    """Each existing block cause reports its own distinct reason."""
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(_inputs(_at(9), vwc=40.0, **overrides))
    assert verdict.fire is None
    assert verdict.suppressed_by == expected


def test_fired_shot_carries_no_suppression_reason() -> None:
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(_inputs(_at(9), vwc=40.0))
    assert verdict.fire is not None
    assert verdict.suppressed_by is None


def test_cooldown_takes_precedence_over_missing_pump() -> None:
    """The cooldown is checked first, so a cooling-down pumpless tick says cooldown."""
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(
        _inputs(_at(9), vwc=40.0, last_shot=_at(8, 50), pump_configured=False)
    )
    assert verdict.suppressed_by == SUPPRESSED_BY_COOLDOWN


def test_p2_above_trigger_is_not_a_suppressed_shot() -> None:
    """A phase that never evaluates a shot reports no reason, not a stale one."""
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=40.0, pump_configured=False))
    machine.tick(_inputs(_at(9, 20), vwc=56.0))  # reaches target, enters P2
    verdict = machine.tick(_inputs(_at(9, 40), vwc=54.0))  # above the P2 trigger
    assert verdict.phase == PHASE_P2
    assert verdict.fire is None
    assert verdict.suppressed_by is None


def test_reaching_target_is_not_a_suppressed_shot() -> None:
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(_inputs(_at(9), vwc=56.0))
    assert verdict.phase == PHASE_P1
    assert verdict.suppressed_by is None


def test_non_window_phases_carry_no_suppression_reason() -> None:
    machine = SteeringPhaseMachine("gs1")
    assert machine.tick(_inputs(_at(5), vwc=40.0)).suppressed_by is None  # P3
    assert machine.tick(_inputs(_at(6, 30), vwc=40.0)).suppressed_by is None  # P0
    idle = machine.tick(
        _inputs(_at(9), vwc=40.0, strategy=_volume_strategy(), live_plant_count=0)
    )
    assert idle.phase == PHASE_IDLE
    assert idle.suppressed_by is None
    assert machine.mark_no_sensor().suppressed_by is None


# ── the Infiltration Gate (ADR-0031) ──────────────────────────────────────────


def test_p1_shot_is_withheld_while_the_substrate_is_infiltrating() -> None:
    """P1 ramp-up is open-loop, so a still-climbing VWC must not trigger another shot."""
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(
        _inputs(
            _at(9),
            vwc=40.0,
            last_shot=_at(8, 30),  # 30 min: past the 15 min cooldown
            infiltration=InfiltrationState.INFILTRATING,
        )
    )
    assert verdict.fire is None
    assert verdict.suppressed_by == SUPPRESSED_BY_INFILTRATING


def test_p2_shot_is_withheld_while_the_substrate_is_infiltrating() -> None:
    """The gate is a floor under both phase rules, not only P1's."""
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=56.0))  # reaches target, enters P2
    verdict = machine.tick(
        _inputs(
            _at(10),
            vwc=50.0,  # below the P2 trigger of 53%
            last_shot=_at(9, 30),
            infiltration=InfiltrationState.INFILTRATING,
        )
    )
    assert verdict.phase == PHASE_P2
    assert verdict.fire is None
    assert verdict.suppressed_by == SUPPRESSED_BY_INFILTRATING


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(InfiltrationState.SETTLED, id="settled"),
        pytest.param(InfiltrationState.DRYING, id="drying"),
        pytest.param(InfiltrationState.UNKNOWN, id="unknown"),
    ],
)
def test_only_an_infiltrating_reading_withholds_a_shot(
    state: InfiltrationState,
) -> None:
    """UNKNOWN in particular must fail open: a dropout may not suspend irrigation."""
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(
        _inputs(_at(9), vwc=40.0, last_shot=_at(8, 30), infiltration=state)
    )
    assert verdict.fire is not None
    assert verdict.suppressed_by is None


def test_the_gate_cannot_release_a_shot_the_cooldown_blocks() -> None:
    """Strictly additive: the cooldown is evaluated first and still wins."""
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(
        _inputs(
            _at(9),
            vwc=40.0,
            last_shot=_at(8, 50),  # 10 min into the 15 min cooldown
            infiltration=InfiltrationState.SETTLED,
        )
    )
    assert verdict.fire is None
    assert verdict.suppressed_by == SUPPRESSED_BY_COOLDOWN


def test_a_cooling_down_infiltrating_tick_reports_the_cooldown() -> None:
    """The cooldown is the binding constraint, so it is the reason reported."""
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(
        _inputs(
            _at(9),
            vwc=40.0,
            last_shot=_at(8, 50),
            infiltration=InfiltrationState.INFILTRATING,
        )
    )
    assert verdict.suppressed_by == SUPPRESSED_BY_COOLDOWN


def test_a_never_watered_growspace_is_not_gated() -> None:
    """Without a confirmed last shot the backstop has no anchor, so the gate opens."""
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(
        _inputs(
            _at(9),
            vwc=40.0,
            last_shot=None,
            infiltration=InfiltrationState.INFILTRATING,
        )
    )
    assert verdict.fire is not None
    assert verdict.suppressed_by is None


@pytest.mark.parametrize(
    ("last_shot", "fires"),
    [
        pytest.param(_at(8, 15), False, id="at_the_backstop"),
        pytest.param(_at(8, 14), True, id="past_the_backstop"),
    ],
)
def test_the_backstop_releases_a_stuck_gate(last_shot: datetime, fires: bool) -> None:
    """A persistently-rising signal may not block P1 all day: 3 x 15 min = 45 min."""
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.tick(
        _inputs(
            _at(9),
            vwc=40.0,
            last_shot=last_shot,
            infiltration=InfiltrationState.INFILTRATING,
        )
    )
    assert (verdict.fire is not None) is fires


def test_the_backstop_scales_with_the_interval_feedback_factor() -> None:
    """A lengthened cooldown lengthens the backstop proportionally: 3 x 15 x 2 = 90."""
    machine = SteeringPhaseMachine("gs1")
    still_gated = machine.tick(
        _inputs(
            _at(9),
            vwc=40.0,
            last_shot=_at(7, 45),  # 75 min: past the doubled backstop of a factor of 1
            interval_factor=2.0,
            infiltration=InfiltrationState.INFILTRATING,
        )
    )
    assert still_gated.suppressed_by == SUPPRESSED_BY_INFILTRATING
    released = machine.tick(
        _inputs(
            _at(9),
            vwc=40.0,
            last_shot=_at(7, 29),  # 91 min
            interval_factor=2.0,
            infiltration=InfiltrationState.INFILTRATING,
        )
    )
    assert released.fire is not None


def test_the_p1_to_p2_transition_tick_backstops_on_the_post_reset_factor() -> None:
    """The tick that resets the composer uses 1.0, so its backstop is the unscaled one."""
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=56.0))  # reaches target; machine is still in P1
    verdict = machine.tick(
        _inputs(
            _at(10),
            vwc=50.0,
            last_shot=_at(9, 5),  # 55 min: past 3 x 15 x 1.0, inside 3 x 15 x 2.0
            interval_factor=2.0,
            infiltration=InfiltrationState.INFILTRATING,
        )
    )
    assert verdict.fire is not None


# ── the Infiltration Gate's logbook edges (ADR-0031 decision 6) ───────────────


def _held_tick(machine: SteeringPhaseMachine, minute: int = 0) -> str | None:
    """Tick a P1 growspace whose substrate is still infiltrating; return the note."""
    return machine.tick(
        _inputs(
            _at(9, minute),
            vwc=40.0,
            last_shot=_at(8, 30),
            infiltration=InfiltrationState.INFILTRATING,
        )
    ).infiltration_note


def _settled_tick(machine: SteeringPhaseMachine, minute: int = 0) -> str | None:
    """Tick the same growspace with the substrate settled; return the note."""
    return machine.tick(
        _inputs(
            _at(9, minute),
            vwc=40.0,
            last_shot=_at(8, 30),
            infiltration=InfiltrationState.SETTLED,
        )
    ).infiltration_note


@pytest.mark.parametrize(
    ("was_held", "now_held", "expected"),
    [
        pytest.param(False, True, INFILTRATION_HELD_MESSAGE, id="hold_begins"),
        pytest.param(True, False, INFILTRATION_RELEASED_MESSAGE, id="hold_releases"),
        pytest.param(True, True, None, id="still_held"),
        pytest.param(False, False, None, id="still_open"),
    ],
)
def test_the_gate_note_is_produced_on_the_edges_only(
    was_held: bool, now_held: bool, expected: str | None
) -> None:
    """The pure half of the latch: text on the transitions, silence in between."""
    assert infiltration_gate_note(was_held, now_held) == expected


def test_a_sustained_hold_logs_once() -> None:
    """The loop ticks every minute; a 15 min hold is one logbook entry, not 15."""
    machine = SteeringPhaseMachine("gs1")
    notes = [_held_tick(machine, minute) for minute in range(15)]
    assert notes[0] == INFILTRATION_HELD_MESSAGE
    assert all(note is None for note in notes[1:])


def test_the_stall_backstop_releases_the_hold() -> None:
    """The backstop firing a shot ends the hold, so it logs a release like any other."""
    machine = SteeringPhaseMachine("gs1")
    assert _held_tick(machine) == INFILTRATION_HELD_MESSAGE
    # 8:30 + 3 x 15 min: the first tick past the backstop fires despite the reading
    assert _held_tick(machine, 16) == INFILTRATION_RELEASED_MESSAGE


def test_the_release_logs_once_and_the_latch_re_arms() -> None:
    """A later hold must log again, so the release has to disarm the latch."""
    machine = SteeringPhaseMachine("gs1")
    assert _held_tick(machine, 0) == INFILTRATION_HELD_MESSAGE
    assert _settled_tick(machine, 1) == INFILTRATION_RELEASED_MESSAGE
    assert _settled_tick(machine, 2) is None
    assert _held_tick(machine, 3) == INFILTRATION_HELD_MESSAGE


def test_a_growspace_that_never_holds_never_logs() -> None:
    """Ordinary firing ticks stay silent — no release entry without a hold."""
    machine = SteeringPhaseMachine("gs1")
    assert all(_settled_tick(machine, minute) is None for minute in range(3))


def test_a_cooling_down_tick_releases_the_hold() -> None:
    """The shot fired that ended the hold, so the next tick's cooldown is a release."""
    machine = SteeringPhaseMachine("gs1")
    assert _held_tick(machine) == INFILTRATION_HELD_MESSAGE
    verdict = machine.tick(
        _inputs(
            _at(9, 10),
            vwc=40.0,
            last_shot=_at(9, 5),  # inside the 15 min cooldown
            infiltration=InfiltrationState.INFILTRATING,
        )
    )
    assert verdict.suppressed_by == SUPPRESSED_BY_COOLDOWN
    assert verdict.infiltration_note == INFILTRATION_RELEASED_MESSAGE


def test_satisfied_demand_is_not_a_release() -> None:
    """VWC crossing the P2 trigger skips the gate entirely; the hold still stands."""
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=56.0))  # reaches target, enters P2

    def _p2_tick(minute: int, vwc: float) -> str | None:
        return machine.tick(
            _inputs(
                _at(10, minute),
                vwc=vwc,
                last_shot=_at(9, 30),
                infiltration=InfiltrationState.INFILTRATING,
            )
        ).infiltration_note

    assert _p2_tick(0, 50.0) == INFILTRATION_HELD_MESSAGE  # below the 53% trigger
    assert _p2_tick(1, 56.0) is None  # demand vanished, not the gate releasing
    assert _p2_tick(2, 50.0) is None  # still the same hold


@pytest.mark.parametrize(
    "closing_tick",
    [
        pytest.param(
            lambda machine: machine.tick(_inputs(_at(19), vwc=40.0)),
            id="window_closed",
        ),
        pytest.param(lambda machine: machine.mark_no_sensor(), id="no_sensor"),
        pytest.param(
            lambda machine: machine.mark_sensor_unavailable(), id="sensor_dropout"
        ),
    ],
)
def test_leaving_the_shot_decision_releases_the_hold(
    closing_tick: Callable[[SteeringPhaseMachine], SteeringTickVerdict],
) -> None:
    """A hold at window close must not stay latched into the next day."""
    machine = SteeringPhaseMachine("gs1")
    assert _held_tick(machine) == INFILTRATION_HELD_MESSAGE
    assert closing_tick(machine).infiltration_note == INFILTRATION_RELEASED_MESSAGE
    assert _held_tick(machine, 5) == INFILTRATION_HELD_MESSAGE


def test_a_sensor_dropout_releases_without_disabling_steering() -> None:
    """Unlike a missing sensor, a dropout keeps the phase — it only ends the hold."""
    machine = SteeringPhaseMachine("gs1")
    _held_tick(machine)
    verdict = machine.mark_sensor_unavailable()
    assert verdict.phase == PHASE_P1
    assert verdict.phase_changed is False
    assert verdict.infiltration_note == INFILTRATION_RELEASED_MESSAGE


def test_the_daily_reset_leaves_the_latch_alone() -> None:
    """Infiltration is physical, not daily state (ADR-0031): midnight may not re-arm it."""
    machine = SteeringPhaseMachine("gs1")
    assert _held_tick(machine) == INFILTRATION_HELD_MESSAGE
    machine.reset()
    assert _held_tick(machine, 1) is None
    assert _settled_tick(machine, 2) == INFILTRATION_RELEASED_MESSAGE


def test_volume_change_note_is_not_conflated_with_the_reason() -> None:
    """A firing tick can still carry a volume-change note; the two are separate."""
    machine = SteeringPhaseMachine("gs1")
    strategy = _volume_strategy()
    machine.tick(_inputs(_at(9), vwc=40.0, strategy=strategy))
    verdict = machine.tick(
        _inputs(_at(9, 20), vwc=40.0, strategy=strategy, live_plant_count=2)
    )
    assert verdict.fire is not None
    assert verdict.volume_change_note == "shot volume 1200→800 ml: plant count 3→2"
    assert verdict.suppressed_by is None


def test_zero_volume_suppression_keeps_its_volume_change_note() -> None:
    """A count change down to a zero-size shot reports both the note and the reason."""
    machine = SteeringPhaseMachine("gs1")
    strategy = _volume_strategy()
    machine.tick(_inputs(_at(9), vwc=40.0, strategy=strategy))
    strategy.p1_shot_volume_percent = 0.0
    verdict = machine.tick(
        _inputs(_at(9, 20), vwc=40.0, strategy=strategy, live_plant_count=2)
    )
    assert verdict.fire is None
    assert verdict.suppressed_by == SUPPRESSED_BY_ZERO_VOLUME
    assert verdict.volume_change_note == "shot volume 1200→0 ml: plant count 3→2"


# ── disabled / idle states ────────────────────────────────────────────────────


def test_mark_no_sensor_disables_with_no_canonical_phase() -> None:
    machine = SteeringPhaseMachine("gs1")
    verdict = machine.mark_no_sensor()
    assert verdict.phase == PHASE_DISABLED
    assert verdict.canonical is None
    assert verdict.phase_changed is True
    repeat = machine.mark_no_sensor()
    assert repeat.phase_changed is False


# ── projected shot window ─────────────────────────────────────────────────────


def test_projection_none_when_strategy_disabled() -> None:
    machine = SteeringPhaseMachine("gs1")
    strategy = IrrigationStrategy(enabled=False)
    assert machine.projected_shot_window(strategy, 12, None, 1.0, _at(9)) is None


def test_projection_rolls_to_tomorrow_from_p3() -> None:
    machine = SteeringPhaseMachine("gs1")  # starts in P3
    window = machine.projected_shot_window(_strategy(), 12, None, 1.0, _at(20))
    assert window == {
        "start": _at(7, 0, day=16).isoformat(),
        "end": _at(16, 0, day=16).isoformat(),
    }


def test_projection_in_p1_spans_now_to_p2_stop() -> None:
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=40.0))
    window = machine.projected_shot_window(_strategy(), 12, None, 1.0, _at(9, 5))
    assert window == {
        "start": _at(9, 5).isoformat(),
        "end": _at(16).isoformat(),
    }


def test_projection_in_p0_ends_at_p0_end() -> None:
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(6, 30), vwc=40.0))
    window = machine.projected_shot_window(_strategy(), 12, None, 1.0, _at(6, 35))
    assert window is not None
    assert window["end"] == _at(7).isoformat()


def test_projection_cooldown_pushes_start() -> None:
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=40.0))
    window = machine.projected_shot_window(_strategy(), 12, _at(9), 1.0, _at(9, 5))
    assert window is not None
    assert window["start"] == _at(9, 15).isoformat()  # 15 min interval cooldown


def test_projection_closed_window_rolls_to_tomorrow() -> None:
    machine = SteeringPhaseMachine("gs1")
    machine.tick(_inputs(_at(9), vwc=40.0))
    # Cooldown would end after today's p2_stop → tomorrow's window
    window = machine.projected_shot_window(
        _strategy(p2_shot_interval_minutes=15, p1_shot_interval_minutes=15),
        12,
        _at(15, 55),
        1.0,
        _at(15, 56),
    )
    assert window == tomorrows_shot_window(_strategy(), 12, _at(15, 56).date(), UTC)


def test_tomorrows_window_spans_p0_end_to_p2_stop() -> None:
    window = tomorrows_shot_window(_strategy(), 12, _at(12).date(), UTC)
    assert window == {
        "start": _at(7, 0, day=16).isoformat(),
        "end": _at(16, 0, day=16).isoformat(),
    }


# ── restart restore and the Startup Inhibit (#786) ────────────────────────────
#
# Defaults: lights-on 06:00, P0 until 07:00, target 55 %, dryback 2 % (P2
# trigger 53 %). P2's interval is set to 30 min, twice P1's 15, so a cooldown
# measured with the wrong phase's interval shows up as a shot 15 minutes early.

TODAY = date(2023, 6, 15)


def _p2_strategy(**overrides) -> IrrigationStrategy:
    overrides.setdefault("p2_shot_interval_minutes", 30)
    return _strategy(**overrides)


def test_a_fresh_machine_mid_p2_re_enters_the_p1_ramp() -> None:
    """The defect restore exists for: nothing says P1 already completed today."""
    machine = SteeringPhaseMachine()
    verdict = machine.tick(_inputs(_at(14), 54.0, _p2_strategy()))
    assert verdict.phase == PHASE_P1
    assert verdict.fire is not None


def test_restore_after_p1_completed_today_resumes_in_p2() -> None:
    machine = SteeringPhaseMachine()
    machine.restore(TODAY, TODAY)

    # Below target by design but above the P2 trigger: nothing to do.
    verdict = machine.tick(_inputs(_at(14), 54.0, _p2_strategy(), last_shot=_at(9, 30)))

    assert verdict.phase == PHASE_P2
    assert verdict.fire is None
    assert verdict.suppressed_by is None
    # The resumed day does not re-announce a completion it merely restored.
    assert verdict.p1_completed_on is None


def test_restored_p2_cooldown_is_measured_from_the_persisted_last_shot() -> None:
    strategy = _p2_strategy()
    machine = SteeringPhaseMachine()
    machine.restore(TODAY, TODAY)

    # 15 minutes after the last shot: P1's interval would allow it, P2's not.
    held = machine.tick(_inputs(_at(14), 50.0, strategy, last_shot=_at(13, 45)))
    fired = machine.tick(_inputs(_at(14, 15), 50.0, strategy, last_shot=_at(13, 45)))

    assert held.phase == PHASE_P2
    assert held.fire is None
    assert held.suppressed_by == SUPPRESSED_BY_COOLDOWN
    assert fired.fire == ShotRequest(
        phase="P2", base_seconds=strategy.p2_shot_duration_seconds
    )


def test_restore_before_p1_completes_resumes_p1_with_the_persisted_cooldown() -> None:
    strategy = _p2_strategy()
    machine = SteeringPhaseMachine()
    machine.restore(None, TODAY)

    held = machine.tick(_inputs(_at(10), 50.0, strategy, last_shot=_at(9, 50)))
    fired = machine.tick(_inputs(_at(10, 5), 50.0, strategy, last_shot=_at(9, 50)))

    assert held.phase == PHASE_P1
    assert held.suppressed_by == SUPPRESSED_BY_COOLDOWN
    assert fired.fire == ShotRequest(
        phase="P1", base_seconds=strategy.p1_shot_duration_seconds
    )


def test_restore_ignores_a_completion_from_another_day() -> None:
    machine = SteeringPhaseMachine()
    machine.restore(date(2023, 6, 14), TODAY)

    verdict = machine.tick(_inputs(_at(10), 50.0, _p2_strategy()))

    assert verdict.phase == PHASE_P1


def test_restored_completion_survives_the_lights_on_date_guard() -> None:
    """A restart during P0 must not lose the flag to the first lights-on reset."""
    machine = SteeringPhaseMachine()
    machine.restore(TODAY, TODAY)

    assert machine.tick(_inputs(_at(6, 30), 50.0)).phase == PHASE_P0
    assert machine.tick(_inputs(_at(8), 54.0)).phase == PHASE_P2


def test_midnight_reset_after_restore_starts_the_next_day_in_p1() -> None:
    machine = SteeringPhaseMachine()
    machine.restore(TODAY, TODAY)
    machine.reset()

    verdict = machine.tick(_inputs(_at(8, day=16), 54.0))

    assert verdict.phase == PHASE_P1


def test_the_completion_tick_carries_its_local_date_and_no_other_does() -> None:
    machine = SteeringPhaseMachine()

    ramping = machine.tick(_inputs(_at(9), 50.0))
    completing = machine.tick(_inputs(_at(9, 30), 56.0))
    after = machine.tick(_inputs(_at(9, 31), 56.0))

    assert ramping.p1_completed_on is None
    assert completing.p1_completed_on == TODAY
    assert after.p1_completed_on is None


def test_a_completion_that_skips_p2_still_carries_its_date() -> None:
    machine = SteeringPhaseMachine()

    verdict = machine.tick(_inputs(_at(9, 30), 56.0, _strategy(skip_p2_after_p1=True)))

    assert verdict.phase == PHASE_P3
    assert verdict.p1_completed_on == TODAY


def test_the_startup_inhibit_withholds_the_shot_but_the_phase_still_moves() -> None:
    machine = SteeringPhaseMachine()

    held = machine.tick(_inputs(_at(10), 50.0, startup_inhibited=True))
    completing = machine.tick(_inputs(_at(10, 1), 56.0, startup_inhibited=True))

    assert held.phase == PHASE_P1
    assert held.fire is None
    assert held.suppressed_by == SUPPRESSED_BY_STARTUP
    assert completing.p1_completed_on == TODAY


def test_the_startup_inhibit_is_reported_ahead_of_the_cooldown() -> None:
    machine = SteeringPhaseMachine()

    verdict = machine.tick(
        _inputs(_at(10), 50.0, last_shot=_at(9, 59), startup_inhibited=True)
    )

    assert verdict.suppressed_by == SUPPRESSED_BY_STARTUP


def test_boundaries_follow_light_edits_and_date_rollover() -> None:
    """Reusing a parsed clock must not freeze the schedule or its local date."""
    strategy = _strategy(lights_on_time="06:00:00")
    assert phase_boundary_times(strategy, 12, _at(12).date(), UTC).lights_on == _at(6)
    strategy.lights_on_time = "08:30"
    assert phase_boundary_times(strategy, 12, _at(12).date(), UTC).lights_on == _at(
        8, 30
    )
    strategy.detected_lights_on_time = "05:00:00"
    assert phase_boundary_times(
        strategy, 12, _at(12, day=16).date(), UTC
    ).lights_on == _at(5, day=16)
