"""Tests for discovery helpers."""

from dataclasses import dataclass
import logging
from types import SimpleNamespace

import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.const import CONF_HOST, STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar, device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity import Entity, EntityDescription

from custom_components import scrypted
from custom_components.scrypted import ScryptedRuntimeData, binary_sensor, event, light
from custom_components.scrypted.const import (
    DEFAULT_DEVICE_TYPES,
    DOMAIN,
    SIGNAL_NEW_DEVICE,
)
from custom_components.scrypted.entity import (
    ScryptedDeviceEntity,
    ScryptedEntityDescriptionMixin,
    async_setup_scrypted_platform,
    device_matches,
)
from tests.conftest import setup_entry, state


@dataclass(frozen=True, kw_only=True)
class MotionDescription(ScryptedEntityDescriptionMixin, EntityDescription):
    """Minimal description for exercising the base entity."""


MOTION_DESCRIPTION = MotionDescription(
    key="motion", interface="MotionSensor", state_property="motionDetected"
)


def make_client(fake_sdk, device_types=None, excluded_plugins=None):
    """Build a minimal client stand-in exposing the fake SDK and options."""
    options = {}
    if device_types is not None:
        options["device_types"] = device_types
    if excluded_plugins is not None:
        options["excluded_plugins"] = excluded_plugins
    return SimpleNamespace(sdk=fake_sdk, entry=SimpleNamespace(options=options))


def test_device_matches_interface(fake_sdk):
    """Device matches interface."""
    client = make_client(fake_sdk)
    assert device_matches(client, "cam1", "MotionSensor")
    assert not device_matches(client, "cam1", "FloodSensor")


def test_device_matches_without_sdk(fake_sdk):
    """Device matches is False when the client has no SDK connection."""
    client = make_client(fake_sdk)
    client.sdk = None
    assert device_matches(client, "cam1", "VideoCamera") is False


def test_device_matches_missing_device(fake_sdk):
    """Device matches missing device."""
    assert not device_matches(make_client(fake_sdk), "nope", "MotionSensor")


def test_default_allowlist_is_cameras_and_doorbells(fake_sdk):
    """Default allowlist is cameras and doorbells."""
    client = make_client(fake_sdk)
    # leak1 is type Sensor: excluded by default, included when selected
    assert not device_matches(client, "leak1", "FloodSensor")
    assert device_matches(
        make_client(fake_sdk, ["Camera", "Doorbell", "Sensor"]), "leak1", "FloodSensor"
    )
    # plugin1 is type API (plumbing, never offered in the selector)
    assert not device_matches(client, "plugin1", "Online")


def add_smart_sensor(fake_sdk):
    """Add an object detection plugin Smart Motion Sensor (type Sensor)."""
    fake_sdk.systemManager.systemState["smart1"] = state(
        name="Front Smart Motion Sensor",
        type="Sensor",
        info={},
        pluginId="@scrypted/objectdetector",
        interfaces=["Camera", "MotionSensor", "Settings", "Readme"],
        motionDetected=False,
    )


def test_smart_sensors_bypass_the_type_allowlist(fake_sdk):
    """Smart sensors exist only in scrypted, so they are exposed whatever types are selected."""
    add_smart_sensor(fake_sdk)
    assert device_matches(make_client(fake_sdk), "smart1", "MotionSensor")
    assert device_matches(make_client(fake_sdk, []), "smart1", "MotionSensor")


def test_object_detector_plumbing_stays_hidden(fake_sdk):
    """The plugin's own Internal devices (frame generators etc.) are not smart sensors."""
    fake_sdk.systemManager.systemState["ffmpeg1"] = state(
        name="FFmpeg Frame Generator",
        type="Internal",
        info={},
        pluginId="@scrypted/objectdetector",
        interfaces=["VideoFrameGenerator"],
    )
    assert not device_matches(make_client(fake_sdk), "ffmpeg1", "VideoFrameGenerator")


