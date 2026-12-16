"""Irrigation configurations, tank states, and crop steering targets."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from enum import StrEnum
from typing import Any

from custom_components.growspace_manager.const import (
    ShotSizingMode,
    SteeringMode,
    SubstrateMediaType,
)
import homeassistant.util.dt as dt_util

from .base import BaseModel, _sanitize_numeric_fields
from .irrigation_recipe import AppliedRecipe
from .types import IrrigationScheduleItem

__all__ = [
    "ZONE_CONFIG_FIELDS",
    "CropSteeringState",
    "DrainConfig",
    "DrainReading",
    "ECRampCurve",
    "ECRampPoint",
    "ECTargetRange",
    "GrowspaceIrrigationConfig",
    "IrrigationConfig",
    "IrrigationStrategy",
    "IrrigationTank",
    "LightCycle",
    "SteeringStrategy",
    "SubstrateEvent",
    "SubstrateHistory",
    "SubstrateProfile",
    "TankWaterEvent",
    "TankWaterHistory",
    "normalize_schedule_items",
]


@dataclass(slots=True)
class SubstrateProfile(BaseModel):
    """Per-growspace description of the growing medium.

    Holds the media type and the substrate volume per pot in liters. Combined
    with the live plant count it yields the total substrate volume that backs
    percent-of-volume shot sizing in Volume Mode (see ADR-0011). A profile is
    considered "set" once ``liters_per_pot`` is a positive number.
    """

    media_type: SubstrateMediaType = SubstrateMediaType.COCO
    liters_per_pot: float = 0.0

    @property
    def is_configured(self) -> bool:
        """Return True when the profile carries a usable per-pot volume."""
        return self.liters_per_pot > 0.0


# Legacy shared shot fields and the per-phase fields they seed on migration.
# Integer strategy fields an old store may hold as floats or strings.
_INTEGER_STRATEGY_FIELDS = (
    "p0_duration_minutes",
    "p2_stop_before_lights_off_minutes",
    "p1_shot_duration_seconds",
    "p1_shot_interval_minutes",
    "p2_shot_duration_seconds",
    "p2_shot_interval_minutes",
    # Legacy shared shot fields, before they are seeded into both phases.
    "shot_duration_seconds",
    "shot_interval_minutes",
)

_LEGACY_SHOT_FIELD_MAP: dict[str, tuple[str, str]] = {
    "shot_duration_seconds": (
        "p1_shot_duration_seconds",
        "p2_shot_duration_seconds",
    ),
    "shot_interval_minutes": (
        "p1_shot_interval_minutes",
        "p2_shot_interval_minutes",
    ),
}


@dataclass(slots=True)
class SteeringStrategy(BaseModel):
    """The crop-steering strategy an [[Irrigation Zone]] owns (ADR-0057).

    Every field of the strategy except the lights: those stay with the
    growspace as its [[LightCycle]], because the steering *day* is one per
    growspace just as the lights are. :class:`IrrigationStrategy` is the two
    put back together, which is what the steering code reads.

    Shot duration and interval are configured per steering phase: P1 (ramp-up)
    and P2 (maintenance) each carry their own pair — the P1:P2 difference is a
    steering lever in its own right (fewer/larger shots = generative).
    """

    enabled: bool = False
    p0_duration_minutes: int = 60
    p2_stop_before_lights_off_minutes: int = 120
    target_vwc_percent: float = 55.0
    maintenance_dryback_percent: float = 2.0
    p1_shot_duration_seconds: int = 10
    p1_shot_interval_minutes: int = 15
    p2_shot_duration_seconds: int = 10
    p2_shot_interval_minutes: int = 15

    # ── Skip P2 (workspace#131) ─────────────────────────────────────────────
    # A phase-transition rule, not a timing value: when True the [[Steering
    # Phase Machine]] sends a completed P1 straight to P3 and P2 never runs.
    # Deliberately stored beside the P2 fields it bypasses rather than clearing
    # them — the P2 pair keeps whatever the grower configured, so turning this
    # back off restores the ordinary P1 → P2 → P3 day with nothing to re-enter.
    skip_p2_after_p1: bool = False

    # Shot Sizing Mode (ADR-0011). SECONDS is the default first-class behavior;
    # VOLUME expresses shot sizes as a percent of substrate volume and is only
    # active when a substrate profile and pump flow rate are both configured.
    shot_sizing_mode: ShotSizingMode = ShotSizingMode.SECONDS
    substrate_profile: SubstrateProfile = field(default_factory=SubstrateProfile)
    # Per-phase shot sizes as a percent of total substrate volume (Volume Mode).
    p1_shot_volume_percent: float = 4.0
    p2_shot_volume_percent: float = 4.0

    # ── Adaptive Shot Control (ADR-0014) ────────────────────────────────────
    # Master toggle over the VWC feedback controller, which adapts both shot
    # size (VWC Feedback Scale Factor) and shot spacing (Interval Feedback Scale
    # Factor) from the substrate's response to the previous shot. Defaults True
    # to preserve the previously always-on size feedback; disabling it is the
    # new capability. Size and interval share the aggressiveness/recovery gains;
    # only the bounds differ (size floor < 1.0, interval ceiling > 1.0).
    dynamic_shot_enabled: bool = True
    dynamic_aggressiveness: float = 1.0
    dynamic_recovery: float = 0.1
    dynamic_shot_size_floor: float = 0.5
    dynamic_interval_ceiling: float = 1.5

    # ── Pore EC Target Band + EC Modulation ─────────────────────────────────
    # Explicit min/max pore-EC band (mS/cm) that EC Modulation steers toward.
    # DELIBERATELY DISTINCT from the per-stage *feed* EC ranges (ECTargetRange):
    # pore EC legitimately runs above feed EC when stacking, so the two must
    # never be conflated (CONTEXT.md "Pore EC Target Band"). Both None => no
    # band configured; combined with ``ec_modulation_enabled`` defaulting False,
    # existing stored configs deserialize unchanged (modulation off, factor 1.0).
    pore_ec_target_min: float | None = None
    pore_ec_target_max: float | None = None
    # Opt-in: when False (or the band/sensors are absent), EC Modulation is
    # inert and the modulation factor is exactly 1.0.
    ec_modulation_enabled: bool = False

    # ── Steering Mode (declared intent, ADR-0012) ───────────────────────────
    # The grower's declared steering intent. None means undeclared (never
    # stamped) — a real third state distinct from an explicit BALANCED, so
    # Intent Deviation reads null until the first stamp. The coordinator never
    # reads this; selecting a mode stamps preset values into the explicit
    # fields above. Existing stored configs deserialize with None unchanged.
    declared_steering_mode: SteeringMode | None = None

    # The detached portable values and revision last stamped into this zone.
    # Drift is resolved against this copy; library edits only report an update.
    applied_recipe: AppliedRecipe | None = None
    recipe_applied_at: str | None = None

    # ── Irrigation Program binding (ADR-0045) ───────────────────────────────
    # Which grower-authored [[Irrigation Program]] this growspace follows.
    # The binding is **explicit** on purpose: ``ECRampCurve`` binds implicitly
    # by first stage match in dictionary order, so which curve drives a
    # growspace is an accident of insertion — a footgun this deliberately does
    # not repeat. None means unbound. The control loop never reads it either:
    # a program is a plan, and nothing applies from it without a stamp.
    irrigation_program_id: str | None = None

    @classmethod
    def __pre_deserialize__(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Migrate legacy shared shot fields by seeding both phases.

        Stored configs predating the per-phase split carry only
        ``shot_duration_seconds`` / ``shot_interval_minutes``; those values seed
        both phases' fields so behavior is unchanged until a user edits one.
        Explicit per-phase values always win over the legacy keys. An integer
        field stored as an unparsable string falls back to its default.
        """
        data = data.copy()
        for legacy_key, phase_keys in _LEGACY_SHOT_FIELD_MAP.items():
            if legacy_key in data:
                legacy_value = data.pop(legacy_key)
                for phase_key in phase_keys:
                    data.setdefault(phase_key, legacy_value)
        for key in _INTEGER_STRATEGY_FIELDS:
            if key in data:
                try:
                    data[key] = int(float(data[key]))
                except ValueError, TypeError:
                    del data[key]
        return _sanitize_numeric_fields(cls, data)

    @classmethod
    def __post_serialize__(cls, d: dict[str, Any]) -> dict[str, Any]:
        """Mirror the P1 values onto the legacy keys.

        Keeps older readers (frontend card pending its per-phase update,
        rollbacks to earlier integration versions) working until they adopt
        the per-phase fields. Deserialization prefers the per-phase keys, so
        the mirror is lossless.
        """
        d["shot_duration_seconds"] = d["p1_shot_duration_seconds"]
        d["shot_interval_minutes"] = d["p1_shot_interval_minutes"]
        return d

    @property
    def shot_duration_seconds(self) -> int:
        """Deprecated alias for the shared shot duration; reads the P1 value."""
        return self.p1_shot_duration_seconds

    @shot_duration_seconds.setter
    def shot_duration_seconds(self, value: int) -> None:
        """Preserve legacy shared semantics by writing both phases."""
        self.p1_shot_duration_seconds = value
        self.p2_shot_duration_seconds = value

    @property
    def shot_interval_minutes(self) -> int:
        """Deprecated alias for the shared shot interval; reads the P1 value."""
        return self.p1_shot_interval_minutes

    @shot_interval_minutes.setter
    def shot_interval_minutes(self, value: int) -> None:
        """Preserve legacy shared semantics by writing both phases."""
        self.p1_shot_interval_minutes = value
        self.p2_shot_interval_minutes = value


