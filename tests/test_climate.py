"""Tests for scrypted thermostats."""

import pytest

from homeassistant.exceptions import ServiceNotSupported

from tests.conftest import setup_entry

TYPES = ["Camera", "Doorbell", "Thermostat"]


async def test_thermostat_discovered_with_state(hass, fake_sdk):
    """Thermostat discovered with state."""
    await setup_entry(hass, device_types=TYPES)
    state = hass.states.get("climate.hallway_thermostat")
    assert state is not None
    assert state.state == "heat"
    assert state.attributes["hvac_modes"] == ["off", "heat", "cool", "heat_cool"]
    assert state.attributes["hvac_action"] == "heating"
    assert state.attributes["temperature"] == 21
    assert state.attributes["current_temperature"] == 20
    assert state.attributes["current_humidity"] == 40


async def test_thermostat_range_setpoint(hass, fake_sdk):
    """Thermostat range setpoint."""
    fake_sdk.systemManager.systemState["thermo1"]["temperatureSetting"] = {
        "value": {
            "availableModes": ["Off", "HeatCool"],
            "mode": "HeatCool",
            "activeMode": "Cool",
            "setpoint": [19, 24],
        }
    }
    await setup_entry(hass, device_types=TYPES)
    state = hass.states.get("climate.hallway_thermostat")
    assert state.attributes["target_temp_low"] == 19
    assert state.attributes["target_temp_high"] == 24
    assert state.attributes["hvac_action"] == "cooling"


async def test_thermostat_mode_and_action_absent(hass, fake_sdk):
    """Thermostat reports unknown mode and no action when scrypted omits them."""
    fake_sdk.systemManager.systemState["thermo1"]["temperatureSetting"] = {
        "value": {"availableModes": ["Off", "Heat"], "setpoint": 21}
    }
    await setup_entry(hass, device_types=TYPES)
    state = hass.states.get("climate.hallway_thermostat")
    assert state.state == "unknown"
    assert state.attributes.get("hvac_action") is None


async def test_thermostat_commands(hass, fake_sdk):
    """Thermostat commands."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("thermo1")

    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.hallway_thermostat", "temperature": 22.5},
        blocking=True,
    )
    device.setTemperature.assert_awaited_with({"setpoint": 22.5})

    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": "climate.hallway_thermostat", "hvac_mode": "cool"},
        blocking=True,
    )
    device.setTemperature.assert_awaited_with({"mode": "Cool"})


async def test_thermostat_turn_off(hass, fake_sdk):
    """Thermostat turn off."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("thermo1")

    await hass.services.async_call(
        "climate",
        "turn_off",
        {"entity_id": "climate.hallway_thermostat"},
        blocking=True,
    )
    device.setTemperature.assert_awaited_with({"mode": "Off"})


@pytest.mark.parametrize(
    ("modes", "turned_on_in"),
    [
        (["Off", "Heat", "Cool", "HeatCool"], "HeatCool"),
        (["Off", "Auto", "Cool"], "Cool"),
        (["Off", "Auto"], "Auto"),
        # Nothing that Home Assistant would pick.
        (["Off", "Auto", "Dry"], None),
        ([], None),
    ],
)
async def test_thermostat_turn_on(hass, fake_sdk, modes, turned_on_in):
    """climate.turn_on works for a thermostat that has a mode to turn on in."""
    fake_sdk.systemManager.systemState["thermo1"]["temperatureSetting"] = {
        "value": {"availableModes": modes, "mode": "Off", "setpoint": 21}
    }
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("thermo1")
    turn_on = hass.services.async_call(
        "climate",
        "turn_on",
        {"entity_id": "climate.hallway_thermostat"},
        blocking=True,
    )
    if turned_on_in is None:
        with pytest.raises(ServiceNotSupported):
            await turn_on
        return
    await turn_on
    device.setTemperature.assert_awaited_once_with({"mode": turned_on_in})


async def test_thermostat_set_temperature_with_hvac_mode(hass, fake_sdk):
    """Thermostat set temperature with hvac mode."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("thermo1")

    entity = hass.data["entity_components"]["climate"].get_entity(
        "climate.hallway_thermostat"
    )
    await entity.async_set_temperature(temperature=23, hvac_mode="cool")
    device.setTemperature.assert_awaited_with({"setpoint": 23, "mode": "Cool"})

    device.setTemperature.reset_mock()
    await entity.async_set_temperature()
    device.setTemperature.assert_not_awaited()


async def test_thermostat_range_command(hass, fake_sdk):
    """Thermostat range command."""
    fake_sdk.systemManager.systemState["thermo1"]["temperatureSetting"] = {
        "value": {
            "availableModes": ["Off", "HeatCool"],
            "mode": "HeatCool",
            "setpoint": [19, 24],
        }
    }
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("thermo1")
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {
            "entity_id": "climate.hallway_thermostat",
            "target_temp_low": 18,
            "target_temp_high": 25,
        },
        blocking=True,
    )
    device.setTemperature.assert_awaited_with({"setpoint": [18, 25]})
