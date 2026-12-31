"""Tests for scrypted cameras (snapshot-only by design)."""

import asyncio
from unittest.mock import patch

import pytest

from homeassistant.components.camera import (
    CAMERA_IMAGE_TIMEOUT,
    DOMAIN as CAMERA_DOMAIN,
    CameraEntityFeature,
    CameraService,
    async_get_image,
    get_camera_from_entity_id,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send

from custom_components.scrypted.camera import (
    FRESH_PICTURE_TIMEOUT_MS,
    LIVE_PICTURE_TIMEOUT,
    PERIODIC_PICTURE,
)
from custom_components.scrypted.const import SIGNAL_CONNECTION
from tests.conftest import setup_entry


async def test_camera_created(hass, fake_sdk):
    """Camera created."""
    await setup_entry(hass)
    state = hass.states.get("camera.porch_front_door_cam")
    assert state is not None
    assert state.attributes["device_id"] == "cam1"


async def test_camera_snapshot(hass, fake_sdk):
    """Camera snapshot."""
    await setup_entry(hass)
    image = await async_get_image(hass, "camera.porch_front_door_cam")
    assert image.content == b"fake-jpeg"
    # Snapshot prefers takePicture when Camera interface present
    fake_sdk.systemManager.getDeviceById("cam1").takePicture.assert_awaited()


async def test_camera_snapshot_sized(hass, fake_sdk):
    """A sized request is resized by scrypted along a single axis.

    scrypted stretches to fit when given both width and height, so the hint
    must carry exactly one requested dimension to keep the aspect ratio.
    """
    await setup_entry(hass)
    take_picture = fake_sdk.systemManager.getDeviceById("cam1").takePicture

    await async_get_image(hass, "camera.porch_front_door_cam", width=640, height=360)
    assert take_picture.await_args.args[0]["picture"] == {"width": 640}

    await async_get_image(hass, "camera.porch_front_door_cam", height=360)
    assert take_picture.await_args.args[0]["picture"] == {"height": 360}


async def test_camera_has_no_stream_support(hass, fake_sdk):
    """Live streaming is intentionally unsupported; NVR cards handle live view."""
    await setup_entry(hass)
    cam = get_camera_from_entity_id(hass, "camera.porch_front_door_cam")
    assert not cam.supported_features & CameraEntityFeature.STREAM
    assert await cam.stream_source() is None
    assert cam._supports_native_async_webrtc is False


async def test_camera_edge_cases(hass, fake_sdk):
    """Camera edge cases."""
    await setup_entry(hass)
    cam = get_camera_from_entity_id(hass, "camera.porch_front_door_cam")
    bell = get_camera_from_entity_id(hass, "camera.doorbell")

    assert cam.is_recording is True
    assert bell.is_recording is False
    assert cam.motion_detection_enabled is True

    # snapshot falls back to getVideoStream without the Camera interface
    image = await bell.async_camera_image()
    assert image == b"fake-jpeg"
    fake_sdk.systemManager.getDeviceById("bell1").getVideoStream.assert_awaited()

    # snapshot failure -> None
    fake_sdk.mediaManager.convertMediaObjectToBuffer.side_effect = RuntimeError("x")
    assert await cam.async_camera_image() is None

    # device disappears -> everything degrades to None/False
    fake_sdk.systemManager.systemState.pop("cam1")
    assert cam.is_recording is False
    assert cam.motion_detection_enabled is False
    assert await cam.async_camera_image() is None


async def test_camera_updates_on_events(hass, fake_sdk):
    """Dispatcher signals push state writes through the base entity."""
    entry = await setup_entry(hass)
    assert hass.states.get("camera.porch_front_door_cam").state == "recording"

    # property update -> device-update signal -> new state written
    fake_sdk.systemManager.set_property("cam1", "recordingActive", False)
    await hass.async_block_till_done()
    assert hass.states.get("camera.porch_front_door_cam").state == "idle"

    # connection loss -> connection signal -> entity goes unavailable
    entry.runtime_data.client.connected = False
    async_dispatcher_send(hass, SIGNAL_CONNECTION.format(entry.entry_id), False)
    await hass.async_block_till_done()
    assert hass.states.get("camera.porch_front_door_cam").state == "unavailable"


async def test_snapshot_service_requests_a_fresh_frame(hass, fake_sdk, tmp_path):
    """camera.snapshot asks scrypted for an event capture, never a cached one."""
    await setup_entry(hass)
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    target = tmp_path / "snap.jpg"

    await hass.services.async_call(
        CAMERA_DOMAIN,
        CameraService.SNAPSHOT,
        {"entity_id": "camera.porch_front_door_cam", "filename": str(target)},
        blocking=True,
    )

    assert target.read_bytes() == b"fake-jpeg"
    fake_sdk.systemManager.getDeviceById("cam1").takePicture.assert_awaited_once_with(
        {"reason": "event", "timeout": FRESH_PICTURE_TIMEOUT_MS}
    )


async def test_thumbnail_keeps_cache_friendly_request(hass, fake_sdk):
    """A request with dimensions is a thumbnail refresh, where a recent image is fine.

    It is flagged periodic, so scrypted's snapshot plugin returns a recent
    cached capture after a short wait rather than holding the request until
    Home Assistant's own image timeout.
    """
    await setup_entry(hass)

    image = await async_get_image(
        hass, "camera.porch_front_door_cam", width=320, height=180
    )

    assert image.content == b"fake-jpeg"
    fake_sdk.systemManager.getDeviceById("cam1").takePicture.assert_awaited_once_with(
        {"picture": {"width": 320}, "reason": "periodic", "periodicRequest": True}
    )


async def test_live_view_goes_on_after_failures(hass, fake_sdk, hass_client, caplog):
    """Home Assistant's own live view shows recent pictures for as long as it is open.

    A picture that fails, as they all do without a connection to scrypted, or
    never comes holds it up until there is a new one instead of ending it.
    """
    await setup_entry(hass)
    pictures = ["first", "error", "error", "hang", "error", "second", "error"]
    asked_for = []

    async def take_picture(options):
        asked_for.append(options)
        picture = pictures.pop(0) if pictures else "third"
        if picture == "error":
            raise RuntimeError("camera busy")
        if picture == "hang":
            await asyncio.Event().wait()
        return picture.encode()

    device = fake_sdk.systemManager.getDeviceById("cam1")
    object.__setattr__(device, "takePicture", take_picture)
    fake_sdk.mediaManager.convertMediaObjectToBuffer.side_effect = lambda media, _: (
        bytearray(media)
    )
    http = await hass_client()
    with (
        patch("homeassistant.components.camera.MIN_STREAM_INTERVAL", 0.01),
        patch("custom_components.scrypted.camera.LIVE_PICTURE_TIMEOUT", 0.05),
    ):
        response = await http.get(
            "/api/camera_proxy_stream/camera.porch_front_door_cam?interval=0.01"
        )
        async with asyncio.timeout(5):
            for picture in (b"first", b"second", b"third"):
                await response.content.readuntil(picture)
        response.close()

    assert not pictures
    assert all(options == PERIODIC_PICTURE for options in asked_for)
    # Logged when the pictures start failing, not for each one that does.
    assert caplog.text.count("Failed to fetch a live view picture") == 2


@pytest.mark.parametrize("gone", ["entry", "device"])
async def test_live_view_ends_with_its_camera(hass, fake_sdk, hass_client, gone):
    """A view left open would show the last picture for ever."""
    entry = await setup_entry(hass)
    http = await hass_client()
    response = await http.get("/api/camera_proxy_stream/camera.porch_front_door_cam")
    async with asyncio.timeout(5):
        await response.content.readuntil(b"fake-jpeg")
        if gone == "entry":
            await hass.config_entries.async_unload(entry.entry_id)
        else:
            await fake_sdk.update_device("cam1")
        await response.content.read()


async def test_live_view_ends_without_a_picture(hass, fake_sdk, hass_client):
    """A camera that has not given any picture has nothing to show."""
    await setup_entry(hass)
    fake_sdk.systemManager.getDeviceById("cam1").takePicture.side_effect = RuntimeError
    http = await hass_client()
    response = await http.get("/api/camera_proxy_stream/camera.porch_front_door_cam")
    async with asyncio.timeout(5):
        assert await response.content.read() == b""


def test_fresh_picture_timeout_finishes_before_home_assistant_gives_up():
    """Scrypted's wait must end inside Home Assistant's own image timeout."""
    assert 0 < FRESH_PICTURE_TIMEOUT_MS < CAMERA_IMAGE_TIMEOUT * 1000


def test_live_view_has_time_for_a_slow_camera():
    """A camera that takes longer than a snapshot may still has a live view."""
    assert LIVE_PICTURE_TIMEOUT > 2 * CAMERA_IMAGE_TIMEOUT
