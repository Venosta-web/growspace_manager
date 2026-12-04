"""Exercise Supplemental Lights from the WebSocket editor to a HA output."""

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.growspace_manager.const import DOMAIN
from custom_components.growspace_manager.coordinator import GrowspaceCoordinator
from custom_components.growspace_manager.coordinator_builder import CoordinatorBuilder
from custom_components.growspace_manager.domain.environment_patch import (
    EnvironmentPatch,
    EnvironmentPatchError,
)
from custom_components.growspace_manager.domain.manual_override import Subsystem
from custom_components.growspace_manager.exceptions import GrowspaceNotFoundError
from custom_components.growspace_manager.models import GrowLightConfig, Growspace
from custom_components.growspace_manager.models.supplemental_light import (
    ExternalMainLightSchedule,
    SupplementalLight,
)
from custom_components.growspace_manager.services.environment_patch_commit import (
    async_commit_environment_patch,
)
from custom_components.growspace_manager.supplemental_light_coordinator import (
    SupplementalLightCoordinator,
)
from custom_components.growspace_manager.websocket import async_register_websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
import homeassistant.util.dt as dt_util
from tests.common import MockConfigEntry

ENTITY = "switch.supplemental"
WINDOWS = [
    {
        "start": {"anchor": "lights_on", "offset_minutes": 60},
        "end": {"anchor": "lights_on", "offset_minutes": 180},
    },
    {
        "start": {"anchor": "lights_on", "offset_minutes": 120},
        "end": {"anchor": "lights_off", "offset_minutes": -720},
    },
]


@pytest.fixture
async def tent(
    hass: HomeAssistant,
) -> AsyncIterator[tuple[MockConfigEntry, GrowspaceCoordinator, Growspace]]:
    """Provide a managed main-light cycle and a real HA switch service."""
    entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    coordinator = CoordinatorBuilder(hass, entry).build(
        data={}, options={}, strain_library=MagicMock(), seedfinder_scraper=MagicMock()
    )
    entry.runtime_data = coordinator
    growspace = Growspace(id="tent", name="Tent")
    growspace.environment_config.growlight_config = GrowLightConfig(enabled=True)
    growspace.environment_config.growlight_entities = ["light.main"]
    coordinator._data_repository.add_growspace(growspace)
    coordinator.async_commit = AsyncMock()
    coordinator.services.growspaces.get_growspace_plants = MagicMock(return_value=[])
    async_register_websocket_api(hass)

    @callback
    def set_switch(call: ServiceCall) -> None:
        hass.states.async_set(
            call.data["entity_id"], call.service.removeprefix("turn_")
        )

    hass.services.async_register("switch", "turn_on", set_switch)
    hass.services.async_register("switch", "turn_off", set_switch)
    hass.states.async_set(ENTITY, "off")
    controller = SupplementalLightCoordinator(coordinator, growspace.id)
    coordinator._subsystem_manager.environment_controllers[growspace.id] = [controller]
    await controller.async_setup()
    yield entry, coordinator, growspace
    controller.unload()
    coordinator.irrigation_safety.async_stop_overrides()


async def _command(client: Any, command: str, **data: Any) -> dict[str, Any]:
    await client.send_json_auto_id(
        {"type": f"{DOMAIN}/{command}", "growspace_id": "tent", **data}
    )
    return await client.receive_json()


