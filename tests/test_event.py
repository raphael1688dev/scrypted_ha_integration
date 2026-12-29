"""Tests for scrypted event entities."""

import asyncio
from datetime import timedelta
import logging

import pytest
from pytest_homeassistant.common import async_fire_time_changed

from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from custom_components.scrypted.const import SIGNAL_CONNECTION, SIGNAL_NEW_DEVICE
from custom_components.scrypted.entity import DETECTION_CLASSES_RETRY_DELAY
from tests.conftest import setup_entry


async def test_object_detection_event(hass, fake_sdk):
    """Object detection event."""
    await setup_entry(hass)

    state = hass.states.get("event.porch_front_door_cam_object_detected")
    assert state is not None
    assert "person" in state.attributes["event_types"]

    fake_sdk.systemManager.fire_device_event(
        "cam1",
        "ObjectDetector",
        {
            "detections": [
                {"className": "person", "score": 0.92, "zones": ["porch"]},
            ],
            "timestamp": 1,
        },
    )
    await hass.async_block_till_done()

    state = hass.states.get("event.porch_front_door_cam_object_detected")
    assert state.attributes["event_type"] == "person"
    assert state.attributes["score"] == 0.92


async def test_unknown_detection_class_extends_event_types(hass, fake_sdk):
    """Unknown detection class extends event types."""
    await setup_entry(hass)
    fake_sdk.systemManager.fire_device_event(
        "cam1",
        "ObjectDetector",
        {"detections": [{"className": "raccoon", "score": 0.5}], "timestamp": 1},
    )
    await hass.async_block_till_done()
    state = hass.states.get("event.porch_front_door_cam_object_detected")
    assert state.attributes["event_type"] == "raccoon"


async def test_doorbell_press_event(hass, fake_sdk):
    """Doorbell press event."""
    await setup_entry(hass)

    state = hass.states.get("event.doorbell_doorbell")
    assert state is not None

    fake_sdk.systemManager.set_property("bell1", "binaryState", True)
    await hass.async_block_till_done()
    state = hass.states.get("event.doorbell_doorbell")
    assert state.attributes["event_type"] == "ring"

    # Releasing must not fire another event
    last_changed = state.last_changed
    fake_sdk.systemManager.set_property("bell1", "binaryState", False)
    await hass.async_block_till_done()
    assert hass.states.get("event.doorbell_doorbell").last_changed == last_changed


DETECTED = "event.porch_front_door_cam_object_detected"


def _answer_when_loaded(fake_sdk):
    """Have cam1 answer getObjectTypes only once the returned event is set."""
    loaded = asyncio.Event()

    async def _get_object_types():
        await loaded.wait()
        return {"classes": ["person"]}

    camera = fake_sdk.systemManager.getDeviceById("cam1")
    camera.getObjectTypes.side_effect = _get_object_types
    return loaded


async def _pass_time(hass, seconds):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    for _ in range(5):
        await asyncio.sleep(0)
    await hass.async_block_till_done()


async def test_object_types_are_asked_for_until_answered(hass, fake_sdk):
    """A camera whose detection plugin is still starting gets its entity later."""
    get_object_types = fake_sdk.systemManager.getDeviceById("cam1").getObjectTypes
    get_object_types.side_effect = RuntimeError("still starting")
    await setup_entry(hass)
    calls = get_object_types.await_count

    for wait in (30, 60, 120, 240, 480, 600, 600):
        await _pass_time(hass, wait - 5)
        assert get_object_types.await_count == calls
        await _pass_time(hass, wait + 1)
        assert get_object_types.await_count > calls
        calls = get_object_types.await_count
    assert hass.states.get(DETECTED) is None

    get_object_types.side_effect = None
    await _pass_time(hass, 601)
    state = hass.states.get(DETECTED)
    assert state.attributes["event_types"] == ["person", "car"]


