"""Run Supplemental Light Windows on Home Assistant outputs and AC Infinity ports."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
)
import homeassistant.util.dt as dt_util

from .actuator_driver import (
    AC_INFINITY_MODE_OFF,
    AC_INFINITY_MODE_ON,
    ACInfinityDriver,
    ActuatorDriver,
    async_confirm_state,
    resolve_actuator_driver,
)
from .const import DOMAIN
from .domain.irrigation_zone import effective_strategy
from .domain.light_schedule import resolve_photoperiod_hours
from .domain.manual_override import Subsystem
from .domain.supplemental_light_eligibility import ineligibility, requirement_problem
from .domain.supplemental_light_schedule import (
    DAY_MINUTES,
    LightPeriod,
    MainLightCycle,
    current_or_next_period,
    external_cycle,
    main_light_managed,
    resolve_windows,
)
from .exceptions import GrowspaceNotFoundError
from .lighting_assignments import lighting_assignment_lock, lighting_assignments

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from .coordinator import GrowspaceCoordinator
    from .models import Growspace
    from .models.supplemental_light import ExternalMainLightSchedule, SupplementalLight

_NO_MAIN_CYCLE = (
    "A main-light cycle is required: configure a managed main light "
    "or its planned lights-on and lights-off times."
)


def _watched_entities(light: SupplementalLight) -> tuple[str, ...]:
    """The entities whose change can leave ``light`` out of its desired state."""
    port = light.ac_infinity_port
    return (light.entity_id, port.power_entity) if port else (light.entity_id,)


@dataclass(frozen=True, slots=True)
class _RunDecision:
    """Where the clock is against a light's windows, and whether it may run."""

    period: LightPeriod | None
    in_window: bool
    warnings: list[str]
    ineligible: str | None

    @property
    def running(self) -> bool:
        """Inside a window and eligible."""
        return self.in_window and self.ineligible is None


