"""Exercise Supplemental Lights from the WebSocket editor to a HA output."""

from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta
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
from custom_components.growspace_manager.models import (
    ACInfinityGrowLight,
    GrowLightConfig,
    Growspace,
    Plant,
)
from custom_components.growspace_manager.models.supplemental_light import (
    ExternalMainLightSchedule,
    SupplementalLight,
)
from custom_components.growspace_manager.services.environment_patch_commit import (
    async_commit_environment_patch,
)
from custom_components.growspace_manager.services.safety import managed_outputs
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
                {**change["light"], "stage_requirement": None, "ac_infinity_port": None}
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
    assert not controller.status()["lights"][0]["in_window"]

    hass.states.async_set(ENTITY, "unavailable")
    assert reason() == "Output is unavailable."
    hass.states.async_remove(ENTITY)
    assert controller.status()["lights"][0]["state"] == "unavailable"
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


FLOWER_DAYS_7_21 = {"stage": "flower", "unit": "days", "min_age": 7, "max_age": 21}


def _plant(position: int, today: date, *stints: tuple[str, int]) -> Plant:
    """A Plant at column ``position`` whose stints began N days before ``today``."""
    starts = [
        (stage, (today - timedelta(days=ago)).isoformat()) for stage, ago in stints
    ]
    plant = Plant(
        plant_id=f"plant-{position}",
        growspace_id="tent",
        col=position,
        stage=stints[-1][0],
        stage_history=[
            {"stage": stage, "start": start, "end": end}
            for (stage, start), (_, end) in zip(
                starts, [*starts[1:], ("", None)], strict=True
            )
        ],
    )
    for stage, start in starts:
        setattr(plant, f"{stage}_start", start)
    return plant


def _flowering(position: int, today: date, day: int) -> Plant:
    return _plant(position, today, ("veg", day + 30), ("flower", day))


async def _publish(hass: HomeAssistant, coordinator: GrowspaceCoordinator) -> None:
    """Notify listeners the way every committed Plant move or transition does."""
    coordinator.async_update_listeners()
    await hass.async_block_till_done()