async def test_detector_that_is_slow_to_answer_holds_nothing_up(hass, fake_sdk):
    """Every other entity is there at once, the camera's own included."""
    loaded = _answer_when_loaded(fake_sdk)
    await setup_entry(hass)
    assert hass.states.get("binary_sensor.porch_front_door_cam_motion").state == "off"
    assert hass.states.get("event.doorbell_doorbell") is not None
    assert hass.states.get("binary_sensor.doorbell_motion") is not None
    assert hass.states.get(DETECTED) is None

    # Its answer still counts, however late.
    get_object_types = fake_sdk.systemManager.getDeviceById("cam1").getObjectTypes
    calls = get_object_types.call_count
    await _pass_time(hass, 3600)
    loaded.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(DETECTED).attributes["event_types"] == ["person"]
    assert get_object_types.call_count == calls


async def test_changed_device_is_asked_at_once(hass, fake_sdk):
    """A change replaces the attempt that is waiting for its next turn."""
    get_object_types = fake_sdk.systemManager.getDeviceById("cam1").getObjectTypes
    get_object_types.side_effect = RuntimeError("still loading")
    await setup_entry(hass)
    interfaces = fake_sdk.systemManager.systemState["cam1"]["interfaces"]["value"]

    get_object_types.side_effect = None
    await fake_sdk.update_device("cam1", interfaces=[*interfaces, "Intercom"])
    await hass.async_block_till_done()
    assert hass.states.get(DETECTED) is not None
    calls = get_object_types.await_count
    await _pass_time(hass, DETECTION_CLASSES_RETRY_DELAY + 1)
    assert get_object_types.await_count == calls


async def test_reconnect_asks_what_is_still_unanswered(hass, fake_sdk, system_state):
    """A camera that could not answer is asked again as soon as scrypted is back."""
    system_state["bell1"]["interfaces"]["value"].append("ObjectDetector")
    cam1 = fake_sdk.systemManager.getDeviceById("cam1").getObjectTypes
    bell1 = fake_sdk.systemManager.getDeviceById("bell1").getObjectTypes
    cam1.side_effect = ConnectionError("connection closed")
    entry = await setup_entry(hass)
    calls = cam1.await_count, bell1.await_count
    assert all(calls)

    signal = SIGNAL_CONNECTION.format(entry.entry_id)
    async_dispatcher_send(hass, signal, False)
    await hass.async_block_till_done()
    assert (cam1.await_count, bell1.await_count) == calls
    cam1.side_effect = None
    async_dispatcher_send(hass, signal, True)
    await hass.async_block_till_done()
    assert hass.states.get(DETECTED) is not None
    assert bell1.await_count == calls[1]


@pytest.mark.parametrize("change", [{"interfaces": ["VideoCamera"]}, {}])
async def test_device_without_a_detector_is_not_asked_again(hass, fake_sdk, change):
    """The question ends when the camera loses its detector or is deleted."""
    get_object_types = fake_sdk.systemManager.getDeviceById("cam1").getObjectTypes
    get_object_types.side_effect = RuntimeError("still loading")
    await setup_entry(hass)
    calls = get_object_types.await_count

    await fake_sdk.update_device("cam1", **change)
    await _pass_time(hass, DETECTION_CLASSES_RETRY_DELAY + 1)
    await _pass_time(hass, 2 * DETECTION_CLASSES_RETRY_DELAY + 1)
    assert get_object_types.await_count == calls
    assert hass.states.get(DETECTED) is None


async def test_answer_for_a_device_deleted_meanwhile(hass, fake_sdk, caplog):
    """A device that is gone by the time its detector answers gets no entity."""
    loaded = _answer_when_loaded(fake_sdk)
    await setup_entry(hass)
    await fake_sdk.update_device("cam1")
    loaded.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(DETECTED) is None
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_answer_during_a_reload_does_not_block_the_new_entity(
    hass, fake_sdk, mock_connect_sdk, caplog
):
    """An answer that comes while the entry unloads must not add an entity.

    Home Assistant has taken the platform down by then, but not its unique
    IDs: the reloaded entry could not add the camera's entity any more.
    """
    loaded = _answer_when_loaded(fake_sdk)
    entry = await setup_entry(hass)

    close = mock_connect_sdk.transport.close

    async def _close():
        # The platforms are gone, the connection is not: both the answer and
        # the news of another device arrive.
        loaded.set()
        await fake_sdk.update_device(
            "bell2", name="Back", type="Doorbell", interfaces=["BinarySensor"]
        )
        for _ in range(5):
            await asyncio.sleep(0)
        await hass.async_block_till_done()
        mock_connect_sdk.transport.close = close
        await close()

    mock_connect_sdk.transport.close = _close
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert "does not generate unique IDs" not in caplog.text
    assert hass.states.get(DETECTED).state == "unknown"
    assert hass.states.get("event.back_doorbell").state == "unknown"