class SupplementalLightCoordinator:
    """Own the timers, commands and configuration writes for one growspace."""

    def __init__(self, coordinator: GrowspaceCoordinator, growspace_id: str) -> None:
        """Bind the controller to the live growspace and Home Assistant."""
        self.coordinator = coordinator
        self.hass = coordinator.hass
        self.growspace_id = growspace_id
        self._listeners: list[Callable[[], None]] = []
        self._command_errors: dict[str, str] = {}
        self._active = False
        self._pending = False

    @property
    def _growspace(self) -> Growspace:
        return self.coordinator.growspaces[self.growspace_id]

    async def async_setup(self) -> None:
        """Restore listeners and apply the current schedule on startup."""
        self._active = True
        self._listen()
        if self._growspace.supplemental_lights:
            await self.async_reconcile()

    def unload(self) -> None:
        """Detach the controller while keeping its assignments persisted."""
        self._active = False
        self._unlisten()

    def _unlisten(self) -> None:
        for unsubscribe in self._listeners:
            unsubscribe()
        self._listeners.clear()

    def _listen(self) -> None:
        self._unlisten()
        entities = [
            entity
            for light in self._growspace.supplemental_lights
            if light.enabled
            for entity in _watched_entities(light)
        ]
        if not self._active or not entities:
            return
        self._listeners.extend(
            (
                async_track_time_change(self.hass, self._schedule_reconcile, second=0),
                async_track_state_change_event(
                    self.hass, entities, self._on_state_changed
                ),
                self.coordinator.async_add_listener(self._schedule_reconcile),
                self.coordinator.irrigation_safety.add_override_listener(
                    self._on_override
                ),
            )
        )

    @callback
    def _on_state_changed(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if new is not None and (old is None or old.state != new.state):
            self._schedule_reconcile()

    @callback
    def _on_override(self, growspace_id: str, subsystem: Subsystem) -> None:
        if growspace_id == self.growspace_id and subsystem == Subsystem.LIGHTS:
            self._schedule_reconcile()

    @callback
    def _schedule_reconcile(self, _event: object = None) -> None:
        if self._pending or not self._active:
            return
        self._pending = True
        self.coordinator.config_entry.async_create_background_task(
            self.hass, self.async_reconcile(), "supplemental_light_reconcile"
        )

    def _cycle(self, now: datetime) -> MainLightCycle | None:
        """Anchor on the managed schedule, else on the externally planned times."""
        space = self._growspace
        env = space.environment_config
        if not main_light_managed(space):
            schedule = space.external_main_light_schedule
            try:
                return external_cycle(schedule) if schedule else None
            except ValueError:
                # Only a hand-edited store can hold a time the WebSocket refuses.
                return None
        try:
            start = time.fromisoformat(space.light_cycle.lights_on_time)
        except ValueError:
            return None
        plants = self._plants()
        duration = round(
            resolve_photoperiod_hours(
                plants, env.veg_day_hours, env.flower_day_hours, now.date()
            )
            * 60
        )
        if not 0 < duration <= DAY_MINUTES:
            return None
        return MainLightCycle(start.hour * 60 + start.minute, duration)

    def _ownership_problem(self, light: SupplementalLight) -> str | None:
        entry = er.async_get(self.hass).async_get(light.entity_id)
        if entry is not None and entry.platform == DOMAIN:
            # The integration's own switches (automation, irrigation armed)
            # are controls, not outputs: a window would toggle them daily.
            return (
                f"{light.entity_id} is a Growspace Manager control, not a light output."
            )
        for space, role, entity in lighting_assignments(
            self.coordinator, self._growspace
        ):
            if entity == light.entity_id and (
                space is not self._growspace or role == "main light"
            ):
                return f"{entity} is already assigned as a {role} in {space.name}."
        return None

    def _hold_reason(self) -> str | None:
        safety = self.coordinator.irrigation_safety
        if safety.override_for(self.growspace_id, Subsystem.LIGHTS) is not None:
            return "Lights Manual Override is active."
        if not safety.commands_allowed(self.growspace_id, Subsystem.LIGHTS):
            return "Growspace automation is stopped."
        return None

    def _ineligibility(self, light: SupplementalLight, now: datetime) -> str | None:
        """Explain why the growspace's Plants do not admit ``light`` today."""
        if light.stage_requirement is None:
            return None
        return ineligibility(
            light.stage_requirement, self._plants(), observed_on=now.date()
        )

    def _plants(self) -> list[Any]:
        return self.coordinator.services.growspaces.get_growspace_plants(
            self.growspace_id
        )

    def _should_run(
        self, light: SupplementalLight, now: datetime, cycle: MainLightCycle | None
    ) -> _RunDecision:
        """Decide in one place whether ``light`` is on: in a window and eligible."""
        period, in_window, warnings = self._period(light, now, cycle)
        return _RunDecision(
            period, in_window, warnings, self._ineligibility(light, now)
        )

    def _reported_state(self, light: SupplementalLight) -> str:
        """Report ``on``/``off`` for a port's On/Off modes, else its raw state."""
        state = self.hass.states.get(light.entity_id)
        if state is None:
            return STATE_UNAVAILABLE
        if light.ac_infinity_port is not None:
            return {AC_INFINITY_MODE_ON: STATE_ON, AC_INFINITY_MODE_OFF: STATE_OFF}.get(
                state.state, state.state
            )
        return state.state

    def _reachable(self, light: SupplementalLight, state: str, turn_on: bool) -> bool:
        """Whether the command ``turn_on`` asks for can reach the output.

        A port in another Active Mode (``Schedule``, ``Auto``, ...) is reachable
        and is commanded back. Switching it off needs only its mode select;
        switching it on also needs a readable power control, since a level that
        cannot be read can never be confirmed. A light or switch must report on
        or off.
        """
        port = light.ac_infinity_port
        if port is None:
            return state in (STATE_ON, STATE_OFF)
        if state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False
        power = self.hass.states.get(port.power_entity)
        return not turn_on or (
            power is not None and power.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        )

    def _reported_level(self, light: SupplementalLight) -> int | None:
        """The intensity a port reports, or ``None`` when unreadable or not a port."""
        if light.ac_infinity_port is None:
            return None
        state = self.hass.states.get(light.ac_infinity_port.power_entity)
        try:
            return round(float(state.state)) if state is not None else None
        except ValueError:
            return None

    def _settled(self, light: SupplementalLight, state: str, running: bool) -> bool:
        """Whether the output already holds the state ``running`` asks for."""
        if not running:
            return state == STATE_OFF
        port = light.ac_infinity_port
        return state == STATE_ON and (
            port is None or self._reported_level(light) == port.on_level
        )

    def _resolve(
        self, light: SupplementalLight, cycle: MainLightCycle
    ) -> tuple[list[LightPeriod], list[str]]:
        return resolve_windows(
            light.windows,
            cycle.duration_minutes,
            allow_outside=self._growspace.supplemental_outside_cycle_allowed,
        )

    def in_authorized_window(self, now: datetime) -> bool:
        """Whether any Supplemental Light is meant to be on by schedule now.

        Answers from configuration and the clock alone, not from what an output
        reports, so light left on past its window is not excused.
        """
        if self._hold_reason():
            return False
        cycle = self._cycle(now)
        return any(
            light.enabled
            and self._ownership_problem(light) is None
            and self._should_run(light, now, cycle).running
            for light in self._growspace.supplemental_lights
        )

    def _period(
        self, light: SupplementalLight, now: datetime, cycle: MainLightCycle | None
    ) -> tuple[LightPeriod | None, bool, list[str]]:
        if cycle is None:
            return None, False, []
        periods, reasons = self._resolve(light, cycle)
        elapsed = (now.hour * 60 + now.minute - cycle.start_minute) % DAY_MINUTES
        period, running = current_or_next_period(periods, elapsed)
        return period, running, reasons

    def status(self) -> dict[str, Any]:
        """Report the cycle, device state and active or next union of windows."""
        now = dt_util.now()
        cycle = self._cycle(now)
        lights = []
        for light in self._growspace.supplemental_lights:
            decision = self._should_run(light, now, cycle)
            period, running = decision.period, decision.running
            ineligible = decision.ineligible
            state = self._reported_state(light)
            reason = (
                "Supplemental Light is disabled."
                if not light.enabled
                else self._ownership_problem(light) or self._hold_reason()
            )
            if reason is None and not self._reachable(light, state, running):
                reason = "Output is unavailable."
            if reason is None and cycle is None:
                reason = _NO_MAIN_CYCLE
            if reason is None:
                reason = self._command_errors.get(light.entity_id) or ineligible
            if reason is None and not running:
                reason = (
                    "Outside the scheduled windows." if period else "No valid windows."
                )
            lights.append(
                {
                    "light": light.to_dict(),
                    "state": state,
                    "reported_level": self._reported_level(light),
                    "active": running,
                    # Inside a window while held off reads apart from "next".
                    "in_window": decision.in_window,
                    "window": (
                        period.resolve(cycle.start_minute) if period and cycle else None
                    ),
                    "reason": reason,
                    "warnings": decision.warnings,
                }
            )
        schedule = self._growspace.external_main_light_schedule
        lights_on, source = effective_strategy(self._growspace).steering_lights_on()
        return {
            "cycle": (
                {
                    "start_minute": cycle.start_minute,
                    "duration_minutes": cycle.duration_minutes,
                }
                if cycle
                else None
            ),
            "main_light_managed": main_light_managed(self._growspace),
            "external_main_light_schedule": schedule.to_dict() if schedule else None,
            "outside_cycle_allowed": self._growspace.supplemental_outside_cycle_allowed,
            # Always the lights-on crop steering follows, so Growlights can show it.
            "steering_lights_on": {"time": lights_on[:5], "source": source.value},
            "lights": lights,
        }

    def _driver(self, light: SupplementalLight) -> ActuatorDriver | None:
        port = light.ac_infinity_port
        if port is None:
            return resolve_actuator_driver(
                self.hass, light.entity_id, raise_errors=True
            )
        return ACInfinityDriver(
            self.hass,
            mode_entity=light.entity_id,
            speed_entity=port.power_entity,
            on_speed=port.on_level,
            raise_errors=True,
        )

    async def _command(self, light: SupplementalLight, turn_on: bool) -> None:
        driver = self._driver(light)
        if driver is None:
            raise ValueError(
                f"{light.entity_id} is not a supported Supplemental Light output."
            )
        if turn_on:
            await driver.turn_on()
        else:
            await driver.turn_off()

    async def async_reconcile(self) -> None:
        """Follow the current clock and never replay a window lost to downtime."""
        async with lighting_assignment_lock(self.hass):
            self._pending = False
            if not self._active or self.growspace_id not in self.coordinator.growspaces:
                return
            for light in self._growspace.supplemental_lights:
                if not self._active or self._hold_reason():
                    return
                if light.enabled and self._ownership_problem(light) is None:
                    await self._reconcile_light(light)

    async def _reconcile_light(self, light: SupplementalLight) -> None:
        entity = light.entity_id
        state = self._reported_state(light)
        now = dt_util.now()
        # A Plant that stops qualifying ends an active window at once.
        running = self._should_run(light, now, self._cycle(now)).running
        if not self._reachable(light, state, running):
            return
        if self._settled(light, state, running):
            self._command_errors.pop(entity, None)
            return
        try:
            await self._command(light, running)
        except Exception as err:  # noqa: BLE001 - an actuator can fail with any exception
            action = "on" if running else "off"
            self._command_errors[entity] = f"Could not switch {entity} {action}: {err}"
        else:
            self._command_errors.pop(entity, None)

    async def _try_release(self, light: SupplementalLight) -> str | None:
        entity = light.entity_id
        if reason := self._ownership_problem(light) or self._hold_reason():
            return reason
        if not self._reachable(light, self._reported_state(light), turn_on=False):
            return f"{entity} is unavailable."
        try:
            await self._command(light, False)
        except Exception as err:  # noqa: BLE001 - an actuator can fail with any exception
            return f"Could not switch {entity} off: {err}"
        off = AC_INFINITY_MODE_OFF if light.ac_infinity_port is not None else STATE_OFF
        if not await async_confirm_state(self.hass, entity, off, first_read=0):
            return f"{entity} did not report off after the command."
        return None

    async def async_save(
        self,
        original_entity: str | None,
        light: SupplementalLight | None,
        release_anyway: bool,
    ) -> dict[str, Any]:
        """Validate, safely release the old output, and persist the change."""
        async with lighting_assignment_lock(self.hass):
            space = self.coordinator.growspaces.get(self.growspace_id)
            if space is None:
                raise GrowspaceNotFoundError(
                    f"Growspace {self.growspace_id} not found."
                )
            previous = space.supplemental_lights
            old = next(
                (item for item in previous if item.entity_id == original_entity), None
            )
            if original_entity is not None and old is None:
                raise ValueError("The original Supplemental Light no longer exists.")
            if light is not None:
                self._validate_light(light, old)
            if (
                old is not None
                and old.enabled
                and (
                    light is None
                    or not light.enabled
                    or light.entity_id != old.entity_id
                )
                and (reason := await self._try_release(old))
                and not release_anyway
            ):
                return {
                    "release_required": {"entity_id": old.entity_id, "reason": reason}
                }

            space.supplemental_lights = [item for item in previous if item is not old]
            if light is not None:
                index = previous.index(old) if old else len(previous)
                space.supplemental_lights.insert(index, light)
            try:
                await self.coordinator.services.save()
            except Exception:
                space.supplemental_lights = previous
                self._schedule_reconcile()
                raise
            if old is not None:
                self._command_errors.pop(old.entity_id, None)
            self._listen()
        await self.async_reconcile()
        return {"release_required": None}

    def _validate_light(
        self, light: SupplementalLight, old: SupplementalLight | None
    ) -> None:
        is_mode_select = light.entity_id.startswith("select.")
        if is_mode_select and light.ac_infinity_port is None:
            raise ValueError(
                f"{light.entity_id} needs its AC Infinity power control and on-level."
            )
        if not is_mode_select and light.ac_infinity_port is not None:
            raise ValueError(
                "Only an AC Infinity Active Mode select can carry port controls."
            )
        # Disabling an existing assignment only ever stops commands, so it
        # stays possible for one that is no longer a valid output.
        disabling = (
            old is not None and not light.enabled and light.entity_id == old.entity_id
        )
        if not disabling and (problem := self._ownership_problem(light)):
            raise ValueError(problem)
        if light.stage_requirement is not None and (
            problem := requirement_problem(light.stage_requirement)
        ):
            raise ValueError(problem)
        if any(
            item is not old and item.entity_id == light.entity_id
            for item in self._growspace.supplemental_lights
        ):
            raise ValueError(
                f"{light.entity_id} is already assigned as a supplemental light "
                f"in {self._growspace.name}."
            )

        # Disabling a formerly valid assignment must remain possible after
        # a main schedule edit or removal makes its saved windows invalid.
        if (
            old
            and not light.enabled
            and light.entity_id == old.entity_id
            and light.windows == old.windows
        ):
            return
        cycle = self._cycle(dt_util.now())
        if cycle is None:
            raise ValueError(_NO_MAIN_CYCLE)
        _, reasons = self._resolve(light, cycle)
        if reasons:
            raise ValueError(" ".join(reasons))

    async def async_save_external_schedule(
        self, schedule: ExternalMainLightSchedule | None
    ) -> None:
        """Persist the planned main-light times and follow them at once.

        Windows the new cycle inverts are skipped and explained by the status
        rather than refused here, so the valid windows keep running.
        """
        if schedule is not None and external_cycle(schedule) is None:
            raise ValueError("Planned main lights-off must differ from lights-on.")
        async with lighting_assignment_lock(self.hass):
            space = self.coordinator.growspaces.get(self.growspace_id)
            if space is None:
                raise GrowspaceNotFoundError(
                    f"Growspace {self.growspace_id} not found."
                )
            previous = space.external_main_light_schedule
            space.external_main_light_schedule = schedule
            try:
                await self.coordinator.services.save()
            except Exception:
                space.external_main_light_schedule = previous
                raise
        await self.async_reconcile()

    async def async_save_outside_cycle(self, allowed: bool) -> None:
        """Persist the growspace's opt-in and follow it at once.

        Withdrawing it keeps the outside windows stored and skips them, so an
        output one of them has on is switched off by the reconcile.
        """
        async with lighting_assignment_lock(self.hass):
            space = self.coordinator.growspaces.get(self.growspace_id)
            if space is None:
                raise GrowspaceNotFoundError(
                    f"Growspace {self.growspace_id} not found."
                )
            previous = space.supplemental_outside_cycle_allowed
            space.supplemental_outside_cycle_allowed = allowed
            try:
                await self.coordinator.services.save()
            except Exception:
                space.supplemental_outside_cycle_allowed = previous
                raise
        await self.async_reconcile()

    async def async_release_all(self) -> None:
        """Switch off assigned outputs before their growspace is removed."""
        for light in self._growspace.supplemental_lights:
            if light.enabled and (reason := await self._try_release(light)):
                raise HomeAssistantError(
                    f"{reason} Release {light.entity_id} in Growlights before removing the growspace."
                )