async def test_stage_requirement_gates_on_every_live_plant(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Moves, transitions and an emptied growspace each re-decide eligibility."""
    _, coordinator, growspace = tent
    today = date(2026, 1, 12)
    plants = [_flowering(1, today, 10), _flowering(2, today, 21)]
    coordinator.services.growspaces.get_growspace_plants.return_value = plants

    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))

        async def status() -> dict[str, Any]:
            result = await _command(client, "get_supplemental_lights")
            assert result["success"], result
            return result["result"]["lights"][0]

        saved = await _save(
            client,
            light_patch={
                "windows": WINDOWS[:1],
                "stage_requirement": {"stage": "flower", "min_age": 7, "max_age": 21},
            },
        )
        assert saved["success"], saved
        assert hass.states.get(ENTITY).state == "on"
        current = await status()
        assert current["light"]["stage_requirement"] == FLOWER_DAYS_7_21
        assert current["active"]
        assert current["reason"] is None

        # A younger Plant moves in: the active window ends at once.
        plants.append(_flowering(3, today, 6))
        await _publish(hass, coordinator)
        assert hass.states.get(ENTITY).state == "off"
        current = await status()
        assert not current["active"]
        # Held off inside its window, not waiting for the next one.
        assert current["in_window"]
        assert current["window"] == {"start": "07:00", "end": "09:00"}
        assert current["reason"] == (
            "Plant at row 1, col 3 is on flower day 6; "
            "this light requires flower days 7–21."
        )

        plants.pop()
        await _publish(hass, coordinator)
        assert hass.states.get(ENTITY).state == "on"

        # A Reveg re-enters veg and the stage no longer matches.
        plants[0] = _plant(1, today, ("veg", 50), ("flower", 10), ("veg", 0))
        await _publish(hass, coordinator)
        assert hass.states.get(ENTITY).state == "off"
        assert (await status())["reason"].startswith("Plant at row 1, col 1 is in veg;")

        plants.clear()
        await _publish(hass, coordinator)
        assert hass.states.get(ENTITY).state == "off"
        assert (await status())["reason"] == (
            "The growspace has no live plants; this light requires flower days 7–21."
        )


@pytest.mark.parametrize("external", [False, True], ids=["managed", "external"])
async def test_an_age_boundary_admits_the_light_at_local_midnight(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    freezer: FrozenDateTimeFactory,
    external: bool,
) -> None:
    """Week 2 begins on day 8, which arrives on the minute tick at midnight."""
    _, coordinator, growspace = tent
    growspace.light_cycle.lights_on_time = "20:00:00"
    overnight = [
        {
            "start": {"anchor": "lights_on", "offset_minutes": 180},
            "end": {"anchor": "lights_on", "offset_minutes": 300},
        }
    ]
    coordinator.services.growspaces.get_growspace_plants.return_value = [
        _flowering(1, date(2026, 1, 13), 8)
    ]
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 23, 59, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        if external:
            result = await _externally_timed(hass, client, coordinator, growspace)
            assert result["success"], result
        saved = await _save(
            client,
            light_patch={
                "windows": overnight,
                "stage_requirement": {"stage": "flower", "unit": "weeks", "min_age": 2},
            },
        )
        assert saved["success"], saved
    assert hass.states.get(ENTITY).state == "off"

    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "on"


async def test_startup_and_override_respect_the_stage_requirement(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Startup switches an ineligible light off; an override keeps it untouched."""
    _, coordinator, growspace = tent
    today = date(2026, 1, 12)
    plants = [_flowering(1, today, 10)]
    coordinator.services.growspaces.get_growspace_plants.return_value = plants
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        saved = await _save(
            client,
            light_patch={"windows": WINDOWS[:1], "stage_requirement": FLOWER_DAYS_7_21},
        )
        assert saved["success"], saved
    assert hass.states.get(ENTITY).state == "on"
    controller = coordinator.services.growspaces.get_supplemental_light_controller(
        growspace.id
    )

    # Restored from storage with a seedling in the tent: off on startup.
    controller.unload()
    coordinator._data_repository.add_growspace(Growspace.from_dict(growspace.to_dict()))
    plants.append(_plant(2, today, ("seedling", 2)))
    await controller.async_setup()
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "off"

    # While the grower holds the lights, eligibility never switches them.
    plants.pop()
    await coordinator.irrigation_safety.async_set_override(
        growspace.id, Subsystem.LIGHTS, timedelta(hours=1), None
    )
    await _publish(hass, coordinator)
    assert hass.states.get(ENTITY).state == "off"
    await coordinator.irrigation_safety.async_clear_override(
        growspace.id, Subsystem.LIGHTS, None
    )
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "on"


@pytest.mark.parametrize(
    ("requirement", "message"),
    [
        (
            {"stage": "flower", "min_age": 9, "max_age": 8},
            "minimum stage age must not exceed the maximum",
        ),
        ({"stage": "bloom"}, "stage"),
        ({"stage": "dry"}, "stage"),
        ({"stage": "flower", "min_age": -1}, "min_age"),
        ({"stage": "flower", "unit": "months"}, "unit"),
    ],
)
async def test_an_unsatisfiable_stage_requirement_is_refused(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    requirement: dict[str, Any],
    message: str,
) -> None:
    """Nothing is stored when the requirement could never be met."""
    _, _, growspace = tent
    async with await hass_ws_client(hass) as client:
        result = await _save(client, light_patch={"stage_requirement": requirement})
    assert not result["success"]
    assert message in result["error"]["message"]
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


# --- AC Infinity ports driven by direct commands (#962) ---------------------

PORT = "select.grow_box_port_3_active_mode"
POWER = "number.grow_box_port_3_on_power"
PORT_OUTPUT = {"power_entity": POWER, "on_level": 7}
# 07:00-08:00 and 10:00-11:00 against the fixture's 06:00 lights-on.
SPLIT_WINDOWS = [
    {
        "start": {"anchor": "lights_on", "offset_minutes": 60},
        "end": {"anchor": "lights_on", "offset_minutes": 120},
    },
    {
        "start": {"anchor": "lights_on", "offset_minutes": 240},
        "end": {"anchor": "lights_on", "offset_minutes": 300},
    },
]


@pytest.fixture
def port(hass: HomeAssistant) -> list[tuple[str, object]]:
    """Simulate one AC Infinity port and record every command it receives."""
    commands: list[tuple[str, object]] = []

    @callback
    def select_option(call: ServiceCall) -> None:
        commands.append((call.data["entity_id"], call.data["option"]))
        hass.states.async_set(call.data["entity_id"], call.data["option"])

    @callback
    def set_value(call: ServiceCall) -> None:
        commands.append((call.data["entity_id"], call.data["value"]))
        hass.states.async_set(call.data["entity_id"], str(call.data["value"]))

    hass.services.async_register("select", "select_option", select_option)
    hass.services.async_register("number", "set_value", set_value)
    hass.states.async_set(PORT, "Off")
    hass.states.async_set(POWER, "5")
    return commands


async def _save_port(client: Any, **change: Any) -> dict[str, Any]:
    light = {
        "entity_id": PORT,
        "enabled": True,
        "windows": WINDOWS,
        "ac_infinity_port": PORT_OUTPUT,
    }
    light.update(change.pop("light_patch", {}))
    return await _command(client, "save_supplemental_light", light=light, **change)


async def _at(hass: HomeAssistant, freezer: FrozenDateTimeFactory, hour: int) -> None:
    freezer.move_to(datetime(2026, 1, 12, hour, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _modes(commands: list[tuple[str, object]]) -> list[object]:
    return [value for entity, value in commands if entity == PORT]


async def test_a_port_runs_at_its_on_level_and_is_reported(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    port: list[tuple[str, object]],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Save the port controls, switch on at the saved level and off at the end."""
    _, coordinator, growspace = tent
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        result = await _save_port(client)
        assert result["success"], result
        assert hass.states.get(PORT).state == "On"
        assert hass.states.get(POWER).state == "7"
        status = (await _command(client, "get_supplemental_lights"))["result"][
            "lights"
        ][0]
    assert status["light"]["ac_infinity_port"] == PORT_OUTPUT
    assert status["state"] == "on"
    assert status["reported_level"] == 7
    assert status["active"]
    assert PORT in managed_outputs(growspace)
    restored = Growspace.from_dict(growspace.to_dict())
    assert restored.supplemental_lights[0].to_dict() == {
        "entity_id": PORT,
        "enabled": True,
        "windows": WINDOWS,
        "stage_requirement": None,
        "ac_infinity_port": PORT_OUTPUT,
    }

    await _at(hass, freezer, 12)
    assert hass.states.get(PORT).state == "Off"
    controller = coordinator.services.growspaces.get_supplemental_light_controller(
        growspace.id
    )
    status = controller.status()["lights"][0]
    assert (status["state"], status["reported_level"]) == ("off", 7)


async def test_a_port_follows_each_of_several_windows(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    port: list[tuple[str, object]],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Two separate windows switch the port on and off twice a cycle."""
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 6, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        assert (await _save_port(client, light_patch={"windows": SPLIT_WINDOWS}))[
            "success"
        ]
    assert not port
    states = []
    for hour in (7, 8, 9, 10, 11):
        await _at(hass, freezer, hour)
        states.append(hass.states.get(PORT).state)
    assert states == ["On", "Off", "Off", "On", "Off"]
    assert _modes(port) == ["On", "Off", "On", "Off"]
    assert [value for entity, value in port if entity == POWER] == [7, 7]


@pytest.mark.parametrize("outage", ["port", "home_assistant"])
async def test_an_outage_across_an_off_boundary_switches_off_on_reconnect(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    port: list[tuple[str, object]],
    freezer: FrozenDateTimeFactory,
    outage: str,
) -> None:
    """A port lost while on stays on past its window, then reconciles to off."""
    _, coordinator, growspace = tent
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 7, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        assert (await _save_port(client, light_patch={"windows": SPLIT_WINDOWS}))[
            "success"
        ]
    assert hass.states.get(PORT).state == "On"
    controller = coordinator.services.growspaces.get_supplemental_light_controller(
        growspace.id
    )
    sent = len(port)
    if outage == "port":
        hass.states.async_set(PORT, "unavailable")
        hass.states.async_set(POWER, "unavailable")
        await hass.async_block_till_done()
        await _at(hass, freezer, 8)
        assert len(port) == sent
        status = controller.status()["lights"][0]
        assert (status["state"], status["reported_level"]) == ("unavailable", None)
        assert status["reason"] == "Output is unavailable."
        freezer.move_to(datetime(2026, 1, 12, 8, 10, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        hass.states.async_set(PORT, "On")
        await hass.async_block_till_done()
    else:
        controller.unload()
        await _at(hass, freezer, 8)
        assert len(port) == sent
        freezer.move_to(datetime(2026, 1, 12, 8, 10, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        coordinator._data_repository.add_growspace(
            Growspace.from_dict(growspace.to_dict())
        )
        await controller.async_setup()
    assert hass.states.get(PORT).state == "Off"
    assert _modes(port) == ["On", "Off"]


async def test_a_port_moved_off_its_level_or_mode_is_restored(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    port: list[tuple[str, object]],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A changed level inside a window, or another mode outside one, is corrected."""
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        assert (await _save_port(client))["success"]
    hass.states.async_set(POWER, "3")
    await hass.async_block_till_done()
    assert hass.states.get(POWER).state == "7"

    freezer.move_to(datetime(2026, 1, 12, 12, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
    await hass.async_block_till_done()
    hass.states.async_set(PORT, "Schedule")
    await hass.async_block_till_done()
    assert hass.states.get(PORT).state == "Off"


async def test_a_port_shares_the_assignment_and_override_rules(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    port: list[tuple[str, object]],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Duplicates name the owner, and an override holds the port until it ends."""
    _, coordinator, growspace = tent
    other = Growspace(id="nursery", name="Nursery")
    other.environment_config.growlight_ac_infinity_devices = [
        ACInfinityGrowLight(
            mode_entity="select.nursery_port_active_mode",
            on_time_entity="time.nursery_on",
            off_time_entity="time.nursery_off",
            power_entity="number.nursery_power",
        )
    ]
    coordinator._data_repository.add_growspace(other)
    safety = coordinator.irrigation_safety
    async with await hass_ws_client(hass) as client:
        conflict = await _save_port(
            client, light_patch={"entity_id": "select.nursery_port_active_mode"}
        )
        assert "main light in Nursery" in conflict["error"]["message"]

        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        await safety.async_set_override(
            growspace.id, Subsystem.LIGHTS, timedelta(hours=1), None
        )
        assert (await _save_port(client))["success"]
        assert not port
        status = (await _command(client, "get_supplemental_lights"))["result"][
            "lights"
        ][0]
        assert "Lights Manual Override" in status["reason"]
        await safety.async_clear_override(growspace.id, Subsystem.LIGHTS, None)
        await hass.async_block_till_done()
        assert hass.states.get(PORT).state == "On"

        conflict = await _save_port(client)
        assert "supplemental light in Tent" in conflict["error"]["message"]
    with pytest.raises(EnvironmentPatchError, match="supplemental light in Tent"):
        await async_commit_environment_patch(
            hass,
            coordinator,
            other,
            EnvironmentPatch(
                values={
                    "growlight_ac_infinity_devices": [
                        ACInfinityGrowLight(
                            mode_entity=PORT,
                            on_time_entity="time.on",
                            off_time_entity="time.off",
                            power_entity=POWER,
                        )
                    ]
                }
            ),
        )


async def test_a_port_is_switched_off_before_release(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    port: list[tuple[str, object]],
    freezer: FrozenDateTimeFactory,
) -> None:
    """An unreachable port asks first; a reachable one is read back off."""
    _, _, growspace = tent
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        assert (await _save_port(client))["success"]
        hass.states.async_set(PORT, "unavailable")
        result = await _command(client, "save_supplemental_light", original_entity=PORT)
        assert "unavailable" in result["result"]["release_required"]["reason"]
        assert growspace.supplemental_lights

        hass.states.async_set(PORT, "On")
        result = await _command(client, "save_supplemental_light", original_entity=PORT)
        assert result["result"] == {"release_required": None}
    assert hass.states.get(PORT).state == "Off"
    assert not growspace.supplemental_lights


async def test_a_failed_port_command_is_reported(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    port: list[tuple[str, object]],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A port that refuses its command keeps the error on the status."""

    async def refuse(_call: ServiceCall) -> None:
        raise HomeAssistantError("cloud unreachable")

    hass.services.async_register("select", "select_option", refuse)
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        assert (await _save_port(client))["success"]
        status = (await _command(client, "get_supplemental_lights"))["result"][
            "lights"
        ][0]
    assert status["reason"] == f"Could not switch {PORT} on: cloud unreachable"


@pytest.mark.parametrize(
    ("light_patch", "message"),
    [
        ({"ac_infinity_port": None}, "needs its AC Infinity power control"),
        ({"entity_id": "switch.plug"}, "Only an AC Infinity Active Mode select"),
        ({"ac_infinity_port": {"power_entity": POWER, "on_level": 11}}, "at most 10"),
        (
            {"ac_infinity_port": {"power_entity": "switch.plug", "on_level": 5}},
            "power_entity",
        ),
    ],
)
async def test_an_incomplete_port_is_refused(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    port: list[tuple[str, object]],
    light_patch: dict[str, Any],
    message: str,
) -> None:
    """A port needs its power control and an on-level from 1 to 10."""
    _, _, growspace = tent
    async with await hass_ws_client(hass) as client:
        result = await _save_port(client, light_patch=light_patch)
    assert not result["success"]
    assert message in result["error"]["message"]
    assert not growspace.supplemental_lights


async def test_a_port_without_its_power_control_is_unavailable(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    port: list[tuple[str, object]],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A port whose level cannot be read is neither commanded nor blamed on a command."""
    _, coordinator, growspace = tent
    hass.states.async_set(POWER, "unavailable")
    async with await hass_ws_client(hass) as client:
        freezer.move_to(datetime(2026, 1, 12, 8, 30, tzinfo=dt_util.DEFAULT_TIME_ZONE))
        assert (await _save_port(client))["success"]
    assert not port
    controller = coordinator.services.growspaces.get_supplemental_light_controller(
        growspace.id
    )
    assert controller.status()["lights"][0]["reason"] == "Output is unavailable."

    hass.states.async_set(POWER, "5")
    await hass.async_block_till_done()
    assert (hass.states.get(PORT).state, hass.states.get(POWER).state) == ("On", "7")


# --- Windows outside the main-light cycle (#963) ---------------------------
# The managed cycle is 06:00-00:00 in veg and 06:00-18:00 in flower.


def _window(start: tuple[str, int], end: tuple[str, int]) -> dict[str, Any]:
    return {
        "start": {"anchor": start[0], "offset_minutes": start[1]},
        "end": {"anchor": end[0], "offset_minutes": end[1]},
    }


PRE_DAWN = _window(("lights_on", -60), ("lights_on", 30))
AFTER_OFF = _window(("lights_off", -30), ("lights_off", 60))


async def _allow(client: Any, allowed: bool = True) -> dict[str, Any]:
    return await _command(client, "save_supplemental_outside_cycle", allowed=allowed)


async def _status(client: Any) -> dict[str, Any]:
    result = await _command(client, "get_supplemental_lights")
    assert result["success"], result
    return result["result"]


async def _clock(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, hour: int, minute: int = 0
) -> None:
    freezer.move_to(
        datetime(2026, 1, 12, hour, minute, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    )
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_an_outside_window_needs_the_growspace_opt_in(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Refuse it before the opt-in, run it after, and stop it on opt-out."""
    _, _, growspace = tent
    async with await hass_ws_client(hass) as client:
        await _clock(hass, freezer, 5, 30)
        assert (await _status(client))["outside_cycle_allowed"] is False
        refused = await _save(client, light_patch={"windows": [PRE_DAWN]})
        assert "outside the planned main-light cycle" in refused["error"]["message"]

        assert (await _allow(client))["success"]
        assert Growspace.from_dict(
            growspace.to_dict()
        ).supplemental_outside_cycle_allowed
        assert (await _save(client, light_patch={"windows": [PRE_DAWN]}))["success"]
        assert hass.states.get(ENTITY).state == "on"

        assert (await _allow(client, False))["success"]
        assert hass.states.get(ENTITY).state == "off"
        status = await _status(client)
        assert status["outside_cycle_allowed"] is False
        assert status["lights"][0]["warnings"] == [
            "Window 1 is outside the planned main-light cycle."
        ]


@pytest.mark.parametrize(
    ("window", "resolved", "before", "inside", "last", "after"),
    [
        (
            PRE_DAWN,
            {"start": "05:00", "end": "06:30"},
            (4, 59),
            [(5, 0), (5, 59), (6, 0)],
            (6, 29),
            (6, 30),
        ),
        (
            AFTER_OFF,
            {"start": "17:30", "end": "19:00"},
            (17, 29),
            [(17, 30), (18, 0)],
            (18, 59),
            (19, 0),
        ),
    ],
)
async def test_an_outside_window_spans_its_main_light_transition(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    freezer: FrozenDateTimeFactory,
    window: dict[str, Any],
    resolved: dict[str, str],
    before: tuple[int, int],
    inside: list[tuple[int, int]],
    last: tuple[int, int],
    after: tuple[int, int],
) -> None:
    """One window runs across lights-on, and one ends after lights-off."""
    _, coordinator, growspace = tent
    growspace.environment_config.veg_day_hours = 12
    async with await hass_ws_client(hass) as client:
        await _clock(hass, freezer, *before)
        assert (await _allow(client))["success"]
        assert (await _save(client, light_patch={"windows": [window]}))["success"]
        status = (await _status(client))["lights"][0]
        assert hass.states.get(ENTITY).state == "off"
        assert status["window"] == resolved
        assert not status["active"]
        for moment in (*inside, last):
            await _clock(hass, freezer, *moment)
            assert hass.states.get(ENTITY).state == "on", moment
            status = (await _status(client))["lights"][0]
            assert status["window"] == resolved
        await _clock(hass, freezer, *after)
        assert hass.states.get(ENTITY).state == "off"


@pytest.mark.parametrize(
    ("window", "problem"),
    [
        (
            _window(("lights_on", -721), ("lights_on", 0)),
            "reaches into the previous main-light cycle",
        ),
        (
            _window(("lights_off", 0), ("lights_off", 721)),
            "reaches into the next main-light cycle",
        ),
        (
            _window(("lights_on", -720), ("lights_on", 721)),
            "must not be longer than a day",
        ),
    ],
)
async def test_an_outside_window_stays_within_the_adjoining_dark_period(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    window: dict[str, Any],
    problem: str,
) -> None:
    """The opt-in covers the night on either side of one main-light cycle."""
    _, _, growspace = tent
    growspace.environment_config.veg_day_hours = 12
    async with await hass_ws_client(hass) as client:
        assert (await _allow(client))["success"]
        refused = await _save(client, light_patch={"windows": [window]})
        assert problem in refused["error"]["message"]


async def test_windows_touching_across_two_cycles_run_as_one(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Tonight's after-off window hands over to tomorrow's pre-dawn one."""
    _, _, growspace = tent
    growspace.environment_config.veg_day_hours = 12
    windows = [
        _window(("lights_off", 600), ("lights_off", 660)),
        _window(("lights_on", -60), ("lights_on", 0)),
    ]
    async with await hass_ws_client(hass) as client:
        await _clock(hass, freezer, 4, 30)
        assert (await _allow(client))["success"]
        assert (await _save(client, light_patch={"windows": windows}))["success"]
        status = (await _status(client))["lights"][0]
        assert status["active"]
        assert status["window"] == {"start": "04:00", "end": "06:00"}


async def test_only_an_administrator_can_allow_outside_windows(
    hass: HomeAssistant,
    hass_ws_client: Any,
    hass_read_only_access_token: str,
    tent: Any,
) -> None:
    """The opt-in changes when lights run, so it needs the same right as a save."""
    _, _, growspace = tent
    async with await hass_ws_client(hass, hass_read_only_access_token) as client:
        assert "administrator" in (await _allow(client))["error"]["message"]
    assert not growspace.supplemental_outside_cycle_allowed


async def test_a_failed_opt_in_save_keeps_the_previous_choice(tent: Any) -> None:
    """Persistence failure leaves the growspace as it was."""
    _, coordinator, growspace = tent
    controller = coordinator.services.growspaces.get_supplemental_light_controller(
        growspace.id
    )
    coordinator.async_commit.side_effect = OSError("disk full")
    with pytest.raises(OSError, match="disk full"):
        await controller.async_save_outside_cycle(True)
    assert not growspace.supplemental_outside_cycle_allowed
    coordinator.async_commit.side_effect = None
    coordinator._data_repository.remove_growspace(growspace.id)
    with pytest.raises(GrowspaceNotFoundError):
        await controller.async_save_outside_cycle(True)


@pytest.mark.parametrize(
    ("hold", "authorized"),
    [
        (None, True),
        ("disabled", False),
        ("ineligible", False),
        ("override", False),
        ("not allowed", False),
        ("after the window", False),
    ],
)
async def test_the_authorized_interval_needs_every_condition(
    hass: HomeAssistant,
    hass_ws_client: Any,
    tent: Any,
    freezer: FrozenDateTimeFactory,
    hold: str | None,
    authorized: bool,
) -> None:
    """Only a light Growspace Manager may have on now excuses a lux reading."""
    _, coordinator, growspace = tent
    controller = coordinator.services.growspaces.get_supplemental_light_controller(
        growspace.id
    )
    patch: dict[str, Any] = {"windows": [PRE_DAWN]}
    if hold == "disabled":
        patch["enabled"] = False
    if hold == "ineligible":
        # No live Plant ever satisfies a Stage Requirement.
        patch["stage_requirement"] = {"stage": "flower"}
    async with await hass_ws_client(hass) as client:
        await _clock(hass, freezer, 5, 30)
        assert (await _allow(client))["success"]
        assert (await _save(client, light_patch=patch))["success"]
        if hold == "override":
            await coordinator.irrigation_safety.async_set_override(
                growspace.id, Subsystem.LIGHTS, timedelta(hours=1), None
            )
        if hold == "not allowed":
            assert (await _allow(client, False))["success"]
        if hold == "after the window":
            await _clock(hass, freezer, 6, 30)
    assert controller.in_authorized_window(dt_util.now()) is authorized


async def test_status_names_the_steering_lights_on_and_its_source(
    hass: HomeAssistant, hass_ws_client: Any, tent: Any
) -> None:
    """Growlights shows which lights-on crop steering follows, and why."""
    _, _, growspace = tent
    async with await hass_ws_client(hass) as client:
        assert (await _status(client))["steering_lights_on"] == {
            "time": "06:00",
            "source": "configured",
        }
        growspace.light_cycle.detected_lights_on_time = "05:12:00"
        assert (await _status(client))["steering_lights_on"] == {
            "time": "05:12",
            "source": "detected",
        }
        assert (await _allow(client))["success"]
        assert (await _status(client))["steering_lights_on"] == {
            "time": "06:00",
            "source": "planned",
        }
