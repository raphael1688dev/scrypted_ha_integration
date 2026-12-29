"""Media player entities for Scrypted intercom-capable devices.

Camera entities are snapshot-only (live view happens in the Scrypted NVR
cards), so two-way audio is exposed the HA-native way instead: each scrypted
Intercom device becomes a speaker media_player that plays URLs/TTS through the
camera or doorbell speaker.
"""

from __future__ import annotations

from datetime import datetime
import logging
from typing import Any

from scrypted_sdk import ScryptedInterface

from homeassistant.components import media_source
from homeassistant.components.media_player import (
    BrowseMedia,
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    async_process_play_media_url,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .const import DOMAIN
from .entity import ScryptedDeviceEntity, async_setup_scrypted_platform, device_matches

_LOGGER = logging.getLogger(__name__)

SPEAKER_DESCRIPTION = EntityDescription(key="speaker", translation_key="speaker")

# scrypted starts an intercom and reports nothing when the audio ends, and the
# length of what was sent is not known here. The speaker therefore shows as
# playing for this many seconds, enough for an announcement, rather than until
# someone calls media_stop. For what plays longer the state is an assumed one,
# which has the frontend offer its stop button while the speaker is idle too.
PLAYING_TIMEOUT = 30


# State is pushed by scrypted and commands are independent RPC calls.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up scrypted intercom media players."""
    client = config_entry.runtime_data.client

    def _discover(device_id: str) -> list[ScryptedIntercom]:
        if not device_matches(client, device_id, ScryptedInterface.Intercom.value):
            return []
        return [ScryptedIntercom(client, config_entry, device_id, SPEAKER_DESCRIPTION)]

    await async_setup_scrypted_platform(
        hass, config_entry, async_add_entities, _discover
    )


class ScryptedIntercom(ScryptedDeviceEntity, MediaPlayerEntity):
    """Plays audio through a scrypted Intercom device's speaker."""

    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
        | MediaPlayerEntityFeature.BROWSE_MEDIA
    )
    _attr_state = MediaPlayerState.IDLE
    _attr_assumed_state = True
    _cancel_idle: CALLBACK_TYPE | None = None

    # Declared here as well: Home Assistant only treats async_added_to_hass as
    # entity_id-change safe when the overriding class carries the hook itself.
    async_entity_id_changed = ScryptedDeviceEntity.async_entity_id_changed

    async def async_added_to_hass(self) -> None:
        """Subscribe to updates; drop the playing timer with the entity."""
        await super().async_added_to_hass()
        self.async_on_remove(self._async_cancel_idle)

    @callback
    def _async_cancel_idle(self) -> None:
        if self._cancel_idle:
            self._cancel_idle()
            self._cancel_idle = None

    @callback
    def _async_set_idle(self, _now: datetime | None = None) -> None:
        self._async_cancel_idle()
        self._attr_state = MediaPlayerState.IDLE
        self.async_write_ha_state()

    async def async_play_media(
        self,
        media_type: str,
        media_id: str,
        announce: bool | None = None,
        **kwargs: Any,
    ) -> None:
        """Resolve the media to a URL and play it through the intercom."""
        device = self.device
        if device is None or not self.client.sdk:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="device_unavailable",
                translation_placeholders={"device": self.entity_id},
            )
        if media_source.is_media_source_id(media_id):
            play_item = await media_source.async_resolve_media(
                self.hass, media_id, self.entity_id
            )
            media_id = play_item.url
        # The scrypted server fetches the URL itself, so it must be absolute.
        media_id = async_process_play_media_url(self.hass, media_id)
        try:
            media_object = await self.client.async_call(
                self.client.sdk.mediaManager.createMediaObjectFromUrl(media_id)
            )
        except Exception as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "method": "createMediaObjectFromUrl",
                    "entity": self.entity_id,
                    "error": str(err),
                },
            ) from err
        await self._async_device_command("startIntercom", media_object)
        self._async_cancel_idle()
        self._cancel_idle = async_call_later(
            self.hass, PLAYING_TIMEOUT, self._async_set_idle
        )
        self._attr_state = MediaPlayerState.PLAYING
        self.async_write_ha_state()

    async def async_media_stop(self) -> None:
        """Stop intercom playback."""
        if self.device is not None:
            await self._async_device_command("stopIntercom")
        self._async_set_idle()

    async def async_browse_media(
        self, media_content_type: str | None = None, media_content_id: str | None = None
    ) -> BrowseMedia:
        """Browse audio from media sources (local media, TTS, etc.)."""
        return await media_source.async_browse_media(
            self.hass,
            media_content_id,
            content_filter=lambda item: item.media_content_type.startswith("audio/"),
        )
