"""Tests for scrypted fans."""

import pytest

from tests.conftest import setup_entry

TYPES = ["Camera", "Doorbell", "Fan"]


async def test_fan_discovered_with_speed_and_presets(hass, fake_sdk):
    """Fan discovered with speed and presets."""
    await setup_entry(hass, device_types=TYPES)
    state = hass.states.get("fan.attic_fan")
    assert state is not None
    assert state.state == "on"  # speed 2 of 4
    assert state.attributes["percentage"] == 50
    assert state.attributes["preset_modes"] == ["Manual", "Auto"]
    assert state.attributes["preset_mode"] == "Manual"


async def test_fan_commands(hass, fake_sdk):
    """Fan commands."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("fan1")

    await hass.services.async_call(
        "fan",
        "set_percentage",
        {"entity_id": "fan.attic_fan", "percentage": 75},
        blocking=True,
    )
    device.setFan.assert_awaited_with({"speed": 3})

    await hass.services.async_call(
        "fan", "turn_off", {"entity_id": "fan.attic_fan"}, blocking=True
    )
    device.setFan.assert_awaited_with({"speed": 0})

    # turn_on restores the last observed non-zero speed
    fake_sdk.systemManager.set_property(
        "fan1",
        "fan",
        {
            "speed": 0,
            "maxSpeed": 4,
            "mode": "Manual",
            "availableModes": ["Manual", "Auto"],
        },
    )
    await hass.async_block_till_done()
    await hass.services.async_call(
        "fan", "turn_on", {"entity_id": "fan.attic_fan"}, blocking=True
    )
    device.setFan.assert_awaited_with({"speed": 2})

    await hass.services.async_call(
        "fan",
        "set_preset_mode",
        {"entity_id": "fan.attic_fan", "preset_mode": "Auto"},
        blocking=True,
    )
    device.setFan.assert_awaited_with({"mode": "Auto"})


async def test_fan_turn_on_with_preset_mode(hass, fake_sdk):
    """turn_on with a preset_mode argument sets the mode without forcing a speed."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("fan1")

    await hass.services.async_call(
        "fan",
        "turn_on",
        {"entity_id": "fan.attic_fan", "preset_mode": "Auto"},
        blocking=True,
    )
    device.setFan.assert_awaited_with({"mode": "Auto"})


async def test_fan_turn_on_with_percentage(hass, fake_sdk):
    """turn_on with a percentage argument sets the speed directly."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("fan1")

    await hass.services.async_call(
        "fan",
        "turn_on",
        {"entity_id": "fan.attic_fan", "percentage": 25},
        blocking=True,
    )
    device.setFan.assert_awaited_with({"speed": 1})


async def test_fan_percentage_clamped_when_maxspeed_missing(hass, fake_sdk):
    """A pushed FanStatus missing maxSpeed (defaults to 1) must not exceed 100%."""
    await setup_entry(hass, device_types=TYPES)

    fake_sdk.systemManager.set_property("fan1", "fan", {"speed": 2})
    await hass.async_block_till_done()

    state = hass.states.get("fan.attic_fan")
    assert state is not None
    assert state.attributes["percentage"] == 100


async def test_fan_turn_on_remembers_speed_from_push_update(hass, fake_sdk):
    """A push update carrying a non-zero speed is remembered for turn_on."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("fan1")

    fake_sdk.systemManager.set_property(
        "fan1",
        "fan",
        {
            "speed": 3,
            "maxSpeed": 4,
            "mode": "Manual",
            "availableModes": ["Manual", "Auto"],
        },
    )
    await hass.async_block_till_done()

    await hass.services.async_call(
        "fan", "turn_off", {"entity_id": "fan.attic_fan"}, blocking=True
    )
    device.setFan.assert_awaited_with({"speed": 0})

    fake_sdk.systemManager.set_property(
        "fan1",
        "fan",
        {
            "speed": 0,
            "maxSpeed": 4,
            "mode": "Manual",
            "availableModes": ["Manual", "Auto"],
        },
    )
    await hass.async_block_till_done()

    await hass.services.async_call(
        "fan", "turn_on", {"entity_id": "fan.attic_fan"}, blocking=True
    )
    device.setFan.assert_awaited_with({"speed": 3})


async def test_fan_low_percentage_is_the_lowest_speed_not_off(hass, fake_sdk):
    """A percentage below one speed step rounds up instead of turning the fan off."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("fan1")
    assert hass.states.get("fan.attic_fan").attributes["percentage_step"] == 25

    await hass.services.async_call(
        "fan",
        "set_percentage",
        {"entity_id": "fan.attic_fan", "percentage": 10},
        blocking=True,
    )
    device.setFan.assert_awaited_with({"speed": 1})


@pytest.mark.parametrize("max_speed", [1, 3, 7, 100])
async def test_fan_keeps_its_speed_at_its_own_percentage(hass, fake_sdk, max_speed):
    """Setting a fan to the percentage it reports, as scenes do, changes nothing."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("fan1")
    entity = hass.data["entity_components"]["fan"].get_entity("fan.attic_fan")
    for speed in range(max_speed + 1):
        fake_sdk.systemManager.set_property(
            "fan1", "fan", {"speed": speed, "maxSpeed": max_speed}
        )
        await entity.async_set_percentage(entity.percentage)
        device.setFan.assert_awaited_with({"speed": speed})


async def test_fan_speeds_in_rotations_per_minute(hass, fake_sdk):
    """A step up is one percent for a fan with more speeds than that."""
    await setup_entry(hass, device_types=TYPES)
    device = fake_sdk.systemManager.getDeviceById("fan1")

    fake_sdk.systemManager.set_property("fan1", "fan", {"speed": 5, "maxSpeed": 1200})
    await hass.async_block_till_done()
    attributes = hass.states.get("fan.attic_fan").attributes
    assert attributes["percentage"] == 1  # not 0: the fan is running
    assert attributes["percentage_step"] == 1

    fake_sdk.systemManager.set_property("fan1", "fan", {"speed": 600, "maxSpeed": 1200})
    await hass.async_block_till_done()
    await hass.services.async_call(
        "fan", "increase_speed", {"entity_id": "fan.attic_fan"}, blocking=True
    )
    device.setFan.assert_awaited_with({"speed": 612})


@pytest.mark.parametrize(
    ("status", "state"),
    [
        ({"speed": 0, "maxSpeed": 4, "mode": "Auto"}, "off"),
        ({"speed": 1, "maxSpeed": 4, "mode": "Auto"}, "on"),
        ({"speed": 0, "maxSpeed": 4, "mode": "Auto", "active": True}, "on"),
        ({"speed": 1, "maxSpeed": 4, "mode": "Auto", "active": False}, "off"),
        ({"mode": "Auto"}, "unknown"),
    ],
)
async def test_fan_is_not_on_just_for_having_a_mode(hass, fake_sdk, status, state):
    """A fan's mode says nothing about whether it runs."""
    await setup_entry(hass, device_types=TYPES)
    fake_sdk.systemManager.set_property("fan1", "fan", status)
    await hass.async_block_till_done()
    assert hass.states.get("fan.attic_fan").state == state
