"""Tests for scrypted lights."""

import asyncio
import copy
import logging

import pytest

from homeassistant.helpers import entity_registry as er

from tests.conftest import setup_entry

TYPES = ["Camera", "Doorbell", "Light"]


async def test_light_discovered_with_modes_and_range(hass, fake_sdk):
    """Light discovered with modes and range."""
    await setup_entry(hass, device_types=TYPES)
    state = hass.states.get("light.desk_light")
    assert state is not None
    assert state.state == "off"
    assert sorted(state.attributes["supported_color_modes"]) == ["color_temp", "hs"]
    assert state.attributes["max_color_temp_kelvin"] == 6500
    assert state.attributes["min_color_temp_kelvin"] == 2000


async def test_light_state_attributes_when_on(hass, fake_sdk):
    """Light state attributes when on."""
    await setup_entry(hass, device_types=TYPES)
    fake_sdk.systemManager.set_property("light1", "on", True)
    await hass.async_block_till_done()
    state = hass.states.get("light.desk_light")
    assert state.state == "on"
    assert state.attributes["brightness"] == 128  # 50% -> 255 scale
    assert state.attributes["color_mode"] == "hs"  # hsv saturation 0.5 > 0
    assert state.attributes["hs_color"] == (120, 50.0)

    # desaturated -> reports color temp
    fake_sdk.systemManager.set_property("light1", "hsv", {"h": 0, "s": 0, "v": 1})
    await hass.async_block_till_done()
    state = hass.states.get("light.desk_light")
    assert state.attributes["color_mode"] == "color_temp"
    assert state.attributes["color_temp_kelvin"] == 3000

    # missing hsv -> hs_color is None and color_mode falls back to color_temp
    fake_sdk.systemManager.set_property("light1", "hsv", None)
    await hass.async_block_till_done()
    entity = hass.data["entity_components"]["light"].get_entity("light.desk_light")
    assert entity.hs_color is None
    state = hass.states.get("light.desk_light")
    assert state.attributes["color_mode"] == "color_temp"


async def test_light_commands(hass, fake_sdk):
    """Light commands."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("light1")

    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.desk_light", "brightness": 255, "hs_color": [240, 100]},
        blocking=True,
    )
    device.turnOn.assert_awaited_once()
    device.setBrightness.assert_awaited_once_with(100)
    device.setHsv.assert_awaited_once_with(240, 1.0, 1)

    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.desk_light", "color_temp_kelvin": 4000},
        blocking=True,
    )
    device.setColorTemperature.assert_awaited_once_with(4000)

    await hass.services.async_call(
        "light", "turn_off", {"entity_id": "light.desk_light"}, blocking=True
    )
    device.turnOff.assert_awaited_once()


async def test_onoff_only_light_and_kelvin_failure(hass, fake_sdk, system_state):
    """Onoff only light and kelvin failure."""
    system_state["light2"] = copy.deepcopy(system_state["light1"])
    system_state["light2"]["name"] = {"value": "Plain Bulb"}
    system_state["light2"]["interfaces"] = {"value": ["OnOff", "Online"]}
    fake_sdk.systemManager.getDeviceById(
        "light1"
    ).getTemperatureMaxK.side_effect = RuntimeError("nope")
    await setup_entry(hass, device_types=TYPES)

    plain = hass.states.get("light.plain_bulb")
    assert plain.attributes["supported_color_modes"] == ["onoff"]
    # kelvin fetch failure falls back to HA defaults without breaking setup
    desk = hass.states.get("light.desk_light")
    assert desk is not None


async def test_kelvin_range_holds_nothing_up(hass, fake_sdk):
    """A light is there with the default range before its plugin has answered."""
    answer = asyncio.Event()

    async def get_min():
        await answer.wait()
        return 2700

    device = fake_sdk.systemManager.getDeviceById("light1")
    object.__setattr__(device, "getTemperatureMinK", get_min)
    await setup_entry(hass, device_types=TYPES)
    state = hass.states.get("light.desk_light")
    assert state.state == "off"
    assert state.attributes["min_color_temp_kelvin"] == 2000

    answer.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    state = hass.states.get("light.desk_light")
    assert state.attributes["min_color_temp_kelvin"] == 2700
    assert state.attributes["max_color_temp_kelvin"] == 6500


@pytest.mark.parametrize("answer", [None, "warm"])
async def test_senseless_kelvin_range_is_ignored(hass, fake_sdk, caplog, answer):
    """Whatever the plugin answers, the light works with the default range."""
    device = fake_sdk.systemManager.getDeviceById("light1")
    device.getTemperatureMaxK.return_value = answer
    await setup_entry(hass, device_types=TYPES)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("light.desk_light").state == "off"
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_kelvin_range_of_a_removed_light(hass, fake_sdk, caplog):
    """An answer that comes after the light was removed is dropped."""
    answer = asyncio.Event()

    async def get_min():
        await answer.wait()
        return 2700

    device = fake_sdk.systemManager.getDeviceById("light1")
    object.__setattr__(device, "getTemperatureMinK", get_min)
    await setup_entry(hass, device_types=TYPES)
    er.async_get(hass).async_remove("light.desk_light")
    await hass.async_block_till_done()
    answer.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("light.desk_light") is None
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_lowest_brightness_does_not_turn_the_light_off(hass, fake_sdk):
    """Brightness 1 of 255 rounds to level 0, which scrypted takes for off."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("light1")
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.desk_light", "brightness": 1},
        blocking=True,
    )
    device.setBrightness.assert_awaited_once_with(1)


