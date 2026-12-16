"""Subsystem Manager for Growspace Manager.

This module encapsulates the management of sub-coordinators (Irrigation, Dehumidifier,
Humidifier, CirculationFan) to reduce the responsibility of the main GrowspaceCoordinator.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from custom_components.growspace_manager.circulation_fan_coordinator import (
    CirculationFanCoordinator,
)
from custom_components.growspace_manager.climate_safety import ClimateSafety
from custom_components.growspace_manager.dehumidifier_coordinator import (
    DehumidifierCoordinator,
)
from custom_components.growspace_manager.exhaust_fan_coordinator import (
    ExhaustFanCoordinator,
)
from custom_components.growspace_manager.grow_light_coordinator import (
    GrowLightCoordinator,
)
from custom_components.growspace_manager.humidifier_coordinator import (
    HumidifierCoordinator,
)
from custom_components.growspace_manager.irrigation_coordinator import (
    IrrigationCoordinator,
)
from custom_components.growspace_manager.light_cycle_tracker import LightCycleTracker
from custom_components.growspace_manager.vwc_irrigation_coordinator import (
    VWCIrrigationCoordinator,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from ..supplemental_light_coordinator import SupplementalLightCoordinator

if TYPE_CHECKING:
    from custom_components.growspace_manager.coordinator import GrowspaceCoordinator
    from custom_components.growspace_manager.models import Growspace

_LOGGER = logging.getLogger(__name__)


@runtime_checkable
class EnvironmentController(Protocol):
    """Protocol satisfied by all per-growspace environment controllers.

    Any class with async_setup() and unload() qualifies — no explicit
    inheritance required. Register new controllers (AC, CO2, etc.) by
    instantiating them in async_setup_growspace_sub_coordinators and
    appending to the environment_controllers list for the growspace.
    """

    async def async_setup(self) -> None:
        """Start the controller."""

    def unload(self) -> None:
        """Stop the controller and release listeners."""


class SubsystemManager:
    """Manages sub-coordinators for Growspace Manager."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: GrowspaceCoordinator,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the SubsystemManager."""
        self.hass = hass
        self.coordinator = coordinator
        self.entry = entry

        self.irrigation_coordinators: dict[
            str, IrrigationCoordinator | VWCIrrigationCoordinator
        ] = {}
        self.light_cycle_trackers: dict[str, LightCycleTracker] = {}
        # All VPD/temperature/humidity controllers keyed by growspace_id.
        # Each list is ordered: [DehumidifierCoordinator, HumidifierCoordinator, CirculationFanCoordinator, ExhaustFanCoordinator, ...]
        self.environment_controllers: dict[str, list[EnvironmentController]] = {}

    async def async_initialize_sub_coordinators(
        self, growspaces: dict[str, Growspace]
    ) -> None:
        """Initialize sub-coordinators for irrigation and dehumidifier."""
        try:
            async with asyncio.TaskGroup() as tg:
                for growspace_id, gs in growspaces.items():
                    tg.create_task(
                        self.async_setup_growspace_sub_coordinators(growspace_id, gs)
                    )
        except ExceptionGroup as eg:
            for err in eg.exceptions:
                _LOGGER.error("Failed to initialize sub-coordinator: %s", err)
            _LOGGER.warning(
                "Some sub-coordinators failed to initialize, continuing with available services"
            )

    async def async_setup_growspace_sub_coordinators(
        self, growspace_id: str, gs: Growspace
    ) -> None:
        """Setup sub-coordinators for a single growspace."""
        irrigation_coordinator = VWCIrrigationCoordinator(
            self.hass, self.entry, growspace_id, self.coordinator
        )
        await irrigation_coordinator.async_setup()
        self.irrigation_coordinators[growspace_id] = irrigation_coordinator
        for zone in gs.irrigation_zones:
            if zone.id == gs.default_zone.id:
                continue
            runtime = VWCIrrigationCoordinator(
                self.hass,
                self.entry,
                growspace_id,
                self.coordinator,
                zone_id=zone.id,
                supply=irrigation_coordinator,
            )
            irrigation_coordinator.register_zone_runtime(runtime)
            await runtime.async_setup()

        light_cycle_tracker = LightCycleTracker(
            self.hass, growspace_id, self.coordinator
        )
        await light_cycle_tracker.async_setup()
        self.light_cycle_trackers[growspace_id] = light_cycle_tracker

        # One Climate Fail-Safe and Humidity Interlock per growspace (#792).
        safety = ClimateSafety(self.hass, growspace_id, self.coordinator)
        controllers: list[EnvironmentController] = [
            DehumidifierCoordinator(
                self.hass, self.entry, growspace_id, self.coordinator, safety
            ),
            HumidifierCoordinator(
                self.hass, self.entry, growspace_id, self.coordinator, safety
            ),
            CirculationFanCoordinator(
                self.hass, self.entry, growspace_id, self.coordinator
            ),
            ExhaustFanCoordinator(
                self.hass, self.entry, growspace_id, self.coordinator, safety
            ),
            GrowLightCoordinator(self.hass, self.entry, growspace_id, self.coordinator),
            SupplementalLightCoordinator(self.coordinator, growspace_id),
        ]
        # Published before setup: the Light Leak Guard's start-up check asks the
        # Supplemental Light controller whether one of its windows is running.
        self.environment_controllers[growspace_id] = controllers
        for controller in controllers:
            await controller.async_setup()

    def teardown_growspace_sub_coordinators(self, growspace_id: str) -> None:
        """Cancel and drop the sub-coordinators of a single growspace.

        A sub-coordinator holds the `Growspace` object it was built from, so
        one left behind after its growspace is removed keeps driving actuators
        from configuration that no longer exists.
        """
        if irrigation := self.irrigation_coordinators.pop(growspace_id, None):
            try:
                irrigation.async_cancel_listeners()
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Error cancelling irrigation listeners: %s", err)

        if tracker := self.light_cycle_trackers.pop(growspace_id, None):
            try:
                tracker.unload()
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Error unloading light cycle tracker: %s", err)

        for controller in self.environment_controllers.pop(growspace_id, []):
            try:
                controller.unload()
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Error unloading environment controller: %s", err)

    def get_dehumidifier_controller(
        self, growspace_id: str
    ) -> DehumidifierCoordinator | None:
        """Return the dehumidifier coordinator for a growspace, or None."""
        for c in self.environment_controllers.get(growspace_id, []):
            if isinstance(c, DehumidifierCoordinator):
                return c
        return None

    def get_humidifier_controller(
        self, growspace_id: str
    ) -> HumidifierCoordinator | None:
        """Return the humidifier coordinator for a growspace, or None."""
        for c in self.environment_controllers.get(growspace_id, []):
            if isinstance(c, HumidifierCoordinator):
                return c
        return None

    def get_circulation_fan_controller(
        self, growspace_id: str
    ) -> CirculationFanCoordinator | None:
        """Return the circulation fan coordinator for a growspace, or None."""
        for c in self.environment_controllers.get(growspace_id, []):
            if isinstance(c, CirculationFanCoordinator):
                return c
        return None

    def get_exhaust_fan_controller(
        self, growspace_id: str
    ) -> ExhaustFanCoordinator | None:
        """Return the exhaust fan coordinator for a growspace, or None."""
        for c in self.environment_controllers.get(growspace_id, []):
            if isinstance(c, ExhaustFanCoordinator):
                return c
        return None

    def get_growlight_controller(
        self, growspace_id: str
    ) -> GrowLightCoordinator | None:
        """Return the grow light coordinator for a growspace, or None."""
        for c in self.environment_controllers.get(growspace_id, []):
            if isinstance(c, GrowLightCoordinator):
                return c
        return None

    def get_supplemental_light_controller(
        self, growspace_id: str
    ) -> SupplementalLightCoordinator | None:
        """Return the supplemental lighting controller for this growspace."""
        for controller in self.environment_controllers.get(growspace_id, []):
            if isinstance(controller, SupplementalLightCoordinator):
                return controller
        return None

    def async_cancel_all(self) -> None:
        """Cancel all sub-coordinator listeners."""
        for irr_coordinator in self.irrigation_coordinators.values():
            try:
                irr_coordinator.async_cancel_listeners()
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Error cancelling irrigation listeners: %s", err)

        for tracker in self.light_cycle_trackers.values():
            try:
                tracker.unload()
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Error unloading light cycle tracker: %s", err)

        for controllers in self.environment_controllers.values():
            for controller in controllers:
                try:
                    controller.unload()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.error("Error unloading environment controller: %s", err)
