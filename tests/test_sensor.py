"""Tests for the Scrypted sensor platform."""

from __future__ import annotations

from types import SimpleNamespace

from pytest_homeassistant.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.scrypted import ScryptedRuntimeData, sensor
from custom_components.scrypted.const import (
    CONF_AUTO_REGISTER_RESOURCES,
    CONF_DEVICE_TYPES,
    CONF_ENABLE_ENTITIES,
    CONF_SCRYPTED_NVR,
    DOMAIN,
)
from custom_components.scrypted.sensor import SENSORS, ScryptedSensor
from tests.conftest import setup_entry


async def test_no_token_sensor(hass):
    """The Scrypted token is never published as an entity."""
    entry = await setup_entry(hass)
    registry = er.async_get(hass)
    assert (
        registry.async_get_entity_id(
            "sensor", DOMAIN, sensor.token_sensor_unique_id(entry)
        )
        is None
    )
    assert not [state for state in hass.states.async_all() if state.state == "token"]


def _retired_token_sensor(hass) -> tuple[MockConfigEntry, str]:
    """Add an entry whose registry still holds the retired token sensor."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "host": "1.2.3.4",
            "username": "u",
            "password": "p",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: True,
            CONF_DEVICE_TYPES: ["Camera"],
        },
        minor_version=2,
    )
    entry.add_to_hass(hass)
    entity_id = (
        er.async_get(hass)
        .async_get_or_create(
            "sensor",
            DOMAIN,
            sensor.token_sensor_unique_id(entry),
            config_entry=entry,
        )
        .entity_id
    )
    return entry, entity_id


async def _set_up(hass, entry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_setup_removes_the_token_sensor_and_its_history(hass):
    """Setup purges the retired sensor's recorded token, then removes it."""
    entry, entity_id = _retired_token_sensor(hass)
    purged = []

    async def _purge(call: ServiceCall) -> None:
        purged.append(dict(call.data))

    hass.services.async_register("recorder", "purge_entities", _purge)

    await _set_up(hass, entry)

    assert purged == [{"entity_id": [entity_id], "keep_days": 0}]
    assert er.async_get(hass).async_get(entity_id) is None


async def test_setup_removes_the_token_sensor_without_a_recorder(hass):
    """Without the recorder there is no history to purge; the sensor still goes."""
    entry, entity_id = _retired_token_sensor(hass)

    await _set_up(hass, entry)

    assert er.async_get(hass).async_get(entity_id) is None


async def test_setup_removes_the_token_sensor_when_the_purge_fails(hass, caplog):
    """A failed purge is logged and does not keep the sensor or fail setup."""
    entry, entity_id = _retired_token_sensor(hass)

    async def _purge(call: ServiceCall) -> None:
        raise HomeAssistantError("database is busy")

    hass.services.async_register("recorder", "purge_entities", _purge)

    await _set_up(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert er.async_get(hass).async_get(entity_id) is None
    assert "Could not purge the recorded history" in caplog.text
    assert "database is busy" in caplog.text


async def test_device_sensors_created(hass, fake_sdk):
    """Test case for test_device_sensors_created."""
    await setup_entry(hass)

    temp = hass.states.get("sensor.basement_basement_leak_temperature")
    assert temp is not None
    assert temp.state == "21.5"
    assert temp.attributes["device_class"] == "temperature"

    battery = hass.states.get("sensor.porch_front_door_cam_battery")
    assert battery is not None
    assert battery.state == "80"


async def test_sensor_updates_on_event(hass, fake_sdk):
    """Test case for test_sensor_updates_on_event."""
    await setup_entry(hass)
    fake_sdk.systemManager.set_property("leak1", "temperature", 25.0)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.basement_basement_leak_temperature").state == "25.0"


def test_sensor_native_value_none(fake_sdk):
    """Test case for test_sensor_native_value_none."""
    client = SimpleNamespace(sdk=fake_sdk, connected=True)
    entry = MockConfigEntry(domain=DOMAIN)
    description = next(d for d in SENSORS if d.key == "temperature")
    entry.runtime_data = ScryptedRuntimeData(
        token="token", client=client, hub_device_id="hub"
    )
    entity = ScryptedSensor(client, entry, "leak1", description)
    fake_sdk.systemManager.systemState["leak1"].pop("temperature")
    assert entity.native_value is None
