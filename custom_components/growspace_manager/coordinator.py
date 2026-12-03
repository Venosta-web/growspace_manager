"""Data update coordinator for the Growspace Manager integration."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
import homeassistant.util.dt as dt_util

from .alert_monitor import AlertMonitor
from .briefing_scheduler import BriefingScheduler
from .cache import CacheManager
from .capture_continuity_monitor import CaptureContinuityMonitor
from .const import (
    CONF_UNATTRIBUTED_RETENTION_DAYS,
    COORDINATOR_UPDATE_INTERVAL_MINUTES,
    DOMAIN,
    VERSION,
)
from .continuity_notifier import ContinuityNotifier
from .conversation_store import ConversationStore
from .data_access.growspace_repository import GrowspaceRepository
from .data_access.notification_state import NotificationState
from .date_time_helper import DateTimeHelper
from .delivery_attempt_store import DeliveryAttemptStore
from .domain.grow_run import (
    ParticipantIdentity,
    RunStatus,
    RunStoreUnreadable,
    SafetyFact,
    WaterApplication,
)
from .domain.irrigation_zone import migrate_growspace_document
from .domain.unattributed_activity import (
    DEFAULT_RETENTION_DAYS as DEFAULT_UNATTRIBUTED_RETENTION_DAYS,
)
from .domain.water_aggregation import pending_water_attempt_ids, settle_attempt_water
from .environment_analyzer import EnvironmentAnalyzer
from .event_bus_pkg import GrowspaceEventBus
from .grow_run_store import GrowRunStore
from .growspace_validator import GrowspaceValidator
from .import_export_manager import ImportExportManager
from .integration_types import DateInput
from .irrigation_program_progression import IrrigationProgramProgression
from .irrigation_safety_store import IrrigationSafetyStore
from .managers.genetics import GeneticsManager
from .managers.growspace import GrowspaceManager
from .managers.irrigation_program import IrrigationProgramLibrary
from .managers.irrigation_recipe import IrrigationRecipeLibrary
from .managers.nutrient import NutrientManager
from .managers.plant import PlantManager
from .managers.subsystem import SubsystemManager
from .models import Growspace, GrowspaceEvent, NutrientInventory, Plant
from .notification_manager import NotificationManager
from .notifications import NotificationSettingsManager
from .photoperiod_flip_checker import PhotoperiodFlipChecker
from .plant_record_loader import load_plant_records
from .presentation import PlantViewModelBuilder
from .reliability_store import ReliabilityStore
from .service_coordinator_locator import ServiceCoordinatorLocator
from .services.environment_reporter import EnvironmentReporter
from .services.facade import ServiceFacade
from .services.ipm_service import IPMService
from .services.seedfinder_scraper import SeedfinderScraper
from .services.training_service import TrainingService
from .services.watering_service import WateringService
from .storage_manager import StorageManager
from .strain_library import StrainLibrary
from .tank_monitor import TankLevelMonitor
from .view_model_builder import ViewModelBuilder
from .vision_checkup_scheduler import VisionCheckupScheduler
from .vision_connection import VisionConnection

_LOGGER = logging.getLogger(__name__)


def _safety_timestamp(value: str) -> datetime:
    """Read an identified ledger row's timestamp before projecting it."""
    moment = dt_util.parse_datetime(value)
    if moment is None:
        raise ValueError("Safety fact has no valid time")
    return moment


class GrowspaceCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Manages Growspace, Plant, and Strain data for the Growspace Manager integration.

    This class handles loading, saving, and updating all the core data entities,
    as well as providing methods for interacting with them. It uses a Home
    Assistant Store to persist data and coordinates updates to all registered
    entities.
    """

    config_entry: ConfigEntry[GrowspaceCoordinator]
    strain_library: StrainLibrary | None = None
    seedfinder_scraper: SeedfinderScraper | None = None

    @property
    def growspaces(self) -> dict[str, Growspace]:
        """Return a snapshot dict of all growspaces keyed by ID."""
        return {gs.id: gs for gs in self._data_repository.get_all_growspaces()}

    @property
    def plants(self) -> dict[str, Plant]:
        """Return a snapshot dict of all plants keyed by plant_id."""
        return {p.plant_id: p for p in self._data_repository.get_all_plants()}

    @classmethod
    def build(
        cls,
        hass: HomeAssistant,
        entry: Any,
        data: dict[str, Any] | None = None,
        options: dict[str, Any] | None = None,
        strain_library: Any | None = None,
        seedfinder_scraper: Any | None = None,
    ) -> GrowspaceCoordinator:
        """Build a fully wired coordinator via CoordinatorBuilder.

        Preferred over direct instantiation in tests and production code.
        """
        from .coordinator_builder import CoordinatorBuilder  # noqa: PLC0415

        return CoordinatorBuilder(hass, entry).build(
            data=data,
            options=options,
            strain_library=strain_library,
            seedfinder_scraper=seedfinder_scraper,
        )

    @staticmethod
    def get_for_service_call(
        hass: HomeAssistant, call: ServiceCall | dict[str, Any]
    ) -> GrowspaceCoordinator:
        """Retrieve the correct coordinator based on service call data.

        Delegates to ServiceCoordinatorLocator for implementation.

        Args:
            hass: The Home Assistant instance.
            call: A ServiceCall or dict containing the service call data.

        Returns:
            The appropriate GrowspaceCoordinator for the request.

        Raises:
            ServiceValidationError: If no matching coordinator can be found.
        """
        return ServiceCoordinatorLocator.get_for_service_call(hass, call)

    @staticmethod
    def get_any(hass: HomeAssistant) -> GrowspaceCoordinator:
        """Get any loaded coordinator, for commands that don't target a specific entity.

        Args:
            hass: The Home Assistant instance.

        Returns:
            Any loaded GrowspaceCoordinator instance.

        Raises:
            ServiceValidationError: If no coordinator is loaded.
        """
        return ServiceCoordinatorLocator.get_any(hass)

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry[GrowspaceCoordinator],
        *,
        data_repository: GrowspaceRepository,
        notification_state: NotificationState,
        lock: asyncio.Lock,
        cache: CacheManager,
        date_time_helper: DateTimeHelper,
        event_bus: GrowspaceEventBus,
        strain_library: StrainLibrary,
        seedfinder_scraper: SeedfinderScraper,
        plant_view_builder: PlantViewModelBuilder,
        import_export_manager: ImportExportManager,
        validator: GrowspaceValidator,
        options: dict[str, Any] | None = None,
    ) -> None:
        """Store pre-built collaborators and perform HA-level setup.

        All construction lives in CoordinatorBuilder. Call _attach_services()
        after construction to wire in the coordinator-self-dependent services.
        """
        super().__init__(
            hass,
            _LOGGER,
            name="Growspace Manager Coordinator",
            update_interval=timedelta(minutes=COORDINATOR_UPDATE_INTERVAL_MINUTES),
            config_entry=entry,
        )

        self.config_entry = entry
        self.lock = lock
        self._data_repository = data_repository
        self.notification_state = notification_state
        self.cache = cache
        self._date_time_helper = date_time_helper
        self._event_bus = event_bus
        self._strain_library = strain_library
        self.seedfinder_scraper = seedfinder_scraper
        self._plant_view_builder = plant_view_builder
        self.import_export_manager = import_export_manager
        self.validator = validator
        self.options = options or {}
        self._quarantined_plants: dict[str, Any] = {}
        self.irrigation_safety = IrrigationSafetyStore(hass, entry.entry_id)
        self.reliability = ReliabilityStore(hass, entry.entry_id)
        self.deliveries = DeliveryAttemptStore(hass, entry.entry_id)
        self.grow_runs = GrowRunStore(
            hass,
            entry.entry_id,
            retention_days=int(
                entry.options.get(
                    CONF_UNATTRIBUTED_RETENTION_DAYS,
                    DEFAULT_UNATTRIBUTED_RETENTION_DAYS,
                )
            ),
        )
        self.created_entity_ids: list[tuple[str, str, str]] = []

    def _attach_services(
        self,
        *,
        view_model_builder: ViewModelBuilder,
        nutrient_manager: NutrientManager,
        recipe_library: IrrigationRecipeLibrary,
        program_library: IrrigationProgramLibrary,
        genetics_manager: GeneticsManager,
        storage_manager: StorageManager,
        growspace_manager: GrowspaceManager,
        plant_manager: PlantManager,
        watering_service: WateringService,
        training_service: TrainingService,
        ipm_service: IPMService,
        environment_analyzer: EnvironmentAnalyzer,
        environment_reporter: EnvironmentReporter,
        notification_manager: NotificationManager,
        notification_settings: NotificationSettingsManager,
        program_progression: IrrigationProgramProgression,
        subsystem_manager: SubsystemManager,
        services: ServiceFacade,
        vision_connection: VisionConnection,
        vision_scheduler: VisionCheckupScheduler,
        briefing_scheduler: BriefingScheduler,
        photoperiod_checker: PhotoperiodFlipChecker,
        alert_monitor: AlertMonitor,
        capture_continuity: CaptureContinuityMonitor,
        continuity_notifier: ContinuityNotifier,
        conversation_store: ConversationStore,
        tank_monitor: TankLevelMonitor,
    ) -> None:
        """Wire coordinator-self-dependent services. Called by CoordinatorBuilder after __init__."""
        self.view_model_builder = view_model_builder
        self._nutrient_manager = nutrient_manager
        self._recipe_library = recipe_library
        self._program_library = program_library
        self._genetics_manager = genetics_manager
        self.storage_manager = storage_manager
        self._growspace_manager = growspace_manager
        self._plant_manager = plant_manager
        self.watering_service = watering_service
        self.training_service = training_service
        self.ipm_service = ipm_service
        self.environment_analyzer = environment_analyzer
        self.environment_reporter = environment_reporter
        self._notification_manager = notification_manager
        self.notification_settings = notification_settings
        self.program_progression = program_progression
        self._subsystem_manager = subsystem_manager
        self.services = services
        self.vision_connection = vision_connection
        self.vision_scheduler = vision_scheduler
        self.briefing_scheduler = briefing_scheduler
        self.photoperiod_checker = photoperiod_checker
        self.alert_monitor = alert_monitor
        self.capture_continuity = capture_continuity
        self.continuity_notifier = continuity_notifier
        self.conversation_store = conversation_store
        self.tank_monitor = tank_monitor
        _LOGGER.info("--- COORDINATOR INITIALIZED WITH OPTIONS: %s ---", self.options)

    def on_nutrient_inventory_loaded(self, inventory: NutrientInventory) -> None:
        """Update inventory and synchronize services after loading from storage.

        This method is called after the nutrient inventory is loaded from storage
        to ensure all services have the correct data and are synchronized.

        Args:
            inventory: The loaded nutrient inventory.
        """
        self._nutrient_manager.load_data(
            self._nutrient_manager.nutrient_presets,
            self._nutrient_manager.ipm_presets,
            inventory,
        )
        # Sync IPM presets with IPM service
        self.ipm_service.ipm_presets = self._nutrient_manager.ipm_presets

    # =============================================================================
    # CACHING AND OPTIMIZATION HELPER
    # =============================================================================

    async def async_refresh_growspace_data(self, growspace_id: str) -> None:
        """Thread-safe method to refresh data for a specific growspace.

        This method acquires the coordinator lock, invalidates the cache for the
        specified growspace, and updates the data property. External classes should
        use this method instead of directly accessing _lock and _invalidate_cache.

        Args:
            growspace_id: The ID of the growspace to refresh.
        """
        async with self.lock:
            self.cache.invalidate(growspace_id)
            self.data = self.view_model_builder.build_data_property()

    async def async_initialize_sub_coordinators(
        self, entry: ConfigEntry[GrowspaceCoordinator]
    ) -> None:
        """Initialize sub-coordinators for irrigation and dehumidifier."""
        await self.async_register_devices()  # Register devices first
        await self._subsystem_manager.async_initialize_sub_coordinators(self.growspaces)

    async def async_register_devices(self) -> None:
        """Register growspaces as devices."""
        device_registry = dr.async_get(self.hass)
        for gs_id, growspace in self.growspaces.items():
            device_registry.async_get_or_create(
                config_entry_id=self.config_entry.entry_id,
                identifiers={(DOMAIN, gs_id)},
                name=growspace.name,
                model=growspace.growspace_type.value
                if growspace.growspace_type
                else "Growspace",
                manufacturer="Growspace Manager",
                sw_version=VERSION,
            )

    # =============================================================================
    # EVENT LOGBOOK MANAGEMENT
    # =============================================================================

    def add_event(self, growspace_id: str, event: GrowspaceEvent) -> None:
        """Fire a Growspace event to the HA Event Bus (delegates to EventBus)."""
        self._event_bus.fire_log_entry(event)

    # =============================================================================
    # UTILITY AND HELPER METHODS
    # =============================================================================

    def _to_date(self, date_value: DateInput) -> date | None:
        """Convert a date input to a date object (delegates to DateTimeHelper)."""
        return DateTimeHelper.to_date(date_value)

    def calculate_days(self, start_date: DateInput, end_date: DateInput = None) -> int:
        """Calculate the number of days that have passed since a given date (delegates to DateTimeHelper)."""
        return DateTimeHelper.calculate_days(start_date, end_date)

    # =============================================================================
    # DATA UPDATE COORDINATOR OVERRIDE
    # =============================================================================
    async def _async_update_data(self) -> dict[str, Any]:
        """Refresh data periodically, called by DataUpdateCoordinator.

        This method is called automatically based on the update_interval (15 minutes).
        It performs the following operations:
        1. Invalidates all caches to ensure fresh calculations
        2. Carries bound Irrigation Programs into the week they have reached
        3. Rebuilds the data property for all entities
        4. Checks for timed notifications that need to be sent
        5. Updates air exchange recommendations based on current conditions

        Returns:
            The updated data dictionary containing all growspace and plant data.
        """
        # Periodic refresh implies environment data might have changed (VPD, etc).
        # We must invalidate ALL caches to ensure calculations are fresh.
        self.cache.invalidate(None)

        # Before the payload is built, not after: a growspace that has crossed
        # into a new week of its [[Irrigation Program]] should be reported as
        # already carrying that week's recipe, not as owing a stamp the tick
        # has in fact just written. With auto-advance off this writes nothing
        # and only decides what the payload will say ([[Program Hold]]).
        await self.program_progression.async_evaluate_all()
        self._refresh_envelope_issues()

        self.data = self.view_model_builder.build_data_property()
        await self._notification_manager.async_check_timed_notifications()
        await self._notification_manager.async_check_pending_alerts()
        await self.environment_analyzer.async_update_air_exchange_recommendations()
        # Keeps the Vision status cache warm so `get_vision_status` never has to
        # probe. It is a no-op while the cache is fresh (ADR 0043).
        await self.vision_connection.async_refresh_if_stale()
        # A day passes without anything moving; this is what notices it.
        await self._async_observe_unattributed_activity()
        await self.async_project_safety()

        return self.data

    async def _save_callback(self) -> None:
        """Persist current state and notify listeners."""
        await self.async_commit()

    async def async_save_plant_layout_snapshot(
        self,
        growspace_id: str,
        layout_revision: int,
        placements: list[dict[str, Any]],
        updated_at: str,
        rows: int,
        plants_per_row: int,
    ) -> None:
        """Persist a staged layout while the live repository remains unchanged."""
        await self.storage_manager.async_save_plant_layout_snapshot(
            growspace_id,
            layout_revision,
            placements,
            updated_at,
            rows,
            plants_per_row,
        )

    def _load_initial_data(self, data: dict[str, Any]) -> None:
        """Load and validate initial data from a dictionary.

        Uses mashumaro for deserialization. Model __pre_deserialize__ hooks
        handle all migrations automatically.
        """
        # Deserialize growspaces using mashumaro
        raw_growspaces = data.get("growspaces", {})
        growspaces = {}
        for gid, gdata in raw_growspaces.items():
            if isinstance(gdata, Growspace):
                growspaces[gid] = gdata
            elif isinstance(gdata, dict):
                try:
                    growspaces[gid] = Growspace.from_dict(
                        migrate_growspace_document(gdata)
                    )
                except ValueError, KeyError, TypeError, Exception:
                    # Catch mashumaro or other deserialization errors as "structure mismatch"
                    # We use Exception here to be safe but log specifically
                    _LOGGER.exception(
                        "Failed to load growspace %s due to data structure mismatch",
                        gid,
                    )
            else:
                _LOGGER.error(
                    "Failed to load growspace %s (invalid type: %s)", gid, type(gdata)
                )

        # Deserialize plants using mashumaro
        plants = load_plant_records(self.hass, data, self._quarantined_plants)

        # Update the repository with deserialized objects
        self._data_repository.load_growspaces(growspaces)
        self._data_repository.load_plants(plants)
        if notifications_sent := data.get("notifications_sent"):
            self.notification_state.sent = notifications_sent
        if notifications_enabled := data.get("notifications_enabled"):
            self.notification_state.enabled = notifications_enabled

    async def async_commit(self) -> None:
        """Commit all changes to storage and notify listeners.

        This method performs the following operations:
        1. Invalidates all caches to ensure fresh data
        2. Rebuilds the data property for entities
        3. Persists changes to storage
        4. Notifies all listeners of the update
        5. Triggers irrigation coordinator refreshes

        This is the primary method for persisting state changes.
        """
        # Build the candidate projection before persistence, but do not publish it
        # until every store has accepted the corresponding domain state.
        self.cache.invalidate()
        candidate_data = self.view_model_builder.build_data_property()
        await self.storage_manager.async_force_save()
        await self.async_project_activity()
        await self.async_project_harvest_outcomes()
        await self.async_project_water()
        await self.async_project_safety()
        self.data = candidate_data
        await self._publish_current_data()

    async def async_project_activity(self) -> None:
        """Drain durable Plant facts after commit and at restart.

        Then let each Run-free Growspace's Unattributed Activity Ledger note
        who stands in it today. That is evidence, never a reason to fail the
        cultivation change that got us here.
        """
        for fact in tuple(self.storage_manager.activity_facts):
            if fact.projected:
                continue
            try:
                await self.grow_runs.async_project_movement(fact)
                await self.storage_manager.async_mark_fact_projected(fact.fact_id)
            except Exception:
                _LOGGER.exception(
                    "Plant activity fact %s remains pending for projection",
                    fact.fact_id,
                )
                break
        await self._async_observe_unattributed_activity()

    async def async_project_safety(
        self, *, strict: bool = False, growspace_id: str | None = None
    ) -> None:
        """Drain the Safety Ledger outbox into Run or Unattributed Activity."""
        for row in tuple(self.irrigation_safety.pending_facts):
            try:
                at = _safety_timestamp(row["at"])
                kind = row["action"]
                if kind == "transition":
                    kind = (
                        "inhibit"
                        if row.get("state") == "inhibited"
                        else "controller_transition"
                    )
                fact = SafetyFact(
                    row["fact_id"],
                    row["growspace_id"],
                    at,
                    kind,
                    row.get("fault_id"),
                    row.get("reason_code") or (row.get("reason") or {}).get("code"),
                    {
                        key: value
                        for key, value in row.items()
                        if key not in {"fact_id", "growspace_id", "at", "action"}
                    },
                )
                await self.grow_runs.async_project_safety(fact)
                await self.irrigation_safety.async_mark_fact_projected(fact.fact_id)
            except Exception:
                _LOGGER.exception(
                    "Safety fact %s remains pending for Run projection",
                    row.get("fact_id"),
                )
                break
        if strict and (
            self.irrigation_safety.unreadable
            or any(
                growspace_id is None or row.get("growspace_id") == growspace_id
                for row in self.irrigation_safety.pending_facts
            )
        ):
            raise RunStoreUnreadable(
                "Safety activity is pending projection; retry once its store is readable",
                current_revision=None,
            )

    async def async_project_water(self) -> None:
        """Retry durable hand reports and delivery attempts into Run history."""
        if self.grow_runs.unreadable:
            return
        for growspace_id, growspace in self.growspaces.items():
            mutable_runs = [
                run
                for run in self.grow_runs.ledger(growspace_id).runs
                if run.status in (RunStatus.ACTIVE, RunStatus.COMPLETED)
            ]
            if not mutable_runs:
                continue
            projected_ids = {
                application.application_id
                for run in mutable_runs
                for application in run.water_applications
            }
            for reading in growspace.water_usage.daily_readings:
                if reading.get("source") != "manual" or not reading.get("watering_id"):
                    continue
                if reading["watering_id"] in projected_ids:
                    continue
                try:
                    at = dt_util.parse_datetime(reading["watered_at"])
                    if at is None:
                        _LOGGER.warning("Hand watering has no valid timestamp")
                        continue
                    await self.grow_runs.async_project_water(
                        growspace_id,
                        WaterApplication(
                            reading["watering_id"],
                            at,
                            "manual",
                            float(reading["liters"]),
                        ),
                    )
                    projected_ids.add(reading["watering_id"])
                except Exception:
                    _LOGGER.exception(
                        "Hand watering remains pending for Run projection"
                    )
            try:
                deliveries = await self.deliveries.async_load(growspace_id)
                if deliveries.unreadable:
                    await self.grow_runs.async_mark_water_incomplete(growspace_id)
                    continue
                for attempt in deliveries.attempts:
                    if not attempt.charges or attempt.outcome is None:
                        continue
                    if attempt.attempt_id in projected_ids:
                        continue
                    at = attempt.on_confirmed_at or attempt.on_commanded_at
                    if at is None:
                        continue
                    measured = (
                        attempt.on_confirmed_at is not None
                        and attempt.off_confirmed_at is not None
                        and attempt.flow_rate_ml_per_sec > 0
                        and attempt.estimated_l is not None
                    )
                    await self.grow_runs.async_project_water(
                        growspace_id,
                        WaterApplication(
                            attempt.attempt_id,
                            at,
                            "pump_estimate" if measured else "unknown",
                            attempt.estimated_l if measured else None,
                        ),
                    )
                    projected_ids.add(attempt.attempt_id)
            except Exception:
                _LOGGER.exception("Delivery attempts remain pending for Run projection")

    async def _async_observe_unattributed_activity(self) -> None:
        """Extend each Growspace's Unattributed Activity coverage to now."""
        occupancy: dict[str, list[str]] = {gid: [] for gid in self.growspaces}
        for plant in self.plants.values():
            if plant.growspace_id in occupancy:
                occupancy[plant.growspace_id].append(plant.plant_id)
        try:
            await self.grow_runs.async_observe(dt_util.utcnow(), occupancy)
        except Exception:
            _LOGGER.exception("Unattributed Activity coverage was not recorded")

    async def async_project_harvest_outcomes(self) -> None:
        """Retry source snapshots from the committed Plant image.

        The same image names each Run Participant, so the identity a Run is
        finalized with is the last one its Plant had.
        """
        try:
            await self.grow_runs.async_project_harvest_outcomes(
                list(self.plants.values())
            )
        except Exception:
            _LOGGER.exception("Harvest outcomes remain pending for Run projection")
        try:
            await self.grow_runs.async_project_identities(self.participant_identities())
        except Exception:
            _LOGGER.exception("Run Participant identities were not refreshed")

    def participant_identities(self) -> dict[str, ParticipantIdentity]:
        """Each live Plant's identity, named as its Home Assistant entity is."""
        registry = er.async_get(self.hass)
        identities: dict[str, ParticipantIdentity] = {}
        for plant in self.plants.values():
            entity_id = registry.async_get_entity_id(
                Platform.SENSOR, DOMAIN, f"{DOMAIN}_{plant.plant_id}"
            )
            entry = registry.async_get(entity_id) if entity_id else None
            name = (entry.name or entry.original_name) if entry else None
            genetics = plant.genetics
            identities[plant.plant_id] = ParticipantIdentity(
                plant_id=plant.plant_id,
                plant_name=name or f"{plant.strain} ({plant.row},{plant.col})",
                strain_id=genetics.strain_id,
                strain_name=genetics.strain_name,
                phenotype_id=genetics.phenotype_id,
                phenotype_name=genetics.phenotype_name,
            )
        return identities

    async def async_publish_committed_state(self) -> None:
        """Publish domain state that was persisted through a staged transaction."""
        await self.async_project_activity()
        self.cache.invalidate()
        self.data = self.view_model_builder.build_data_property()
        await self._publish_current_data()

    def irrigation_delivering_outputs(self, growspace_id: str) -> tuple[str, ...]:
        """The outputs a growspace's irrigation holds ON now; none without one."""
        irrigation = self._subsystem_manager.irrigation_coordinators.get(growspace_id)
        return irrigation.delivering_outputs() if irrigation is not None else ()

    def abandon_pending_irrigation_observation(self, growspace_id: str) -> None:
        """Discard feedback when hand watering changes a growspace's VWC."""
        irrigation = self._subsystem_manager.irrigation_coordinators.get(growspace_id)
        if irrigation is not None:
            irrigation.abandon_pending_observation()
            for zone in self.growspaces[growspace_id].irrigation_zones:
                runtime = irrigation.zone_runtime(zone.id)
                if runtime is not None and runtime is not irrigation:
                    runtime.abandon_pending_observation()

    @callback
    def _refresh_envelope_issues(self) -> None:
        """Count irrigation across entries, including this committed projection."""
        from .envelope import async_refresh_envelope_issues  # noqa: PLC0415

        coordinators = [self]
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            other = getattr(entry, "runtime_data", None)
            if isinstance(other, GrowspaceCoordinator) and other is not self:
                coordinators.append(other)
        async_refresh_envelope_issues(
            self.hass,
            (
                gs
                for coordinator in coordinators
                for gs in coordinator.growspaces.values()
            ),
            (
                plant
                for coordinator in coordinators
                for plant in coordinator.plants.values()
            ),
        )

    async def _publish_current_data(self) -> None:
        """Notify projections and dependent coordinators of committed data."""
        self._refresh_envelope_issues()
        self.async_set_updated_data(self.data)
        self._event_bus.fire_growspace_updated()

        for gs_id in self.growspaces:
            if gs_id in self._subsystem_manager.irrigation_coordinators:
                self.config_entry.async_create_background_task(
                    self.hass,
                    self._subsystem_manager.irrigation_coordinators[
                        gs_id
                    ].async_request_refresh(),
                    f"irrigation_refresh_{gs_id}",
                )

    @callback
    def async_schedule_save(self) -> None:
        """Schedule a debounced write of runtime state, with no publish.

        For runtime state that must survive a restart whether or not anything
        commits after it — the steering facts a sub-coordinator restores at
        setup (#786). ``async_commit`` would rebuild and republish every
        projection on each pump confirmation just to get the write.
        """
        self.storage_manager.async_schedule_save()

    @callback
    def async_water_usage_updated(self, growspace_id: str) -> None:
        """Save settled water usage and publish its projection."""
        self.async_schedule_save()
        self.cache.invalidate(growspace_id)
        self.async_set_updated_data(self.view_model_builder.build_data_property())
        self._event_bus.fire_growspace_updated()

    async def async_save(self) -> None:
        """Save current data to storage.

        This is an alias for async_commit() for backward compatibility.
        Prefer using async_commit() directly in new code.
        """
        await self.async_commit()

    @callback
    def async_cancel_subsystems(self) -> None:
        """Cancel all sub-coordinator listeners.

        Teardown helper so external unload code never reaches the private
        subsystem manager directly. See CONTEXT.md "Seam Enforcement".
        """
        self._subsystem_manager.async_cancel_all()

    async def async_shutdown(self) -> None:
        """Perform graceful shutdown and ensure all data is persisted.

        This method should be called during integration unload to:
        1. Unload the environment reporter
        2. Force save all data to storage to prevent data loss

        This ensures clean shutdown and data persistence.
        """
        # Cancel all sub-coordinator listeners
        self.async_cancel_subsystems()
        self.irrigation_safety.async_stop_overrides()

        # Unsubscribe all tank water trackers
        await self.services.growspaces.async_unsubscribe_all_trackers()

        if hasattr(self, "environment_reporter"):
            self.environment_reporter.unload()
        self._notification_manager.shutdown()
        self.continuity_notifier.async_stop()
        self.tank_monitor.async_stop()
        self.vision_scheduler.async_stop()
        await self.vision_connection.async_shutdown()
        self.briefing_scheduler.async_stop()
        self.photoperiod_checker.async_stop()
        await self.storage_manager.async_force_save()

    async def _async_restore_attempt_water(self) -> None:
        """Settle saved estimates whose Metering Windows cannot resume."""
        for growspace in self.growspaces.values():
            pending_ids = pending_water_attempt_ids(growspace)
            if not pending_ids:
                continue
            deliveries = await self.deliveries.async_load(growspace.id)
            metered = {
                attempt.attempt_id: attempt.metered_l for attempt in deliveries.attempts
            }
            for attempt_id in pending_ids:
                settle_attempt_water(growspace, attempt_id, metered.get(attempt_id))

    async def async_load(self) -> None:
        """Load data from persistent storage and initialize the integration.

        This method performs the following initialization steps:
        1. Loads all data from persistent storage
        2. Configures calculated sensors
        3. Ensures default special growspaces exist (clone, veg, flower, etc.)
        4. Saves any initialization changes
        5. Initializes the environment reporter

        This should be called once during integration setup.
        """
        await self.storage_manager.async_load(self.options)
        await self._async_restore_attempt_water()
        await self.irrigation_safety.async_load()
        await self.reliability.async_load()
        await self.grow_runs.async_load()
        await self.grow_runs.async_begin_safety_coverage(dt_util.utcnow())
        self.irrigation_safety.project_pending = self.async_project_safety
        await self.async_project_safety()
        await self.async_project_activity()
        await self.async_project_harvest_outcomes()
        await self.async_project_water()
        # storage_manager.load_data() replaces nutrient_manager.ipm_presets with a new
        # dict loaded from storage. Sync ipm_service to point at that same dict so saves
        # go to the right place and the WebSocket handler returns up-to-date presets.
        self.ipm_service.ipm_presets = self._nutrient_manager.ipm_presets

        # Ensure calculated sensors are configured
        self._growspace_manager.ensure_calculated_sensors()

        # Ensure default special growspaces exist
        await self._growspace_manager.ensure_default_growspaces()
        await self.async_commit()
        self.reliability.record_start(self.growspaces)
        # A config-entry reload is not a Home Assistant restart. Record each
        # Growspace once per HA process, after its persisted Runs are loaded.
        started = self.hass.data.setdefault(DOMAIN, {}).setdefault(
            "_run_start_recorded", set()
        )
        for growspace_id in self.growspaces:
            if growspace_id not in started:
                await self.irrigation_safety.async_record_event(
                    growspace_id, "ha_restart"
                )
                started.add(growspace_id)

        # Continuity streaks are recovered from durable evidence before any
        # checkup can run, so a scheduled capture never lands on a streak that
        # has not been rebuilt yet and which activations are historical is
        # settled before anything could announce one.
        await self.alert_monitor.async_start()
        await self.capture_continuity.async_start(
            {
                growspace_id: growspace.environment_config.camera_entities
                for growspace_id, growspace in self.growspaces.items()
            }
        )

        # Probe Growspace Vision once at setup so the status the card reads is
        # populated before the first coordinator tick.
        await self.vision_connection.async_refresh()
        await self.vision_scheduler.async_load_latest_checkups(list(self.growspaces))

        # Schedule vision checkups for all loaded growspaces
        self.vision_scheduler.schedule_all_growspaces()
        self.briefing_scheduler.start()
        self.photoperiod_checker.schedule_all_growspaces()
        await self.tank_monitor.async_start()
        await self.conversation_store.async_load()

        # Initialize environment reporter after data load
        if hasattr(self, "environment_reporter"):
            await self.environment_reporter.async_initialize()

    def _handle_position_update(
        self,
        plant_id: str,
        plant: Plant,
        force_position: bool,
        kwargs: dict[str, Any],
    ) -> None:
        """Validate and handle updates to a plant's position.

        Args:
            plant_id: The ID of the plant being moved.
            plant: The Plant object.
            force_position: If True, skips the occupation check.
            kwargs: A dictionary of updates which may contain 'row' and 'col'.
        """
        new_row = int(kwargs.get("row", plant.row))
        new_col = int(kwargs.get("col", plant.col))

        growspace_id = kwargs.get("growspace_id", plant.growspace_id)

        # Validate bounds
        self.validator.validate_position_bounds(growspace_id, new_row, new_col)

        # Check for conflicts unless force_position is True
        if not force_position and (new_row != plant.row or new_col != plant.col):
            self.validator.validate_position_not_occupied(
                growspace_id, new_row, new_col, plant_id
            )