async def test_smart_motion_sensor_gets_a_motion_entity(hass, fake_sdk):
    """With default options a Smart Motion Sensor becomes a motion binary sensor."""
    add_smart_sensor(fake_sdk)
    await setup_entry(hass, device_types=DEFAULT_DEVICE_TYPES)
    state_ = hass.states.get("binary_sensor.front_smart_motion_sensor_motion")
    assert state_ is not None
    assert state_.state == "off"


def test_excluded_plugins_hide_their_devices(fake_sdk):
    """An excluded plugin's devices are hidden even when their type is selected."""
    for device_id, plugin_id in (
        ("ring1", "@scrypted/ring"),
        ("unifi1", "@scrypted/unifi-protect"),
    ):
        fake_sdk.systemManager.systemState[device_id] = state(
            name=device_id,
            type="Sensor",
            info={},
            pluginId=plugin_id,
            interfaces=["FloodSensor"],
            flooded=False,
        )
    client = make_client(
        fake_sdk,
        device_types=["Camera", "Doorbell", "Sensor"],
        excluded_plugins=["@scrypted/ring"],
    )
    assert not device_matches(client, "ring1", "FloodSensor")
    assert device_matches(client, "unifi1", "FloodSensor")


def test_excluding_object_detector_opts_out_of_smart_sensors(fake_sdk):
    """Plugin exclusion wins over the smart sensor exception."""
    add_smart_sensor(fake_sdk)
    client = make_client(fake_sdk, excluded_plugins=["@scrypted/objectdetector"])
    assert not device_matches(client, "smart1", "MotionSensor")


def test_entity_handles_missing_device_and_values(fake_sdk):
    """Entities degrade gracefully when state or devices disappear."""
    client = SimpleNamespace(sdk=fake_sdk, connected=True)
    entry = MockConfigEntry(domain=DOMAIN)
    entry.runtime_data = ScryptedRuntimeData(
        token="token", client=client, hub_device_id="hub"
    )
    entity = ScryptedDeviceEntity(client, entry, "cam1", MOTION_DESCRIPTION)

    # missing property value -> unknown
    fake_sdk.systemManager.systemState["cam1"].pop("motionDetected")
    assert entity.raw_value is None

    # device reports offline via the Online interface -> unavailable
    fake_sdk.systemManager.set_property("cam1", "online", False)
    assert entity.available is False
    fake_sdk.systemManager.set_property("cam1", "online", True)
    assert entity.available is True

    # device disappears -> no value, unavailable
    fake_sdk.systemManager.systemState.pop("cam1")
    assert entity.raw_value is None
    assert entity.available is False

    # client disconnected -> unavailable
    client.connected = False
    assert entity.available is False

    # no sdk -> no device
    client.sdk = None
    assert entity.device is None


async def test_ha_imported_devices_are_excluded(hass, fake_sdk):
    """Devices provided by @scrypted/homeassistant never round-trip into HA."""
    await setup_entry(hass)
    # haimport1 has VideoCamera + allowlisted type, but must produce nothing
    assert not [
        s for s in hass.states.async_all() if "imported_ha_light" in s.entity_id
    ]


async def test_setup_scrypted_platform_dedups_and_discovers_new(hass, fake_sdk):
    """Setup scrypted platform dedups and discovers new."""
    entry = await setup_entry(hass)
    added: list = []
    calls: list[str] = []

    def fake_entity(unique_id):
        entity = Entity()
        entity._attr_unique_id = unique_id
        return entity

    def discover(device_id):
        calls.append(device_id)
        return [fake_entity("same-uid")]

    def detections(device_id, classes):
        return [fake_entity(f"{device_id}_{name}") for name in classes]

    await async_setup_scrypted_platform(hass, entry, added.extend, discover, detections)
    assert calls  # swept existing devices
    # duplicates suppressed across devices; only cam1 has a detector
    expected = ["same-uid", "cam1_person", "cam1_car"]
    assert sorted(e.unique_id for e in added) == sorted(expected)

    calls.clear()
    async_dispatcher_send(hass, SIGNAL_NEW_DEVICE.format(entry.entry_id), "cam1")
    await hass.async_block_till_done()
    assert calls == ["cam1"]
    assert len(added) == len(expected)  # same uids still suppressed


