"""Read and edit Supplemental Lights through the WebSocket command lifecycle."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from ..const import DOMAIN
from ..domain.supplemental_light_eligibility import REQUIREMENT_STAGES
from ..exceptions import CoordinatorNotReadyError
from ..models.supplemental_light import (
    ExternalMainLightSchedule,
    LightAnchor,
    StageAgeUnit,
    SupplementalLight,
)
from ._common import WS_MSG_USER, WSCommand

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from ..coordinator import GrowspaceCoordinator
    from ..supplemental_light_coordinator import SupplementalLightCoordinator

_GET = f"{DOMAIN}/get_supplemental_lights"
_SAVE = f"{DOMAIN}/save_supplemental_light"
_SAVE_SCHEDULE = f"{DOMAIN}/save_external_main_light_schedule"
_SAVE_OUTSIDE_CYCLE = f"{DOMAIN}/save_supplemental_outside_cycle"
_CLOCK = vol.All(str, vol.Match(r"^([01]\d|2[0-3]):[0-5]\d$"))
_SCHEDULE = vol.Any(
    None,
    {vol.Required("lights_on_time"): _CLOCK, vol.Required("lights_off_time"): _CLOCK},
)
# A light or switch, or the Active Mode select of an AC Infinity port.
_OUTPUT = vol.All(cv.entity_id, vol.Match(r"^(light|switch|select)\."))
_AC_INFINITY_PORT = {
    vol.Required("power_entity"): vol.All(cv.entity_id, vol.Match(r"^number\.")),
    vol.Required("on_level"): vol.All(int, vol.Range(min=1, max=10)),
}
_ENDPOINT = {
    vol.Required("anchor"): vol.In([anchor.value for anchor in LightAnchor]),
    vol.Required("offset_minutes"): vol.All(int, vol.Range(min=-1440, max=1440)),
}
_STAGE_AGE = vol.Any(None, vol.All(int, vol.Range(min=0, max=3650)))
_STAGE_REQUIREMENT = {
    vol.Required("stage"): vol.In([stage.value for stage in REQUIREMENT_STAGES]),
    vol.Optional("unit", default=StageAgeUnit.DAYS.value): vol.In(
        [unit.value for unit in StageAgeUnit]
    ),
    vol.Optional("min_age", default=None): _STAGE_AGE,
    vol.Optional("max_age", default=None): _STAGE_AGE,
}
_LIGHT = {
    vol.Required("entity_id"): _OUTPUT,
    vol.Required("enabled"): cv.boolean,
    vol.Required("windows"): vol.All(
        [{vol.Required("start"): _ENDPOINT, vol.Required("end"): _ENDPOINT}],
        vol.Length(min=1),
    ),
    vol.Optional("stage_requirement", default=None): vol.Any(None, _STAGE_REQUIREMENT),
    vol.Optional("ac_infinity_port", default=None): vol.Any(None, _AC_INFINITY_PORT),
}


def _controller(
    coordinator: GrowspaceCoordinator, growspace_id: str
) -> SupplementalLightCoordinator:
    controller = coordinator.services.growspaces.get_supplemental_light_controller(
        growspace_id
    )
    if controller is None:
        raise CoordinatorNotReadyError("Supplemental Lights are still loading.")
    return controller


def _get(
    _hass: HomeAssistant, coordinator: GrowspaceCoordinator, msg: dict[str, Any]
) -> dict[str, Any]:
    return _controller(coordinator, msg["growspace_id"]).status()


def _require_admin(msg: dict[str, Any]) -> None:
    if not msg[WS_MSG_USER].is_admin:
        raise ServiceValidationError(
            "Only an administrator can change Supplemental Lights "
            "or the planned main-light times."
        )


async def _save(
    _hass: HomeAssistant, coordinator: GrowspaceCoordinator, msg: dict[str, Any]
) -> dict[str, Any]:
    _require_admin(msg)
    light = SupplementalLight.from_dict(msg["light"]) if "light" in msg else None
    original = msg.get("original_entity")
    if light is None and original is None:
        raise ValueError("Choose a Supplemental Light to delete.")
    return await _controller(coordinator, msg["growspace_id"]).async_save(
        original, light, msg["release_anyway"]
    )


async def _save_schedule(
    _hass: HomeAssistant, coordinator: GrowspaceCoordinator, msg: dict[str, Any]
) -> None:
    _require_admin(msg)
    raw = msg["schedule"]
    await _controller(coordinator, msg["growspace_id"]).async_save_external_schedule(
        ExternalMainLightSchedule.from_dict(raw) if raw is not None else None
    )


async def _save_outside_cycle(
    _hass: HomeAssistant, coordinator: GrowspaceCoordinator, msg: dict[str, Any]
) -> None:
    _require_admin(msg)
    await _controller(coordinator, msg["growspace_id"]).async_save_outside_cycle(
        msg["allowed"]
    )


COMMANDS = [
    WSCommand(
        _GET,
        _get,
        websocket_api.BASE_COMMAND_MESSAGE_SCHEMA.extend(
            {vol.Required("type"): _GET, vol.Required("growspace_id"): str}
        ),
        sync=True,
    ),
    WSCommand(
        _SAVE,
        _save,
        websocket_api.BASE_COMMAND_MESSAGE_SCHEMA.extend(
            {
                vol.Required("type"): _SAVE,
                vol.Required("growspace_id"): str,
                vol.Optional("light"): _LIGHT,
                vol.Optional("original_entity"): _OUTPUT,
                vol.Optional("release_anyway", default=False): bool,
            }
        ),
        actor=True,
    ),
    WSCommand(
        _SAVE_SCHEDULE,
        _save_schedule,
        websocket_api.BASE_COMMAND_MESSAGE_SCHEMA.extend(
            {
                vol.Required("type"): _SAVE_SCHEDULE,
                vol.Required("growspace_id"): str,
                vol.Required("schedule"): _SCHEDULE,
            }
        ),
        actor=True,
    ),
    WSCommand(
        _SAVE_OUTSIDE_CYCLE,
        _save_outside_cycle,
        websocket_api.BASE_COMMAND_MESSAGE_SCHEMA.extend(
            {
                vol.Required("type"): _SAVE_OUTSIDE_CYCLE,
                vol.Required("growspace_id"): str,
                vol.Required("allowed"): bool,
            }
        ),
        actor=True,
    ),
]