async def test_save_to_actuation(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Save both windows, run their union, and return the stored config."""
    client = await hass_ws_client(hass)
    freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
    result = await _command(
        client,
        "save_supplemental_light",
        light={"entity_id": ENTITY, "enabled": True, "windows": WINDOWS},
    )
    assert result["success"], result
    assert hass.states.get(ENTITY).state == "on"

    result = await _command(client, "get_supplemental_lights")
    assert result["success"], result
    status = result["result"]["lights"][0]
    assert status["light"]["windows"] == WINDOWS
    assert status["window"] == {"start": "07:00", "end": "12:00"}
    assert status["state"] == "on"
    await client.close()


async def _save(client: Any, entity_id: str = ENTITY, **change: Any) -> dict[str, Any]:
    light = {"entity_id": entity_id, "enabled": True, "windows": WINDOWS}
    light.update(change.pop("light_patch", {}))
    return await _command(client, "save_supplemental_light", light=light, **change)


async def test_restart_mid_window_rejoins_and_exits_at_the_boundary(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Restore through the growspace storage model and keep only the time left."""
    _, coordinator, growspace = tent
    async with await hass_ws_client(hass) as client:
        assert (await _save(client))["success"]
    controller = coordinator.services.growspaces.get_supplemental_light_controller(
        growspace.id
    )
    controller.unload()
    restored = Growspace.from_dict(growspace.to_dict())
    coordinator._data_repository.add_growspace(restored)

    freezer.move_to(datetime(2026, 1, 13, 11, 59, tzinfo=dt_util.DEFAULT_TIME_ZONE))
    await controller.async_setup()
    assert hass.states.get(ENTITY).state == "on"
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "off"

    hass.states.async_set(ENTITY, "unavailable")
    await hass.async_block_till_done()
    hass.states.async_set(ENTITY, "on")
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "off"


async def test_schedule_edit_skips_only_the_newly_invalid_window(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A shorter main cycle invalidates the lights-off-relative window."""
    _, coordinator, growspace = tent
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        assert (await _save(client))["success"]
        assert hass.states.get(ENTITY).state == "on"
        await async_commit_environment_patch(
            hass, coordinator, growspace, EnvironmentPatch(values={"veg_day_hours": 12})
        )
        await hass.async_block_till_done()
        status = (await _command(client, "get_supplemental_lights"))["result"][
            "lights"
        ][0]
        assert status["warnings"] == ["Window 2 must end after it starts."]
        assert status["window"] == {"start": "07:00", "end": "09:00"}
        assert status["active"]
        assert hass.states.get(ENTITY).state == "on"


@pytest.mark.parametrize("release", ["disable", "delete", "reassign"])
@pytest.mark.parametrize("failure", ["unavailable", "command", "override"])
async def test_release_requires_explicit_choice_on_failure(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, failure: str, release: str
) -> None:
    """Keep the assigned output until its release has been explicitly authorized."""
    _, coordinator, growspace = tent
    replacement = "switch.replacement"
    hass.states.async_set(replacement, "off")
    async with await hass_ws_client(hass) as client:
        assert (await _save(client))["success"]
        match failure:
            case "unavailable":
                hass.states.async_set(ENTITY, "unavailable")
                expected = "unavailable"
            case "command":

                async def fail_off(_call: ServiceCall) -> None:
                    raise HomeAssistantError("device did not respond")

                hass.services.async_register("switch", "turn_off", fail_off)
                expected = "device did not respond"
            case _:
                await coordinator.irrigation_safety.async_set_override(
                    growspace.id, Subsystem.LIGHTS, timedelta(hours=1), None
                )
                expected = "Lights Manual Override"
        change: dict[str, Any] = {"original_entity": ENTITY}
        if release == "disable":
            change["light"] = {
                "entity_id": ENTITY,
                "enabled": False,
                "windows": WINDOWS,
            }
        elif release == "reassign":
            change["light"] = {
                "entity_id": replacement,
                "enabled": True,
                "windows": WINDOWS,
            }

        result = await _command(client, "save_supplemental_light", **change)
        assert result["success"], result
        assert expected in result["result"]["release_required"]["reason"]
        assert [
            (light.entity_id, light.enabled) for light in growspace.supplemental_lights
        ] == [(ENTITY, True)]
        result = await _command(
            client, "save_supplemental_light", **change, release_anyway=True
        )
        assert result["success"], result
        assert result["result"]["release_required"] is None
        if release == "delete":
            assert not growspace.supplemental_lights
        else:
            assert [light.to_dict() for light in growspace.supplemental_lights] == [
                change["light"]
            ]


async def test_duplicate_roles_and_invalid_windows_are_refused(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any
) -> None:
    """The main assignment path and supplemental write both report the existing owner."""
    _, coordinator, growspace = tent
    other = Growspace(id="nursery", name="Nursery")
    other.environment_config.growlight_entities = ["switch.nursery"]
    coordinator._data_repository.add_growspace(other)

    async with await hass_ws_client(hass) as client:
        conflict = await _save(client, "switch.nursery")
        assert "main light in Nursery" in conflict["error"]["message"]
        conflict = await _save(client, "light.main")
        assert "main light in Tent" in conflict["error"]["message"]
        invalid = await _save(
            client,
            light_patch={
                "windows": [
                    {
                        "start": {"anchor": "lights_on", "offset_minutes": -1},
                        "end": {"anchor": "lights_on", "offset_minutes": 1},
                    }
                ]
            },
        )
        assert "outside the planned main-light cycle" in invalid["error"]["message"]
        assert (await _save(client))["success"]
        conflict = await _save(client)
        assert "supplemental light in Tent" in conflict["error"]["message"]
        for target in (growspace, other):
            with pytest.raises(
                EnvironmentPatchError, match="supplemental light in Tent"
            ):
                await async_commit_environment_patch(
                    hass,
                    coordinator,
                    target,
                    EnvironmentPatch(values={"growlight_entities": [ENTITY]}),
                )


@pytest.mark.parametrize("expiry", [False, True])
async def test_override_holds_and_reconciles_when_it_ends(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    freezer: FrozenDateTimeFactory,
    expiry: bool,
) -> None:
    """Keep manual control until the grower clears it or its timer expires."""
    _, coordinator, growspace = tent
    safety = coordinator.irrigation_safety
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        await safety.async_set_override(
            growspace.id, Subsystem.LIGHTS, timedelta(minutes=2), None
        )
        assert (await _save(client))["success"]
        assert hass.states.get(ENTITY).state == "off"
        status = (await _command(client, "get_supplemental_lights"))["result"][
            "lights"
        ][0]
        assert "Lights Manual Override" in status["reason"]
        if expiry:
            freezer.tick(timedelta(minutes=2))
            async_fire_time_changed(hass)
        else:
            await safety.async_clear_override(growspace.id, Subsystem.LIGHTS, None)
        await hass.async_block_till_done()
        assert hass.states.get(ENTITY).state == "on"


async def test_reassignment_turns_the_old_light_off_before_saving(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, freezer: FrozenDateTimeFactory
) -> None:
    """The old output is off at the moment persistence sees the new assignment."""
    _, coordinator, _ = tent
    replacement = "switch.replacement"
    hass.states.async_set(replacement, "off")
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        assert (await _save(client))["success"]

        async def verify_release() -> None:
            assert hass.states.get(ENTITY).state == "off"
            assert hass.states.get(replacement).state == "off"

        coordinator.async_commit.side_effect = verify_release
        result = await _save(client, replacement, original_entity=ENTITY)
        assert result["success"], result
        assert hass.states.get(replacement).state == "on"


async def test_overnight_overlap_never_switches_at_interior_boundaries(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Two overlapping windows stay on through both interior ends and midnight."""
    _, coordinator, growspace = tent
    growspace.light_cycle.lights_on_time = "20:00"
    growspace.environment_config.veg_day_hours = 12
    windows = [
        {
            "start": {"anchor": "lights_on", "offset_minutes": 180},
            "end": {"anchor": "lights_on", "offset_minutes": 300},
        },
        {
            "start": {"anchor": "lights_on", "offset_minutes": 240},
            "end": {"anchor": "lights_off", "offset_minutes": -360},
        },
    ]
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 23, 59, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        assert (await _save(client, light_patch={"windows": windows}))["success"]
        assert hass.states.get(ENTITY).state == "on"
    initial = hass.states.get(ENTITY).last_changed
    for minutes in (1, 60):
        freezer.tick(timedelta(minutes=minutes))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert hass.states.get(ENTITY).last_changed == initial
    freezer.tick(timedelta(minutes=60))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "off"

    freezer.tick(timedelta(hours=22))
    controller = coordinator.services.growspaces.get_supplemental_light_controller(
        growspace.id
    )
    await controller.async_reconcile()
    assert hass.states.get(ENTITY).state == "on"
    growspace.light_cycle.lights_on_time = "invalid"
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    status = controller.status()
    assert status["cycle"] is None
    assert "main-light cycle is required" in status["lights"][0]["reason"]
    assert hass.states.get(ENTITY).state == "off"


async def test_release_is_refused_when_an_off_command_does_not_change_state(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Successful HA service dispatch can leave the old light on."""
    from custom_components.growspace_manager import supplemental_light_coordinator
    from custom_components.growspace_manager.actuator_driver import async_confirm_state

    async def read_without_waiting(hass, entity_id, expected, *, first_read):
        return await async_confirm_state(
            hass, entity_id, expected, first_read=first_read, timeout=0
        )

    monkeypatch.setattr(
        supplemental_light_coordinator, "async_confirm_state", read_without_waiting
    )
    async with await hass_ws_client(hass) as client:
        assert (await _save(client))["success"]

        @callback
        def ignore_off(_call: ServiceCall) -> None:
            pass

        hass.services.async_register("switch", "turn_off", ignore_off)
        hass.states.async_set(ENTITY, "on")
        result = await _command(
            client, "save_supplemental_light", original_entity=ENTITY
        )
        assert "did not report off" in result["result"]["release_required"]["reason"]
        assert hass.states.get(ENTITY).state == "on"


async def test_failed_save_reinstates_the_previous_assignment(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A failed persistence call leaves the original light assigned and scheduled."""
    _, coordinator, growspace = tent
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        assert (await _save(client))["success"]
        coordinator.async_commit.side_effect = OSError("Cannot save")
        result = await _command(
            client, "save_supplemental_light", original_entity=ENTITY
        )
        assert not result["success"]
        await hass.async_block_till_done()
        assert [light.entity_id for light in growspace.supplemental_lights] == [ENTITY]
        assert hass.states.get(ENTITY).state == "on"


async def test_main_light_assignments_are_exclusive_across_entries(
    hass: HomeAssistant, tent: Any
) -> None:
    """The main-light editor cannot add an entity already owned by another entry."""
    _, coordinator, growspace = tent
    other_entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    other_entry.add_to_hass(hass)
    other = Growspace(id="nursery", name="Nursery")
    other.environment_config.growlight_entities = [ENTITY]
    other_entry.runtime_data = MagicMock(growspaces={other.id: other})
    for outputs, message in (
        ([ENTITY], "main light in Nursery"),
        (["switch.new", "switch.new"], "main light in Tent"),
    ):
        with pytest.raises(EnvironmentPatchError, match=message):
            await async_commit_environment_patch(
                hass,
                coordinator,
                growspace,
                EnvironmentPatch(values={"growlight_entities": outputs}),
            )


async def test_non_admin_can_read_but_cannot_assign_a_light(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    hass_read_only_access_token: str,
) -> None:
    """Only administrators can grant automation control of an output."""
    async with await hass_ws_client(hass, hass_read_only_access_token) as client:
        assert (await _command(client, "get_supplemental_lights"))["success"]
        result = await _save(client)
        assert "Only an administrator" in result["error"]["message"]


async def test_growspace_deletion_keeps_an_unreachable_assignment(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any
) -> None:
    """Whole-growspace deletion cannot bypass the device release flow."""
    _, coordinator, growspace = tent
    async with await hass_ws_client(hass) as client:
        assert (await _save(client))["success"]
        hass.states.async_set(ENTITY, "unavailable")
        with pytest.raises(
            HomeAssistantError, match="Release switch.supplemental in Growlights"
        ):
            await coordinator.services.growspaces.remove_growspace(growspace.id)
        assert growspace.id in coordinator.growspaces
        result = await _command(
            client,
            "save_supplemental_light",
            original_entity=ENTITY,
            release_anyway=True,
        )
        assert result["success"]
    await coordinator.services.growspaces.remove_growspace(growspace.id)
    assert growspace.id not in coordinator.growspaces


async def test_requests_before_the_controller_loads_are_refused(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any
) -> None:
    """Neither the editor nor growspace removal acts without a loaded controller."""
    _, coordinator, growspace = tent
    async with await hass_ws_client(hass) as client:
        assert (await _save(client))["success"]
        coordinator._subsystem_manager.environment_controllers[growspace.id] = []
        result = await _command(client, "get_supplemental_lights")
        assert "still loading" in result["error"]["message"]
        result = await _command(client, "save_supplemental_light")
        assert "Choose a Supplemental Light" in result["error"]["message"]
    with pytest.raises(ServiceValidationError, match="still loading"):
        await coordinator.services.growspaces.remove_growspace(growspace.id)
    assert growspace.id in coordinator.growspaces


async def test_status_names_why_an_enabled_light_is_idle(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Each hold reports its own reason instead of a generic idle state."""
    _, coordinator, growspace = tent
    env = growspace.environment_config
    controller = coordinator.services.growspaces.get_supplemental_light_controller(
        growspace.id
    )

    def reason() -> str:
        return controller.status()["lights"][0]["reason"]

    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        assert (await _save(client))["success"]
    freezer.move_to(datetime(2026, 1, 12, 13, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE))
    assert reason() == "Outside the scheduled windows."

    hass.states.async_set(ENTITY, "unavailable")
    assert reason() == "Output is unavailable."
    hass.states.async_set(ENTITY, "off")

    env.veg_day_hours = 0
    assert controller.status()["cycle"] is None
    env.veg_day_hours = 18
    env.growlight_entities = []
    assert controller.status()["cycle"] is None
    env.growlight_entities = ["light.main"]

    await coordinator.irrigation_safety.async_set_control(
        growspace.id, "automation", False, None
    )
    assert reason() == "Growspace automation is stopped."


async def test_a_failed_command_is_reported_until_one_succeeds(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An output without a usable driver keeps its error on the status."""
    from custom_components.growspace_manager import supplemental_light_coordinator

    _, coordinator, growspace = tent
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        assert (await _save(client))["success"]
    controller = coordinator.services.growspaces.get_supplemental_light_controller(
        growspace.id
    )
    monkeypatch.setattr(
        supplemental_light_coordinator,
        "resolve_actuator_driver",
        lambda *_args, **_kwargs: None,
    )
    freezer.move_to(datetime(2026, 1, 12, 13, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE))
    await controller.async_reconcile()
    assert hass.states.get(ENTITY).state == "on"
    assert controller.status()["lights"][0]["reason"] == (
        f"Could not switch {ENTITY} off: "
        f"{ENTITY} is not a supported Supplemental Light output."
    )


async def test_saves_against_missing_records_are_refused(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any
) -> None:
    """A vanished growspace, a vanished light and a missing cycle each refuse."""
    _, coordinator, growspace = tent
    with pytest.raises(GrowspaceNotFoundError):
        await SupplementalLightCoordinator(coordinator, "missing").async_save(
            None, None, False
        )
    with pytest.raises(GrowspaceNotFoundError):
        await SupplementalLightCoordinator(
            coordinator, "missing"
        ).async_save_external_schedule(None)
    async with await hass_ws_client(hass) as client:
        result = await _save(client, original_entity="switch.ghost")
        assert "no longer exists" in result["error"]["message"]
        growspace.environment_config.growlight_entities = []
        result = await _save(client)
        assert "main-light cycle is required" in result["error"]["message"]
    assert not growspace.supplemental_lights


async def test_keeping_an_existing_main_light_is_not_a_new_conflict(
    hass: HomeAssistant, tent: Any
) -> None:
    """Only outputs added by the patch are checked against other assignments."""
    _, coordinator, growspace = tent
    await async_commit_environment_patch(
        hass,
        coordinator,
        growspace,
        EnvironmentPatch(values={"growlight_entities": ["light.main", "light.extra"]}),
    )
    assert growspace.environment_config.growlight_entities == [
        "light.main",
        "light.extra",
    ]


def _own_control(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    """Register one of the integration's own switches, reported off."""
    entity_id = (
        er.async_get(hass)
        .async_get_or_create(
            "switch",
            DOMAIN,
            "tent_automation",
            config_entry=entry,
            suggested_object_id="tent_automation",
        )
        .entity_id
    )
    hass.states.async_set(entity_id, "off")
    return entity_id


async def test_the_integrations_own_switches_cannot_be_assigned(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any
) -> None:
    """Automation and irrigation-armed switches are controls, not outputs."""
    entry, _, growspace = tent
    control = _own_control(hass, entry)
    async with await hass_ws_client(hass) as client:
        result = await _save(client, control)
    assert "is a Growspace Manager control" in result["error"]["message"]
    assert not growspace.supplemental_lights


async def test_an_assigned_control_is_never_driven_but_can_be_retired(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """An assignment saved before the refusal holds, and stays removable."""
    entry, coordinator, growspace = tent
    control = _own_control(hass, entry)
    light = SupplementalLight.from_dict(
        {"entity_id": control, "enabled": True, "windows": WINDOWS}
    )
    growspace.supplemental_lights = [light]
    async with await hass_ws_client(hass) as client:
        controller = coordinator.services.growspaces.get_supplemental_light_controller(
            growspace.id
        )
        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        await controller.async_reconcile()
        assert hass.states.get(control).state == "off"
        assert "Growspace Manager control" in controller.status()["lights"][0]["reason"]
        # Retiring it never commands the control: a release is refused, and
        # only an explicit Release anyway drops the assignment.
        hass.states.async_set(control, "on")
        disabled = {**light.to_dict(), "enabled": False}
        for change in ({"light": disabled}, {}):
            result = await _command(
                client, "save_supplemental_light", original_entity=control, **change
            )
            assert (
                "Growspace Manager control"
                in (result["result"]["release_required"]["reason"])
            )
            assert growspace.supplemental_lights == [light]
        result = await _command(
            client,
            "save_supplemental_light",
            original_entity=control,
            light=disabled,
            release_anyway=True,
        )
        assert result["success"], result
        assert [item.to_dict() for item in growspace.supplemental_lights] == [disabled]
        result = await _command(
            client, "save_supplemental_light", original_entity=control
        )
        assert result["result"]["release_required"] is None
    assert hass.states.get(control).state == "on"
    assert not growspace.supplemental_lights


OVERNIGHT = {"lights_on_time": "20:00", "lights_off_time": "08:00"}
NIGHT_WINDOW = [
    {
        "start": {"anchor": "lights_on", "offset_minutes": 60},
        "end": {"anchor": "lights_off", "offset_minutes": -60},
    }
]


async def _externally_timed(
    hass: HomeAssistant, client: Any, coordinator: GrowspaceCoordinator, growspace: Any
) -> dict[str, Any]:
    """Hand the main light to its own timer and plan its cycle in Growlights."""
    await async_commit_environment_patch(
        hass,
        coordinator,
        growspace,
        EnvironmentPatch(values={"growlight_entities": []}),
    )
    return await _command(
        client, "save_external_main_light_schedule", schedule=OVERNIGHT
    )


async def test_external_schedule_drives_an_output_across_midnight(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Both anchors come from the planned times, and the cycle crosses midnight."""
    _, coordinator, growspace = tent
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 23, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        result = await _externally_timed(hass, client, coordinator, growspace)
        assert result["success"], result
        assert (await _save(client, light_patch={"windows": NIGHT_WINDOW}))["success"]
        assert hass.states.get(ENTITY).state == "on"

        status = (await _command(client, "get_supplemental_lights"))["result"]
        assert status["external_main_light_schedule"] == OVERNIGHT
        assert status["cycle"] == {"start_minute": 20 * 60, "duration_minutes": 12 * 60}
        assert not status["main_light_managed"]
        assert status["lights"][0]["window"] == {"start": "21:00", "end": "07:00"}
        assert status["lights"][0]["active"]

    controller = coordinator.services.growspaces.get_supplemental_light_controller(
        growspace.id
    )
    controller.unload()
    restored = Growspace.from_dict(growspace.to_dict())
    coordinator._data_repository.add_growspace(restored)
    freezer.move_to(datetime(2026, 1, 13, 6, 59, tzinfo=dt_util.DEFAULT_TIME_ZONE))
    await controller.async_setup()
    assert controller.status()["external_main_light_schedule"] == OVERNIGHT
    assert hass.states.get(ENTITY).state == "on"
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "off"


async def test_a_managed_main_light_supplies_the_anchors(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any
) -> None:
    """Planned times are kept but unused while Growspace Manager runs the light."""
    _, coordinator, growspace = tent
    async with await hass_ws_client(hass) as client:
        result = await _command(
            client, "save_external_main_light_schedule", schedule=OVERNIGHT
        )
        assert result["success"], result
        status = (await _command(client, "get_supplemental_lights"))["result"]
    assert status["external_main_light_schedule"] == OVERNIGHT
    assert status["cycle"] == {"start_minute": 6 * 60, "duration_minutes": 18 * 60}
    assert status["main_light_managed"]

    # An assigned main light Growspace Manager does not drive is externally timed.
    growspace.environment_config.growlight_config.enabled = False
    controller = coordinator.services.growspaces.get_supplemental_light_controller(
        growspace.id
    )
    status = controller.status()
    assert not status["main_light_managed"]
    assert status["cycle"] == {"start_minute": 20 * 60, "duration_minutes": 12 * 60}

    # A time only a hand-edited store could hold leaves no cycle, not a crash.
    growspace.external_main_light_schedule = ExternalMainLightSchedule(
        lights_on_time="8 am", lights_off_time="20:00"
    )
    assert controller.status()["cycle"] is None


async def test_a_schedule_change_reconciles_at_once_and_skips_inverted_windows(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A shorter planned cycle drops one window while the other keeps running."""
    _, coordinator, growspace = tent
    windows = [
        *NIGHT_WINDOW,
        {
            "start": {"anchor": "lights_on", "offset_minutes": 0},
            "end": {"anchor": "lights_on", "offset_minutes": 120},
        },
    ]
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 21, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        assert (await _externally_timed(hass, client, coordinator, growspace))[
            "success"
        ]
        assert (await _save(client, light_patch={"windows": windows}))["success"]
        assert hass.states.get(ENTITY).state == "on"

        # Lights-off at 22:00 leaves window 1 ending (21:00) as it starts.
        result = await _command(
            client,
            "save_external_main_light_schedule",
            schedule={"lights_on_time": "20:00", "lights_off_time": "22:00"},
        )
        assert result["success"], result
        status = (await _command(client, "get_supplemental_lights"))["result"]
        light = status["lights"][0]
        assert light["warnings"] == ["Window 1 must end after it starts."]
        assert light["window"] == {"start": "20:00", "end": "22:00"}
        assert light["active"]
        assert hass.states.get(ENTITY).state == "on"

        # Moving lights-on later puts the clock outside every window at once.
        result = await _command(
            client,
            "save_external_main_light_schedule",
            schedule={"lights_on_time": "22:00", "lights_off_time": "06:00"},
        )
        assert result["success"], result
        assert hass.states.get(ENTITY).state == "off"


async def test_external_schedule_edits_are_validated_and_can_be_cleared(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    hass_read_only_access_token: str,
) -> None:
    """Equal or malformed times and non-admins are refused; null clears the plan."""
    _, coordinator, growspace = tent
    async with await hass_ws_client(hass) as client:
        assert (await _externally_timed(hass, client, coordinator, growspace))[
            "success"
        ]
        result = await _command(
            client,
            "save_external_main_light_schedule",
            schedule={"lights_on_time": "08:00", "lights_off_time": "08:00"},
        )
        assert "must differ" in result["error"]["message"]
        result = await _command(
            client,
            "save_external_main_light_schedule",
            schedule={"lights_on_time": "8 am", "lights_off_time": "20:00"},
        )
        assert not result["success"]
        assert growspace.external_main_light_schedule.to_dict() == OVERNIGHT

        result = await _command(
            client, "save_external_main_light_schedule", schedule=None
        )
        assert result["success"], result
        status = (await _command(client, "get_supplemental_lights"))["result"]
        assert status["external_main_light_schedule"] is None
        assert status["cycle"] is None
        assert growspace.external_main_light_schedule is None

    async with await hass_ws_client(hass, hass_read_only_access_token) as client:
        result = await _command(
            client, "save_external_main_light_schedule", schedule=OVERNIGHT
        )
        assert "Only an administrator" in result["error"]["message"]
    assert growspace.external_main_light_schedule is None


async def test_a_failed_schedule_save_keeps_the_previous_plan(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any
) -> None:
    """Persistence failure leaves the in-memory plan as it was."""
    _, coordinator, growspace = tent
    async with await hass_ws_client(hass) as client:
        assert (await _externally_timed(hass, client, coordinator, growspace))[
            "success"
        ]
        coordinator.async_commit.side_effect = OSError("Cannot save")
        result = await _command(
            client,
            "save_external_main_light_schedule",
            schedule={"lights_on_time": "18:00", "lights_off_time": "06:00"},
        )
        assert not result["success"]
    assert growspace.external_main_light_schedule.to_dict() == OVERNIGHT