class LightsOnSource(StrEnum):
    """Where the lights-on that anchors the steering day came from."""

    PLANNED = "planned"
    DETECTED = "detected"
    CONFIGURED = "configured"


@dataclass(slots=True)
class LightCycle(BaseModel):
    """When a growspace's lights come on, which its zones all steer by.

    Kept by the growspace rather than by any [[Irrigation Zone]] (ADR-0057):
    the lights are one per growspace, so the steering day is too. See
    **Light Cycle Tracking** for ``detected_lights_on_time``, which is observed
    rather than configured and wins over ``lights_on_time`` when present.
    """

    lights_on_time: str = "06:00:00"
    auto_light_tracking: bool = False
    detected_lights_on_time: str | None = None


@dataclass(slots=True)
class IrrigationStrategy(SteeringStrategy):
    """One zone's steering strategy with its growspace's lights put back in.

    Not stored anywhere: it is composed by
    ``domain.irrigation_zone.effective_strategy`` for the code that steers and
    the payload that shows it, and split back by ``apply_effective_irrigation``
    after an edit. Its shape is the pre-zones ``irrigation_strategy``, so the
    wire, recipes and every steering computation read exactly what they did.

    ``planned_lights_on_time`` is derived rather than stored: planned main
    lights-on while the growspace allows Supplemental Light Windows outside the
    main-light cycle, else ``None`` (ADR-0074). Nothing splits it back.
    """

    lights_on_time: str = "06:00:00"
    auto_light_tracking: bool = False
    detected_lights_on_time: str | None = None
    planned_lights_on_time: str | None = None

    def steering_lights_on(self) -> tuple[str, LightsOnSource]:
        """Return the lights-on the steering day starts at, and where it is from.

        The one place the precedence is written: planned, then detected, then
        configured.
        """
        if self.planned_lights_on_time:
            return self.planned_lights_on_time, LightsOnSource.PLANNED
        if self.detected_lights_on_time:
            return self.detected_lights_on_time, LightsOnSource.DETECTED
        return self.lights_on_time, LightsOnSource.CONFIGURED