async def test_device_deleted_while_hidden_comes_back(hass, fake_sdk):
    """Home Assistant can delete a device that scrypted no longer exposes for now."""
    entry = await setup_entry(hass)
    device_registry = dr.async_get(hass)
    camera = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_cam1"), entry.entry_id
    )
    await fake_sdk.update_device("cam1", type="Unknown")
    device_registry.async_remove_device(camera.id)
    await hass.async_block_till_done()
    assert hass.states.get("camera.porch_front_door_cam") is None

    await fake_sdk.update_device("cam1", type="Camera")
    await hass.async_block_till_done()
    assert hass.states.get("camera.porch_front_door_cam") is not None
    assert hass.states.get("event.porch_front_door_cam_object_detected") is not None


async def test_setup_scrypted_platform_no_client(hass):
    """Setup scrypted platform no client."""
    entry = SimpleNamespace(runtime_data=SimpleNamespace(client=None))
    await async_setup_scrypted_platform(hass, entry, lambda _: None, lambda d: [])
    # no exception is the assertion


async def test_device_command_wraps_errors(hass, fake_sdk):
    """Device command wraps errors."""
    entry = await setup_entry(hass)
    client = entry.runtime_data.client
    entity = ScryptedDeviceEntity(client, entry, "cam1", MOTION_DESCRIPTION)
    entity.entity_id = "camera.test"
    fake_sdk.systemManager.getDeviceById("cam1").takePicture.side_effect = RuntimeError(
        "boom"
    )
    with pytest.raises(HomeAssistantError, match="takePicture"):
        await entity._async_device_command("takePicture")

    client.sdk = None  # device gone -> HomeAssistantError, not AttributeError
    with pytest.raises(HomeAssistantError, match="unavailable"):
        await entity._async_device_command("takePicture")
    client.sdk = fake_sdk

    # a HomeAssistantError raised by the device method itself propagates
    # unwrapped, rather than being re-wrapped with a duplicated message.
    fake_sdk.systemManager.getDeviceById(
        "cam1"
    ).takePicture.side_effect = HomeAssistantError("already user-friendly")
    with pytest.raises(HomeAssistantError, match="already user-friendly"):
        await entity._async_device_command("takePicture")


async def test_new_device_while_disconnected_does_not_raise(hass, fake_sdk):
    """A new-device signal arriving after the SDK dropped is ignored quietly."""
    entry = await setup_entry(
        hass,
        device_types=[
            "Camera",
            "Doorbell",
            "Sensor",
            "Thermostat",
            "Vacuum",
            "Fan",
            "Light",
            "Garage",
            "Lock",
            "Switch",
            "Outlet",
        ],
    )
    before = len(hass.states.async_all())

    # Every platform's discovery runs on this signal; none may touch the
    # dropped SDK.
    entry.runtime_data.client.sdk = None
    async_dispatcher_send(hass, SIGNAL_NEW_DEVICE.format(entry.entry_id), "thermo1")
    await hass.async_block_till_done()

    assert len(hass.states.async_all()) == before


async def test_remove_device_without_runtime_data(hass, fake_sdk):
    """Device removal works while the entry is not loaded."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "example"})
    entry.add_to_hass(hass)
    device_entry = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{entry.entry_id}_ghost")},
    )
    # Entry never set up, so HA never assigned runtime_data.
    assert not hasattr(entry, "runtime_data")
    assert await scrypted.async_remove_config_entry_device(hass, entry, device_entry)


async def test_device_entities_are_grouped_under_the_hub(hass, fake_sdk):
    """Each scrypted device links to the hub device representing the server."""
    entry = await setup_entry(hass)
    registry = dr.async_get(hass)

    hub = registry.async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    cam = registry.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_cam1"), entry.entry_id
    )

    assert hub is not None and cam is not None
    assert entry.runtime_data.hub_device_id == hub.id
    assert cam.via_device_id == hub.id


async def test_setup_does_not_use_deprecated_via_device(hass, fake_sdk, caplog):
    """Regression for #63: link devices by registry id, not identifier tuple."""
    await setup_entry(hass)

    assert "deprecated `via_device`" not in caplog.text


