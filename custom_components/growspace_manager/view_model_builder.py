"""View model builder for Growspace Manager.

Handles serialization and caching of frontend data models.
"""

from __future__ import annotations

from collections import defaultdict
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .crop_steering import get_crop_steering_state
from .domain.calibration_confidence import calibration_zones_view
from .domain.irrigation_recipe import recipe_has_drifted
from .domain.irrigation_zone import effective_config, effective_strategy
from .domain.plant_metrics import count_live_plants
from .domain.stage import StageDays
from .domain.tank_pump_disagreement import TankPumpDisagreement
from .domain.unattributed_flow import UnattributedFlow
from .domain.water_aggregation import compute_growspace_water
from .irrigation_program_progression import resolve_program_position
from .models import Plant
from .notifications.timed import normalize_timed_notifications
from .presentation import GrowspaceViewModelBuilder
from .utils import calculate_days_since

if TYPE_CHECKING:
    from .coordinator import GrowspaceCoordinator
    from .models import Growspace
    from .models.irrigation_zone import IrrigationZone

_LOGGER = logging.getLogger(__name__)


class ViewModelBuilder:
    """Builds view models for frontend consumption.

    Handles:
    - Growspace serialization with caching
    - Plant statistics aggregation
    - Data property assembly for frontend

    This class orchestrates coordinator-specific concerns (caching, biological metrics,
    irrigation events) and delegates the actual view model building to presentation layer.
    """

    def __init__(self, coordinator: GrowspaceCoordinator) -> None:
        """Initialize the ViewModelBuilder.

        Args:
            coordinator: The GrowspaceCoordinator instance
        """
        self.coordinator = coordinator
        self._growspace_builder = GrowspaceViewModelBuilder(coordinator.hass)

    @property
    def growspaces(self) -> dict[str, Growspace]:
        """Get growspaces from coordinator."""
        return self.coordinator.growspaces

    @property
    def plants(self) -> dict[str, Plant]:
        """Get plants from coordinator."""
        return self.coordinator.plants

    @property
    def notifications_sent(self) -> dict[str, dict[str, dict[str, bool]]]:
        """Get notifications sent from coordinator."""
        return self.coordinator.notification_state.sent

    @property
    def notifications_enabled(self) -> dict[str, bool]:
        """Get notifications enabled from coordinator."""
        return self.coordinator.notification_state.enabled

    def build_serialized_growspace(
        self, growspace_id: str, preloaded_plants: list[Plant] | None = None
    ) -> dict[str, Any]:
        """Build serialized growspace data with caching.

        Args:
            growspace_id: The ID of the growspace to serialize.
            preloaded_plants: Optional list of plants in this growspace.
                              If provided, avoids a full scan of plants dict.

        Returns:
            Serialized growspace data with timestamp and cached result.
        """
        current_time = dt_util.utcnow().timestamp()

        # Check cache first with a 30-second TTL
        cached_entry = self.coordinator.cache.get(growspace_id)
        if isinstance(cached_entry, tuple) and len(cached_entry) == 2:
            cached_time, cached_data = cached_entry
            if current_time - cached_time < 30.0:  # 30-second TTL
                return cached_data

        growspace = self.growspaces[growspace_id]

        # Optimization: Use preloaded plants if available, else fetch them
        if preloaded_plants is not None:
            plants = preloaded_plants
        else:
            plants = self.coordinator.services.growspaces.get_growspace_plants(
                growspace_id
            )

        # Calculate aggregated stats for the growspace
        stage_attr_map = {
            "seedling_start": "max_seedling_days",
            "clone_start": "max_clone_days",
            "veg_start": "max_veg_days",
            "flower_start": "max_flower_days",
            "dry_start": "max_dry_days",
            "cure_start": "max_cure_days",
            "mother_start": "max_mother_days",
        }

        # Calculate max days for each stage
        max_days = {
            target_var: max(
                (
                    calculate_days_since(getattr(p, attr))
                    for p in plants
                    if getattr(p, attr)
                ),
                default=-1,
            )
            for attr, target_var in stage_attr_map.items()
        }

        max_veg_days = max_days["max_veg_days"]
        max_flower_days = max_days["max_flower_days"]
        max_dry_days = max_days["max_dry_days"]
        max_cure_days = max_days["max_cure_days"]

        stage_days = StageDays(
            veg=max_days["max_veg_days"],
            flower=max_days["max_flower_days"],
            dry=max_days["max_dry_days"],
            cure=max_days["max_cure_days"],
            seedling=max_days["max_seedling_days"],
            clone=max_days["max_clone_days"],
            mother=max_days["max_mother_days"],
        )
        biological_metrics = (
            self.coordinator.services.growspaces.calculate_biological_metrics(
                growspace_id,
                growspace,
                stage_days,
            )
        )

        # Fetch active events and cycle telemetry from irrigation sub-coordinators
        active_events = {}
        last_cycle_timestamp: str | None = None
        next_scheduled_cycle: str | None = None
        projected_shot_window: dict[str, str] | None = None
        cycles_today: int = 0
        volume_dispensed_today: float = 0.0
        irr_coord = self.coordinator.services.growspaces.get_irrigation_coordinator(
            growspace_id
        )
        if irr_coord is not None:
            active_events = irr_coord.active_events
            last_cycle_timestamp = irr_coord.last_cycle_timestamp
            next_scheduled_cycle = irr_coord.next_scheduled_cycle
            projected_shot_window = irr_coord.projected_shot_window
            cycles_today = irr_coord.cycles_today
            volume_dispensed_today = irr_coord.volume_dispensed_today

        # Use the same Aggregate Water Use figure as the sensor (ADR-0017).
        trackers = self.coordinator.services.growspaces.get_all_trackers_for_growspace(
            growspace_id
        )
        liters_today = compute_growspace_water(growspace, trackers.values()).today

        # Use presentation layer to build rich growspace payload
        serialized = self._growspace_builder.build(
            growspace,
            plants,
            biological_metrics,
            max_veg_days=max_veg_days,
            max_flower_days=max_flower_days,
            max_dry_days=max_dry_days,
            max_cure_days=max_cure_days,
            active_events=active_events,
            liters_today=liters_today,
        )

        # Inject irrigation cycle telemetry into the irrigation sub-object
        serialized["irrigation"]["last_cycle_timestamp"] = last_cycle_timestamp
        serialized["irrigation"]["next_scheduled_cycle"] = next_scheduled_cycle
        serialized["irrigation"]["projected_shot_window"] = projected_shot_window
        serialized["irrigation"]["cycles_today"] = cycles_today
        serialized["irrigation"]["volume_dispensed_today"] = volume_dispensed_today

        serialized["irrigation"]["supply"] = (
            irr_coord.supply_payload()
            if irr_coord is not None
            else {"open_zone_id": None, "claims": []}
        )

        # Calibration evidence (ADR-0064 item 13): each zone's Calibration
        # Confidence, the Tank–Pump Disagreement and each meter's Unattributed
        # Flow. A growspace without an irrigation coordinator has no attempts
        # and reads no meter, so every zone is Unverified, there is nothing to
        # compare, and every meter has no day.
        serialized["calibration"] = (
            irr_coord.calibration_payload()
            if irr_coord is not None and hasattr(irr_coord, "calibration_payload")
            else {
                "zones": calibration_zones_view(growspace, ()),
                "tank_pump_disagreement": TankPumpDisagreement().view(
                    dt_util.now().date()
                ),
                "unattributed_flow": UnattributedFlow().view(
                    growspace.environment_config.flow_meters, dt_util.now().date()
                ),
            }
        )

        # Surface the measured steering readout alongside the tracker-derived
        # substrate metrics. The score, its Measured Classification, and the
        # Intent Deviation live on the CropSteeringState (computed with the
        # coordinator's live VWC) — not reachable from the presentation builder,
        # which only has hass — so they are injected here next to the telemetry.
        # None throughout when the strategy is disabled / no reading yet, so the
        # card can lock the score panel rather than show a synthetic value.
        steering_state = get_crop_steering_state(self.coordinator, growspace_id)
        substrate = serialized["irrigation"]["substrate"]
        substrate["score"] = (
            round(steering_state.score, 2) if steering_state is not None else None
        )
        substrate["measured_classification"] = (
            steering_state.measured_classification
            if steering_state is not None
            else None
        )
        substrate["intent_deviation"] = (
            steering_state.intent_deviation if steering_state is not None else None
        )
        substrate["runoff_score"] = (
            steering_state.runoff_score if steering_state is not None else None
        )

        # Shot Size Composition is runtime state on the VWC coordinator (base ×
        # VWC factor × EC modulation), absent on time-based irrigation.
        substrate["shot_composition"] = (
            irr_coord.shot_composition_payload()
            if irr_coord is not None and hasattr(irr_coord, "shot_composition_payload")
            else None
        )

        # EC State: the reconciled feed/pore EC view (ADR-0015), only on the VWC
        # coordinator. None on time-based irrigation so the card can lock the panel.
        serialized["irrigation"]["ec_state"] = (
            irr_coord.ec_state_payload()
            if irr_coord is not None and hasattr(irr_coord, "ec_state_payload")
            else None
        )

        for zone_payload in serialized["irrigation"]["zones"]:
            zone_id = zone_payload["id"]
            runtime = self.coordinator.services.growspaces.get_irrigation_coordinator(
                growspace_id, zone_id
            )
            zone = next(
                zone for zone in growspace.irrigation_zones if zone.id == zone_id
            )
            zone_payload["program"] = self._program_state(growspace, plants, zone)
            applied = zone.strategy.applied_recipe
            current = (
                self.coordinator.services.config.find_irrigation_recipe(applied.id)
                if applied
                else None
            )
            zone_payload["applied_recipe"] = applied.to_dict() if applied else None
            zone_payload["recipe_applied_at"] = zone.strategy.recipe_applied_at
            zone_payload["recipe_updated"] = bool(
                applied and current and current.revision > applied.revision
            )
            zone_payload["applied_recipe_drifted"] = (
                recipe_has_drifted(
                    applied.as_recipe(),
                    strategy=effective_strategy(growspace, zone),
                    config=effective_config(growspace, zone),
                    live_plant_count=count_live_plants(
                        [
                            plant
                            for plant in plants
                            if (plant.row, plant.col) in zone.cells
                        ]
                    ),
                )
                if applied
                else None
            )
            zone_payload["active_steering_phase"] = zone.active_steering_phase
            zone_payload["phase_changed_at"] = zone.phase_changed_at
            measurement = runtime.control_measurement if runtime is not None else None
            zone_payload["vwc"] = measurement.value if measurement else None
            zone_payload["control_measurement"] = (
                measurement.as_dict() if measurement else None
            )
            zone_payload["witness_substitution"] = (
                runtime.witness_substitution if runtime is not None else None
            )
            zone_payload["degraded_control"] = (
                {
                    "cause": measurement.cause.value,
                    "since": measurement.invalid_since.isoformat(),
                }
                if measurement and measurement.cause and measurement.invalid_since
                else None
            )
            snapshot = runtime.zone_snapshot() if runtime is not None else None
            fallback = (
                runtime.fallback_payload()
                if runtime is not None and hasattr(runtime, "fallback_payload")
                else None
            )
            zone_payload["fallback"] = fallback
            reference = (
                runtime.reference_day()
                if runtime is not None and hasattr(runtime, "reference_day")
                else None
            )
            zone_payload["reference_day"] = reference["day"] if reference else None
            zone_payload["replay_shots_left"] = (
                fallback["shots_left"] if fallback else []
            )
            zone_payload["state"] = (
                "fallback"
                if fallback and snapshot and snapshot.state.value == "inhibited"
                else snapshot.state.value
                if snapshot
                else "idle"
            )
            zone_payload["reasons"] = (
                [reason.as_dict() for reason in snapshot.reasons] if snapshot else []
            )
            zone_payload["last_cycle_timestamp"] = (
                runtime.last_cycle_timestamp if runtime is not None else None
            )
            zone_payload["next_scheduled_cycle"] = (
                runtime.next_scheduled_cycle if runtime is not None else None
            )
            zone_payload["projected_shot_window"] = (
                runtime.projected_shot_window if runtime is not None else None
            )
            zone_substrate = self._growspace_builder.build_substrate_metrics(
                growspace, zone_id
            )
            state = get_crop_steering_state(self.coordinator, growspace_id, zone_id)
            zone_substrate.update(
                score=round(state.score, 2) if state else None,
                measured_classification=state.measured_classification
                if state
                else None,
                intent_deviation=state.intent_deviation if state else None,
                runoff_score=state.runoff_score if state else None,
                shot_composition=runtime.shot_composition_payload()
                if runtime is not None and hasattr(runtime, "shot_composition_payload")
                else None,
            )
            zone_payload["substrate"] = zone_substrate
            zone_payload["ec_state"] = (
                runtime.ec_state_payload()
                if runtime is not None and hasattr(runtime, "ec_state_payload")
                else None
            )

        # The global [[Irrigation Recipe]] library rides every growspace payload
        # for the same reason the notification settings below do: the card's
        # irrigation dialog seeds from the device payload, and the recipe picker
        # lives in that dialog. It is global, not per-growspace — the same
        # library appears on every payload — and this is what puts it inside the
        # golden contract fixture, where a dropped field fails CI (ADR-0030).
        serialized["irrigation"]["recipes"] = (
            self.coordinator.services.config.get_irrigation_recipes()
        )

        # Keep the legacy default-zone mirror identical to the zone's facts.
        default_payload = next(
            zone
            for zone in serialized["irrigation"]["zones"]
            if zone["id"] == growspace.default_zone.id
        )
        serialized["irrigation"]["applied_recipe_drifted"] = default_payload[
            "applied_recipe_drifted"
        ]
        serialized["irrigation"]["recipe_updated"] = default_payload["recipe_updated"]

        # The global [[Irrigation Program]] library rides every payload for the
        # same reason the recipe library above does: the card's program editor
        # lives in the dialog that seeds from the device payload.
        serialized["irrigation"]["programs"] = (
            self.coordinator.services.config.get_irrigation_programs()
        )

        # Where this growspace currently sits in the program it is bound to —
        # the slot and that slot's recipe, resolved on read. None whenever the
        # question does not apply: nothing bound, or a binding naming a program
        # the library no longer holds.
        serialized["irrigation"]["program"] = self._program_state(growspace, plants)

        # Global notification settings ride every growspace payload so the card's
        # Config Dialog (which seeds from the device payload) can round-trip saved
        # values. They are global, not per-growspace, but mirror notifications_enabled
        # in being duplicated across payloads.
        options = self.coordinator.config_entry.options
        serialized["notification_settings"] = options.get("notification_settings", {})
        serialized["ai_auto_alerts"] = options.get("ai_settings", {}).get(
            "ai_auto_alerts", True
        )
        serialized["timed_notifications"] = normalize_timed_notifications(
            options.get("timed_notifications", [])
        )

        # Top-level timestamp for efficient frontend equality checks (change detection)
        serialized["_ts"] = int(current_time * 1000)

        # Cache the serialized data as a tuple: (timestamp, data)
        self.coordinator.cache.set(growspace_id, (current_time, serialized))
        return serialized

    def _program_state(
        self,
        growspace: Growspace,
        plants: list[Plant],
        zone: IrrigationZone | None = None,
    ) -> dict[str, Any] | None:
        """Return the bound [[Irrigation Program]]'s current slot and recipe.

        The position comes from ``resolve_feed_stage_week`` — the same seam the
        [[Active Feed EC Target]] uses, reused unchanged so one card never
        shows two different weeks for one tent ([[Recipe Week Resolution]]).
        No second week calculator exists.

        ``slot`` and ``recipe`` are ``None`` independently of one another and
        of each other's causes: a growspace with no live plants has no
        position to match, a defined position may simply have no slot
        ([[Program Hold]]), and a slot may name a recipe the library no longer
        holds — all three report cleanly rather than raising, because holding
        is the safe answer and an error here would blank a whole payload.

        ``stage``/``week`` are reported even when nothing matched, so the card
        can say *which* week found no slot rather than only that none was
        found.

        ``progression`` is what the layer will *do* about that position, and it
        is the same decision the coordinator's tick acts on — one resolution,
        two readers, so the card can never say a week is held while the tick
        stamps it. A hold names its cause, which is what separates "the plan
        skips this week", "the run is finished" and "the recipe was deleted"
        from each other and from nothing having happened at all. ``due`` is
        transient by nature: it means auto-advance owes a stamp that the next
        evaluation will write.
        """
        position = resolve_program_position(self.coordinator, growspace, plants, zone)
        if position is None:
            return None

        progression = position.progression
        return {
            "program_id": position.program.id,
            "name": position.program.name,
            "stage": position.stage,
            "week": position.week,
            "slot": position.slot.to_dict() if position.slot is not None else None,
            "recipe": (
                position.recipe.to_dict() if position.recipe is not None else None
            ),
            "auto_advance": position.auto_advance,
            "progression": {
                "state": progression.state.value,
                "hold": progression.hold.value if progression.hold else None,
                "detail": progression.detail,
            },
        }

    def build_data_property(
        self, preserve_air_exchange_recs: bool = True
    ) -> dict[str, Any]:
        """Build the coordinator data property for frontend consumption.

        Args:
            preserve_air_exchange_recs: Whether to preserve existing air exchange
                                        recommendations from current data.

        Returns:
            Dictionary containing all coordinator state for frontend.
        """
        # Preserve existing recommendations if valid
        recs = {}
        if (
            preserve_air_exchange_recs
            and self.coordinator.data
            and isinstance(self.coordinator.data, dict)
        ):
            recs = self.coordinator.data.get("air_exchange_recommendations", {})

        # Optimized: Serialize growspaces using cache
        serialized_growspaces = {}

        # Pre-calculate plant distribution to avoid O(N*M) lookups
        # Build plants_by_growspace index - O(N) where N = number of plants
        plants_by_growspace: dict[str, list[Plant]] = defaultdict(list)
        for plant_id, plant in self.plants.items():
            if plant.growspace_id not in self.growspaces:
                _LOGGER.warning(
                    "Orphaned plant detected: Plant '%s' refers to non-existent growspace '%s'. It will be excluded from the view",
                    plant_id,
                    plant.growspace_id,
                )
            plants_by_growspace[plant.growspace_id].append(plant)

        for growspace_id in self.growspaces:
            # Pass the pre-filtered list to the builder
            # Use empty list if no plants found for this growspace
            plants = plants_by_growspace.get(growspace_id, [])
            serialized_growspaces[growspace_id] = self.build_serialized_growspace(
                growspace_id, preloaded_plants=plants
            )

        options = self.coordinator.config_entry.options
        return {
            "growspaces": self.growspaces,
            "plants": self.plants,
            "notifications_sent": self.notifications_sent,
            "notifications_enabled": self.notifications_enabled,
            "notification_settings": options.get("notification_settings", {}),
            "timed_notifications": normalize_timed_notifications(
                options.get("timed_notifications", [])
            ),
            "_version": dt_util.now().isoformat(),
            "serialized_growspaces": serialized_growspaces,
            "air_exchange_recommendations": recs,
        }