@dataclass(slots=True)
class TankWaterEvent(BaseModel):
    """A single water event derived from tank level change."""

    timestamp: str = ""
    liters: float = 0.0
    pct_delta: float = 0.0  # positive = refill, negative = consumption
    event_type: str = "consumption"  # "consumption" | "refill"


@dataclass(slots=True)
class TankWaterHistory(BaseModel):
    """Rolling 7-day history of tank level snapshots and water events."""

    # Raw level readings: [{"timestamp": ISO, "level_pct": float}]
    snapshots: list[dict[str, Any]] = field(default_factory=list)
    # Derived consumption / refill events
    events: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class SubstrateEvent(BaseModel):
    """A single measured substrate dryback event.

    ``dryback`` is expressed in absolute VWC percentage points (peak - trough),
    never relative to the peak (see CONTEXT.md "Dryback").
    """

    event_type: str = "in_cycle"  # "overnight" | "in_cycle"
    peak_timestamp: str = ""
    trough_timestamp: str = ""
    peak_vwc: float = 0.0
    trough_vwc: float = 0.0
    dryback: float = 0.0


@dataclass(slots=True)
class SubstrateHistory(BaseModel):
    """Rolling history of measured substrate dryback events.

    Holds the persisted output of the SubstrateTracker plus the minimal pending
    state needed to resume an in-flight dryback window after a restart. A peak
    that is still awaiting its trough is stored in ``pending_*`` so a mid-night
    HA restart can pick the window back up rather than discarding it.
    """

    events: list[dict[str, Any]] = field(default_factory=list)

    # Pending overnight peak: settled VWC peak recorded after the day's last
    # shot, awaiting the next day's first-shot trough. Persists across restarts.
    pending_overnight_peak: float | None = None
    pending_overnight_peak_ts: str | None = None
    # Running minimum seen since the pending overnight peak (the trough so far).
    pending_overnight_trough: float | None = None
    pending_overnight_trough_ts: str | None = None

    # Pending in-cycle peak: settled VWC peak after a P2 shot, awaiting the next
    # P2 shot's pre-shot trough.
    pending_incycle_peak: float | None = None
    pending_incycle_peak_ts: str | None = None
    pending_incycle_trough: float | None = None
    pending_incycle_trough_ts: str | None = None

    # Lit-period maximum, the zero-shot-day fallback for the overnight peak.
    lit_period_max: float | None = None
    lit_period_max_ts: str | None = None

    # ISO date (local) of the day whose shots are currently being tracked, used
    # to detect day rollover for the lit-period-max reset.
    current_day: str | None = None
    # Whether any shot fired during current_day (drives the zero-shot fallback).
    shots_today: int = 0

    # ── Daily pore-EC trend state ───────────────────────────────────────────
    # Day-start (earliest) and latest averaged pore-EC readings for the current
    # local day, the inputs to the rising/stable/falling EC trend. Persisted so
    # a mid-day restart resumes the day's baseline rather than restarting it.
    # ``ec_trend_day`` guards the daily reset (mirrors ``current_day`` but is
    # driven by pore-EC readings, which may arrive independently of VWC).
    ec_trend_day: str | None = None
    ec_day_start_value: float | None = None
    ec_day_start_ts: str | None = None
    ec_latest_value: float | None = None
    ec_latest_ts: str | None = None

    # ── Steering state a restart must not forget (#786) ─────────────────────
    # When the pump last confirmed ON for an irrigation cycle — the anchor of
    # every steering cooldown. The coordinator's ``last_cycle_timestamp`` reads
    # and writes this field rather than a copy of it, so the value the cooldown
    # uses and the value a restart restores are one and the same.
    last_confirmed_shot_at: str | None = None
    # The local ISO date P1 reached its target. A restart on that date resumes
    # in P2 instead of re-entering the ramp; on any other date it means nothing.
    p1_completed_on: str | None = None
    reference_days: list[dict[str, Any]] = field(default_factory=list)
    reference_window: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class IrrigationTank(BaseModel):
    """Configuration for an irrigation tank."""

    sensor_entity: str
    name: str = "Tank"
    warning_level: float = 30.0  # Percentage threshold for warnings and prediction
    enable_prediction: bool = True  # Enable depletion prediction
    enable_lights_bias: bool = False  # Segregate rates by lights on/off
    enable_vpd_weighting: bool = False  # Apply VPD-based multiplier
    volume_liters: float | None = None
    # How long the sensor may go without reporting before its level is
    # stale — an Unknown Tank Level (ADR-0050). Long by default, because some
    # tank sensors only report when the level changes; 0 switches it off.
    stale_after_minutes: int = 120
    last_recorded_level: float | None = None
    peak_level: float | None = None
    water_history: TankWaterHistory = field(default_factory=TankWaterHistory)