def test_entity_id_change_hook_is_declared_beside_every_add_hook():
    """Classes overriding async_added_to_hass carry async_entity_id_changed too.

    Home Assistant removes and re-adds an entity on an entity_id change unless
    the class that overrides async_added_to_hass (or a subclass) defines it.
    """
    classes = (
        ScryptedDeviceEntity,
        binary_sensor.ScryptedObjectDetectedSensor,
        event.ScryptedObjectDetectionEvent,
        light.ScryptedLight,
    )
    for cls in classes:
        assert "async_added_to_hass" in cls.__dict__
        assert "async_entity_id_changed" in cls.__dict__
    assert (
        ScryptedDeviceEntity.async_entity_id_changed(SimpleNamespace(), "old.id")
        is None
    )


async def test_numeric_device_details_are_registered_as_text(hass, system_state):
    """The registry refuses a device with a number for a text field.

    The ONVIF plugin turns "5.4" and "2032" into numbers; koush/ha_scrypted#73
    was about the serial number.
    """
    system_state["cam1"]["info"]["value"] = {
        "manufacturer": 360,
        "model": 2032,
        "firmware": 5.4,
        "serialNumber": 123456,
    }
    system_state["cam1"]["name"]["value"] = 101
    system_state["cam1"]["room"]["value"] = 5
    entry = await setup_entry(hass)

    cam = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_cam1"), entry.entry_id
    )
    assert cam is not None
    assert (cam.manufacturer, cam.model) == ("360", "2032")
    assert (cam.sw_version, cam.serial_number) == ("5.4", "123456")
    assert cam.name == "101"
    assert ar.async_get(hass).async_get_area(cam.area_id).name == "5"
    assert hass.states.get("camera.5_101") is not None


@pytest.mark.parametrize(
    ("info", "version"),
    [
        ({"version": "1.0"}, "1.0"),
        # Reolink and UniFi put the hardware revision in "version".
        ({"version": "IPC_523128M8MP", "firmware": "v3.1.0"}, "v3.1.0"),
        ({"version": "", "firmware": ""}, None),
        ({}, None),
    ],
)
async def test_software_version_is_the_firmware(hass, system_state, info, version):
    """The device page shows the firmware when the plugin reports one."""
    system_state["cam1"]["info"]["value"] = info
    entry = await setup_entry(hass)
    cam = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_cam1"), entry.entry_id
    )
    assert cam.sw_version == version


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("http://192.0.2.5:8080/admin", "http://192.0.2.5:8080/admin"),
        ("https://cam.example", "https://cam.example"),
        ("192.0.2.5", None),
        ("192.0.2.5:8080", None),
        ("http://", None),
        ("http://[", None),
        ("rtsp://192.0.2.5", None),
        ("", None),
        (8080, None),
        (None, None),
    ],
)
async def test_incomplete_management_address_is_left_out(
    hass, system_state, address, expected
):
    """An address the registry refuses would cost the device its entities."""
    system_state["cam1"]["info"]["value"]["managementUrl"] = address
    entry = await setup_entry(hass)
    cam = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_cam1"), entry.entry_id
    )
    assert cam is not None
    assert cam.configuration_url == expected
    assert hass.states.get("camera.porch_front_door_cam") is not None


async def test_deleted_devices_become_unavailable(hass, fake_sdk, caplog):
    """Deleting a device in scrypted shows at once, on every kind of entity."""
    await setup_entry(
        hass,
        device_types=[
            device["type"]["value"]
            for device in fake_sdk.systemManager.systemState.values()
        ],
    )
    entities = hass.states.async_all()
    # The restart button is disabled by default.
    assert {s.domain for s in entities} == set(scrypted.PLATFORMS) - {"button"}
    assert not [s for s in entities if s.state == STATE_UNAVAILABLE]

    for device_id in list(fake_sdk.systemManager.systemState):
        await fake_sdk.update_device(device_id)
    await hass.async_block_till_done()
    assert {state_.state for state_ in hass.states.async_all()} == {STATE_UNAVAILABLE}
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