async def test_motion_only_detector_skips_entity(hass, fake_sdk):
    """Motion-only detectors are covered by the motion binary_sensor."""
    fake_sdk.systemManager.getDeviceById("cam1").getObjectTypes.return_value = {
        "classes": ["motion"]
    }
    await setup_entry(hass)
    assert hass.states.get("event.porch_front_door_cam_object_detected") is None


async def test_motion_class_excluded_from_event_types(hass, fake_sdk):
    """Motion is excluded and a class listed twice appears once."""
    fake_sdk.systemManager.getDeviceById("cam1").getObjectTypes.return_value = {
        "classes": ["motion", "person", "car", "person"]
    }
    await setup_entry(hass)
    state = hass.states.get("event.porch_front_door_cam_object_detected")
    assert state.attributes["event_types"] == ["person", "car"]


async def test_motion_detections_do_not_fire_events(hass, fake_sdk):
    """Motion detections do not fire events."""
    await setup_entry(hass)

    # scrypted's motion pipeline reports motion as a detection class; the
    # motion binary_sensor owns that signal, so the event entity ignores it.
    fake_sdk.systemManager.fire_device_event(
        "cam1",
        "ObjectDetector",
        {"detections": [{"className": "motion", "score": 1}], "timestamp": 1},
    )
    await hass.async_block_till_done()
    state = hass.states.get("event.porch_front_door_cam_object_detected")
    assert state.state == "unknown"
    assert "motion" not in state.attributes["event_types"]

    # mixed payloads only fire the classified objects
    fake_sdk.systemManager.fire_device_event(
        "cam1",
        "ObjectDetector",
        {
            "detections": [
                {"className": "motion", "score": 1},
                {"className": "person", "score": 0.9},
            ],
            "timestamp": 2,
        },
    )
    await hass.async_block_till_done()
    state = hass.states.get("event.porch_front_door_cam_object_detected")
    assert state.attributes["event_type"] == "person"
    assert "motion" not in state.attributes["event_types"]


async def test_detection_without_class_ignored(hass, fake_sdk):
    """Detection without class ignored."""
    await setup_entry(hass)
    fake_sdk.systemManager.fire_device_event(
        "cam1", "ObjectDetector", {"detections": [{"score": 1.0}], "timestamp": 1}
    )
    await hass.async_block_till_done()
    state = hass.states.get("event.porch_front_door_cam_object_detected")
    assert state.state == "unknown"


async def test_new_device_signal_unknown_id_ignored(hass, fake_sdk):
    """A new-device announcement for an id scrypted cannot resolve adds nothing."""
    entry = await setup_entry(hass)
    before = len(hass.states.async_all("event"))

    async_dispatcher_send(hass, SIGNAL_NEW_DEVICE.format(entry.entry_id), "ghost")
    await hass.async_block_till_done()

    assert len(hass.states.async_all("event")) == before


async def test_multiple_classes_each_fire_an_event(hass, fake_sdk):
    """Each class in one payload produces its own observable event."""
    await setup_entry(hass)
    entity_id = "event.porch_front_door_cam_object_detected"

    fired: list[str] = []

    @callback
    def _track(event):
        if event.data["entity_id"] != entity_id:
            return
        new_state = event.data.get("new_state")
        if new_state:
            fired.append(new_state.attributes["event_type"])

    hass.bus.async_listen("state_changed", _track)

    fake_sdk.systemManager.fire_device_event(
        "cam1",
        "ObjectDetector",
        {
            "detections": [
                {"className": "person", "score": 0.9},
                {"className": "car", "score": 0.8},
            ],
            "detectionId": "d1",
        },
    )
    await hass.async_block_till_done()

    assert fired == ["person", "car"]
    assert hass.states.get(entity_id).attributes["detection_id"] == "d1"