@dataclass(slots=True)
class ECTargetRange(BaseModel):
    """Per-stage feed EC target range for irrigation nutrient targeting."""

    stage: str
    feed_ec_min: float = 0.0
    feed_ec_max: float = 0.0


@dataclass(slots=True)
class GrowspaceIrrigationConfig(BaseModel):
    """The irrigation settings a growspace keeps for all of its zones (ADR-0057).

    The supply and the drain, the daily caps, the safety windows and policies:
    everything shared by the zones one pump feeds. What each zone owns — its
    flow rate, schedule, trigger and phase — is on :class:`IrrigationZone`;
    :class:`IrrigationConfig` is the two put back together.
    """

    irrigation_pump_entity: str | None = None
    drain_pump_entity: str | None = None
    drain_duration: int | None = None
    drain_times: list[IrrigationScheduleItem] = field(default_factory=list)
    # Legacy irrigation copy of the vegetative photoperiod. Boundary math uses
    # EnvironmentConfig via resolve_day_hours(), but keeping this default aligned
    # avoids two backend models assigning different meanings to an omitted value.
    veg_day_hours: int = 18
    daily_volume_cap_liters: float | None = 20.0
    max_cycles_per_day: int | None = 24
    max_cycle_seconds: int = 600
    skip_during_dark: bool = False
    pause_on_low_tank: bool = True
    log_to_logbook: bool = True
    ec_target_ranges: list[ECTargetRange] = field(default_factory=list)
    auto_advance_p1_to_p2: bool = False
    auto_advance_p2_to_p3: bool = False
    # Whether reaching a new week of the bound [[Irrigation Program]] stamps
    # that slot's recipe unattended. Opt-in and defaulting off, exactly as the
    # two phase flags above are, because it is the same kind of consent: the
    # grower saying in advance that something other than their own gesture may
    # move water. With it off the growspace reports that a new week's recipe is
    # available and waits (ADR-0045).
    program_auto_advance: bool = False
    halt_on_runoff_ec_threshold: float | None = None
    # How long every automatic cycle is held after a start or reload, at
    # minimum; the Startup Inhibit also waits for each control sensor to
    # report (#786).
    startup_grace_minutes: int = 5
    # How long a tank may be at an Unknown Tank Level before the Pump Cycle
    # Gate refuses on it and its Tank Offline Alert goes out; the last valid
    # reading stands in meanwhile (ADR-0050).
    tank_unknown_grace_minutes: int = 10
    # The longest a control sensor (substrate moisture, pore EC) may go without
    # reporting before its reading is stale: the cap on its Observation
    # Validity Window, which is shorter for a sensor seen to report more often.
    # 0 switches staleness off (#789).
    sensor_stale_after_minutes: int = 30
    # How long the moisture sensor may be invalid — shots are withheld from the
    # first minute — before its one alert per episode goes out (#789).
    sensor_alert_delay_minutes: int = 15
    # Whether a moisture reading of exactly 0 is implausible, for probes that
    # read 0 in air when pulled out of the substrate (#789).
    moisture_zero_is_implausible: bool = False
    # What a managed pump reading ON outside any cycle of ours leads to (#793):
    # "alert" treats it as a person's and holds automatic irrigation while it
    # lasts; "enforce_off" switches it off and latches a Fault.
    unexpected_on_policy: str = "alert"

    @classmethod
    def __pre_deserialize__(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Normalize the drain schedule's legacy item spellings."""
        data = _sanitize_numeric_fields(cls, data)
        if isinstance(data.get("drain_times"), list):
            data["drain_times"] = normalize_schedule_items(data["drain_times"])
        return data


@dataclass(slots=True)
class IrrigationConfig(GrowspaceIrrigationConfig):
    """One zone's irrigation settings with its growspace's put back in.

    Not stored anywhere: composed by ``domain.irrigation_zone.effective_config``
    and split back by ``apply_effective_irrigation``. Its shape is the
    pre-zones ``irrigation_config``, so the wire and the gates read exactly
    what they did before zones existed.
    """

    irrigation_duration: int | None = None
    irrigation_times: list[IrrigationScheduleItem] = field(default_factory=list)
    pump_flow_rate_ml_per_sec: float = 0.0
    soil_trigger_percent: float | None = None
    min_interval_minutes: int = 5
    active_steering_phase: str = "p2"
    phase_changed_at: str | None = None

    @classmethod
    def __pre_deserialize__(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Normalize both schedules' legacy item spellings."""
        data = _sanitize_numeric_fields(cls, data)
        for key in ("irrigation_times", "drain_times"):
            if isinstance(data.get(key), list):
                data[key] = normalize_schedule_items(data[key])
        return data


# The fields IrrigationConfig carries that the growspace does not: the zone's
# (ADR-0057). Read off the two classes, so a new field lands on the right side.
ZONE_CONFIG_FIELDS: tuple[str, ...] = tuple(
    f.name
    for f in fields(IrrigationConfig)
    if f.name not in {g.name for g in fields(GrowspaceIrrigationConfig)}
)


def normalize_schedule_items(items: list[Any]) -> list[Any]:
    """Return schedule items in the ``time``/``duration`` form the coordinator reads.

    Old stores wrote ``start_time`` and ``duration_seconds``; where both
    spellings are present the canonical one wins and the stale one is dropped.
    """
    normalized: list[Any] = []
    for item in items:
        if isinstance(item, dict):
            item = item.copy()
            if "start_time" in item and "time" not in item:
                item["time"] = item.pop("start_time")
            elif "start_time" in item and "time" in item:
                del item["start_time"]

            if "duration_seconds" in item and "duration" not in item:
                try:
                    item["duration"] = int(float(item.pop("duration_seconds")))
                except ValueError, TypeError:
                    item["duration"] = 60
            elif "duration_seconds" in item and "duration" in item:
                del item["duration_seconds"]

            if "duration" in item:
                try:
                    item["duration"] = int(float(item["duration"]))
                except ValueError, TypeError:
                    item["duration"] = 60
        normalized.append(item)
    return normalized


@dataclass(slots=True)
class DrainReading(BaseModel):
    """A single drain/runoff measurement."""

    timestamp: str = ""
    feed_ec: float = 0.0
    drain_ec: float = 0.0
    drain_volume_ml: float | None = None
    feed_volume_ml: float | None = None


@dataclass(slots=True)
class DrainConfig(BaseModel):
    """Drain EC monitoring configuration per growspace."""

    enabled: bool = False
    max_ec_delta: float = 0.7
    target_runoff_percent: float = 20.0
    readings: list[DrainReading] = field(default_factory=list)
    max_readings: int = 100


@dataclass(slots=True)
class CropSteeringState(BaseModel):
    """Tracks crop steering metrics for a growspace.

    ``dryback_percent`` is expressed in absolute VWC percentage points
    (peak - trough), never relative to the peak.
    """

    score: float = 0.0
    dryback_percent: float = 0.0
    peak_vwc: float = 0.0
    trough_vwc: float = 0.0
    # Measured pore-EC trend: "rising"/"stable"/"falling" when sensors report,
    # else None (unavailable). ``ec_trend_available`` distinguishes a measured
    # "stable" from "no pore-EC sensors", so the card shows its unlock hint only
    # in the latter case. ``ec_day_start``/``ec_current`` are the trend inputs.
    ec_trend: str | None = None
    ec_trend_available: bool = False
    ec_day_start: float | None = None
    ec_current: float | None = None
    # Steering Mode readout (ADR-0012). ``measured_classification`` is the
    # score-derived bucket (a measurement); ``intent_deviation`` compares it
    # against the declared mode ("on_target"/"more_generative"/"more_vegetative",
    # None when undeclared or no current reading). The score itself never bends
    # toward the declared mode. The declared intent itself is NOT mirrored here:
    # its single source of truth is the ``declared_steering_mode`` strategy
    # field, which the view-model payload already carries (one datum, one key).
    measured_classification: str = "balanced"
    intent_deviation: str | None = None
    # The runoff fill contribution to the shared EC axis (ADR-0016), in
    # [-0.3, 0.3]. 0.0 when no sustained runoff delta or a pore-EC trend already
    # set the axis. Surfaced so the score's EC contribution is explainable.
    runoff_score: float = 0.0
    last_updated: str = ""


@dataclass(slots=True)
class ECRampPoint(BaseModel):
    """A single point on an EC ramp curve."""

    week: int = 1
    ec_min: float = 0.0
    ec_max: float = 0.0


@dataclass(slots=True)
class ECRampCurve(BaseModel):
    """EC target curve for one growth stage of one growspace (ADR-0046).

    ``growspace_id`` is the explicit owner: a curve drives only its own
    growspace's [[Active Feed EC Target]], and at most one curve exists per
    ``(growspace_id, stage)``. An empty ``growspace_id`` marks a curve stored by
    the version that discarded the binding — it is inert and raises a repair.
    """

    id: str = ""
    growspace_id: str = ""
    name: str = ""
    stage: str = ""
    points: list[ECRampPoint] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: dt_util.utcnow().isoformat())
