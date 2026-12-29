"""Camera entities for Scrypted video devices.

Camera entities are snapshot-only by design. Live video on a dashboard comes
from the bundled scrypted-camera-card (see card.py), which needs no NVR
subscription, or from the scrypted NVR cards.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiohttp import web
from scrypted_sdk import ScryptedInterface

from homeassistant.components.camera import (
    CAMERA_IMAGE_TIMEOUT,
    Camera,
    async_get_still_stream,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import ScryptedDeviceEntity, async_setup_scrypted_platform, device_matches
from .hub import ScryptedClient

_LOGGER = logging.getLogger(__name__)

# A real EntityDescription so Entity internals (entity_registry_enabled_default,
# icon resolution, etc.) behave; cameras are not table-driven.
CAMERA_DESCRIPTION = EntityDescription(key="camera", name=None)

# How long scrypted may spend capturing a fresh frame. It must finish inside
# Home Assistant's own image timeout, with room left for the RPC round trip and
# the JPEG conversion; if both sides waited the full timeout they would race.
FRESH_PICTURE_TIMEOUT_MS = (CAMERA_IMAGE_TIMEOUT - 2) * 1000

# For when a recent picture will do: scrypted's snapshot plugin then shares one
# capture for a few seconds, accepts one up to 20s old and waits at most 3s for
# a new one, instead of up to 10s, which would race Home Assistant's timeout.
PERIODIC_PICTURE = {"reason": "periodic", "periodicRequest": True}

# How long the live view waits for a picture before it asks anew. Longer than
# for a snapshot, as the view has the last picture to show meanwhile: a camera
# without the snapshot plugin, or one that only has video, can need more.
LIVE_PICTURE_TIMEOUT = 60


# State is pushed by scrypted and commands are independent RPC calls.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up scrypted cameras."""
    client = config_entry.runtime_data.client

    def _discover(device_id: str) -> list[ScryptedCamera]:
        if not device_matches(client, device_id, ScryptedInterface.VideoCamera.value):
            return []
        return [ScryptedCamera(client, config_entry, device_id, CAMERA_DESCRIPTION)]

    await async_setup_scrypted_platform(
        hass, config_entry, async_add_entities, _discover
    )


def _picture_size_hint(width: int | None, height: int | None) -> dict[str, int] | None:
    """Return the takePicture size hint for an HA image request.

    Returns None when HA asked for no size (a full-resolution capture).
    HA passes width/height as a best-effort minimum and downscales whatever
    comes back while preserving aspect ratio. scrypted stretches the image to
    fit when given both dimensions, so the hint must name at most one.
    """
    # Width is what dashboard cards size by. Low-resolution cameras can come
    # back slightly larger than native after re-encoding; skipping the hint
    # would need the native size, which only an unsized snapshot reveals.
    if width is not None:
        return {"width": width}
    if height is not None:
        return {"height": height}
    return None


class ScryptedCamera(ScryptedDeviceEntity, Camera):
    """A scrypted VideoCamera device, exposed snapshot-only."""

    _attr_name = None

    def __init__(
        self,
        client: ScryptedClient,
        entry: ConfigEntry,
        device_id: str,
        description: EntityDescription,
    ) -> None:
        """Initialize the camera entity."""
        Camera.__init__(self)
        ScryptedDeviceEntity.__init__(self, client, entry, device_id, description)
        # Exposed so users can cross-reference entities with scrypted NVR cards.
        self._attr_extra_state_attributes = {"device_id": device_id}

    @property
    def is_recording(self) -> bool:
        """Return True when the device reports an active recording."""
        device = self.device
        if device is None:
            return False
        if ScryptedInterface.VideoRecorder.value in (device.interfaces or []):
            return bool(device.recordingActive)
        return False

    @property
    def motion_detection_enabled(self) -> bool:
        """Return True when the device exposes a motion sensor."""
        device = self.device
        return bool(
            device and ScryptedInterface.MotionSensor.value in (device.interfaces or [])
        )

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a snapshot.

        Home Assistant passes dimensions for thumbnail refreshes, where a
        recent image is fine. They also carry a size hint so scrypted returns a
        thumbnail rather than the full frame. A request without dimensions,
        such as the camera.snapshot service, wants the frame as of now, so it
        asks for an event capture: never shared, never served from cache.
        """
        hint = _picture_size_hint(width, height)
        if hint is None:
            options = {"reason": "event", "timeout": FRESH_PICTURE_TIMEOUT_MS}
        else:
            # Resizing in scrypted also re-encodes, which drops the malformed
            # COM segments some camera firmware (Dahua/Amcrest) writes; HA's
            # turbojpeg downscale logs those as corrupt.
            options = {"picture": hint, **PERIODIC_PICTURE}
        try:
            return await self._async_take_picture(options)
        except Exception:  # noqa: BLE001 - snapshot failures must not blow up HA
            _LOGGER.exception("Failed to fetch snapshot for %s", self.entity_id)
            return None

    async def handle_async_still_stream(
        self, request: web.Request, interval: float
    ) -> web.StreamResponse:
        """Serve Home Assistant's own live view, two pictures a second, from recent ones.

        By default it takes a snapshot without dimensions each time, which here
        is a capture of its own for every picture and every viewer, and it ends
        for good at the first one that fails.
        """
        last_picture: bytes | None = None
        failing = False

        async def _async_live_picture() -> bytes | None:
            """Return a recent picture, or the last one there was if that fails."""
            nonlocal last_picture, failing
            try:
                async with asyncio.timeout(LIVE_PICTURE_TIMEOUT):
                    picture = await self._async_take_picture(PERIODIC_PICTURE)
            except Exception:  # noqa: BLE001 - the view goes on without this one
                # Logged when it starts failing, not twice a second.
                if not failing:
                    _LOGGER.exception(
                        "Failed to fetch a live view picture for %s", self.entity_id
                    )
                failing = True
            else:
                if picture is None:
                    return None  # which ends the view: the camera is gone
                last_picture = picture or last_picture
                failing = False
            return last_picture

        return await async_get_still_stream(
            request, _async_live_picture, self.content_type, interval
        )

    async def _async_take_picture(self, options: dict[str, Any]) -> bytes | None:
        """Return a JPEG from the camera, or from its video if it takes no pictures.

        None once scrypted no longer has the camera or the entry is unloaded. A
        lost connection is an error instead.
        """
        device = self.device
        sdk = self.client.sdk
        if device is None or sdk is None:
            return None
        if ScryptedInterface.Camera.value in (device.interfaces or []):
            call = device.takePicture(options)
        else:
            call = device.getVideoStream()
        media_object = await self.client.async_call(call)
        buffer = await self.client.async_call(
            sdk.mediaManager.convertMediaObjectToBuffer(media_object, "image/jpeg")
        )
        return bytes(buffer)