async def test_color_keeps_the_brightness(hass, fake_sdk):
    """A color is sent with the light's level: many plugins apply its value as that."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("light1")
    fake_sdk.systemManager.set_property("light1", "hsv", {"h": 0, "s": 1, "v": 1})

    async def turn_on(**data):
        await hass.services.async_call(
            "light", "turn_on", {"entity_id": "light.desk_light", **data}, blocking=True
        )

    # The level it is at.
    await turn_on(hs_color=[240, 100])
    device.setHsv.assert_awaited_with(240, 1.0, 0.5)
    # The level it gets with the color.
    await turn_on(hs_color=[240, 100], brightness=51)
    device.setBrightness.assert_awaited_with(20)
    device.setHsv.assert_awaited_with(240, 1.0, 0.2)
    # Without a level, the value of its last color.
    fake_sdk.systemManager.set_property("light1", "brightness", None)
    fake_sdk.systemManager.set_property("light1", "hsv", {"h": 0, "s": 1, "v": 0.7})
    await turn_on(hs_color=[240, 100])
    device.setHsv.assert_awaited_with(240, 1.0, 0.7)
    # The level it comes on at, which may be off its scale.
    device.turnOn.side_effect = lambda: fake_sdk.systemManager.set_property(
        "light1", "brightness", 30
    )
    await turn_on(hs_color=[240, 100])
    device.setHsv.assert_awaited_with(240, 1.0, 0.3)
    device.turnOn.side_effect = lambda: fake_sdk.systemManager.set_property(
        "light1", "brightness", 255
    )
    await turn_on(hs_color=[240, 100])
    device.setHsv.assert_awaited_with(240, 1.0, 1)


async def test_light_with_its_brightness_in_its_color(hass, fake_sdk, system_state):
    """A light that has a color but no brightness of its own is dimmed by its color."""
    system_state["light5"] = copy.deepcopy(system_state["light1"])
    system_state["light5"]["name"] = {"value": "Hsv Bulb"}
    system_state["light5"]["interfaces"] = {
        "value": ["OnOff", "ColorSettingHsv", "ColorSettingTemperature", "Online"]
    }
    system_state["light5"]["on"] = {"value": True}
    system_state["light5"]["hsv"] = {"value": {"h": 120, "s": 0.5, "v": 0.4}}
    del system_state["light5"]["brightness"]
    await setup_entry(hass, device_types=TYPES)
    assert hass.states.get("light.hsv_bulb").attributes["brightness"] == 102

    device = fake_sdk.systemManager.getDeviceById("light5")

    async def turn_on(**data):
        await hass.services.async_call(
            "light", "turn_on", {"entity_id": "light.hsv_bulb", **data}, blocking=True
        )

    await turn_on(brightness=204)
    device.setHsv.assert_awaited_with(120, 0.5, 0.8)
    await turn_on(brightness=204, hs_color=[240, 100])
    device.setHsv.assert_awaited_with(240, 1.0, 0.8)
    # A scene brings back a tone of white, which must be what the light ends with.
    commands = []
    device.setHsv.side_effect = lambda *args: commands.append(args)
    device.setColorTemperature.side_effect = commands.append
    await turn_on(brightness=204, color_temp_kelvin=3000)
    assert commands == [(0, 0, 0.8), 3000]
    # Its color is not known: white.
    fake_sdk.systemManager.set_property("light5", "hsv", None)
    await hass.async_block_till_done()
    assert hass.states.get("light.hsv_bulb").attributes["brightness"] is None
    await turn_on(brightness=204)
    device.setHsv.assert_awaited_with(0, 0, 0.8)
    device.setBrightness.assert_not_awaited()


async def test_rgb_light_color_mode_and_command(hass, fake_sdk, system_state):
    """Rgb light color mode and command."""
    system_state["light3"] = copy.deepcopy(system_state["light1"])
    system_state["light3"]["name"] = {"value": "Rgb Strip"}
    system_state["light3"]["interfaces"] = {
        "value": ["OnOff", "ColorSettingRgb", "Online"]
    }
    del system_state["light3"]["hsv"]
    system_state["light3"]["rgb"] = {"value": {"r": 255, "g": 0, "b": 0}}
    system_state["light3"]["on"] = {"value": True}
    await setup_entry(hass, device_types=TYPES)

    state = hass.states.get("light.rgb_strip")
    assert state is not None
    assert state.attributes["supported_color_modes"] == ["rgb"]
    assert state.attributes["color_mode"] == "rgb"
    assert state.attributes["rgb_color"] == (255, 0, 0)

    device = fake_sdk.systemManager.getDeviceById("light3")
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.rgb_strip", "rgb_color": [10, 20, 30]},
        blocking=True,
    )
    device.setRgb.assert_awaited_once_with(10, 20, 30)
    # Home Assistant offers a brightness for any light with a color. This one
    # has none, and would answer the command with an error.
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.rgb_strip", "brightness": 51},
        blocking=True,
    )
    device.setBrightness.assert_not_awaited()
    device.setHsv.assert_not_awaited()

    # missing rgb -> rgb_color attribute is None
    fake_sdk.systemManager.set_property("light3", "rgb", None)
    await hass.async_block_till_done()
    state = hass.states.get("light.rgb_strip")
    assert state.attributes["rgb_color"] is None


async def test_rgb_and_temp_light_color_mode(hass, fake_sdk, system_state):
    """A light with both ColorSettingRgb and ColorSettingTemperature (no Hsv)."""
    system_state["light4"] = copy.deepcopy(system_state["light1"])
    system_state["light4"]["name"] = {"value": "Rgb Temp Strip"}
    system_state["light4"]["interfaces"] = {
        "value": ["OnOff", "ColorSettingRgb", "ColorSettingTemperature", "Online"]
    }
    del system_state["light4"]["hsv"]
    system_state["light4"]["rgb"] = {"value": {"r": 255, "g": 0, "b": 0}}
    system_state["light4"]["colorTemperature"] = {"value": 3000}
    system_state["light4"]["on"] = {"value": True}
    await setup_entry(hass, device_types=TYPES)

    state = hass.states.get("light.rgb_temp_strip")
    assert state is not None
    assert sorted(state.attributes["supported_color_modes"]) == ["color_temp", "rgb"]
    assert state.attributes["color_mode"] == "rgb"

    fake_sdk.systemManager.set_property("light4", "rgb", {"r": 200, "g": 200, "b": 200})
    await hass.async_block_till_done()
    state = hass.states.get("light.rgb_temp_strip")
    assert state.attributes["color_mode"] == "color_temp"
