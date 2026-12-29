"""Base entity for Scrypted devices."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
import logging
from typing import Any

from scrypted_sdk import ScryptedInterface
from yarl import URL

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_DEVICE_TYPES,
    CONF_EXCLUDED_PLUGINS,
    DEFAULT_DEVICE_TYPES,
    DOMAIN,
    HA_PLUGIN_ID,
    SIGNAL_CONNECTION,
    SIGNAL_DETECTIONS,
    SIGNAL_DEVICE_UPDATE,
    SIGNAL_NEW_DEVICE,
    SMART_SENSOR_PLUGIN_ID,
    SMART_SENSOR_TYPE,
)
from .hub import ScryptedClient

_LOGGER = logging.getLogger(__name__)

# systemState property backing the Online interface.
ONLINE_PROPERTY = "online"

# scrypted reports motion as a detection class (its motion pipeline rides the
# ObjectDetector interface); HA already exposes that signal via the motion
# binary_sensor, so detection entities only handle classified objects.
MOTION_CLASS = "motion"

# The wait before a device that answers with an error instead of its detection
# classes is asked again: the camera may be offline, or a plugin still starting.
DETECTION_CLASSES_RETRY_DELAY = 30
DETECTION_CLASSES_RETRY_MAX_DELAY = 600


@dataclass(frozen=True, kw_only=True)
class ScryptedEntityDescriptionMixin:
    """Scrypted-specific description fields.

    interface: the ScryptedInterface that must be present for discovery.
    state_property: the systemState property backing this entity's value.
    value_fn: converts the raw scrypted value to the HA native value.
    """

    interface: str
    state_property: str | None = None
    value_fn: Callable[[Any], Any] = lambda value: value


def exposed_device(client: ScryptedClient | None, device_id: str) -> Any:
    """Return the DeviceProxy when this device should produce entities.

    A device is exposed when the connection is live, scrypted still knows the
    device, it is not one Home Assistant itself exported to scrypted, its
    plugin is not excluded in the options, and its type is in the configured
    allowlist (default: cameras and doorbells) or it is an object detection
    plugin smart sensor.
    Returns None otherwise, so callers never touch a dropped SDK.
    """
    if client is None or client.sdk is None:
        return None
    device = client.sdk.systemManager.getDeviceById(device_id)
    if device is None:
        return None
    if device.pluginId == HA_PLUGIN_ID:
        return None
    if device.pluginId in client.entry.options.get(CONF_EXCLUDED_PLUGINS, ()):
        return None
    if device.pluginId == SMART_SENSOR_PLUGIN_ID and device.type == SMART_SENSOR_TYPE:
        return device
    allowed_types = client.entry.options.get(CONF_DEVICE_TYPES, DEFAULT_DEVICE_TYPES)
    if (device.type or "Unknown") not in allowed_types:
        return None
    return device


def device_matches(client: ScryptedClient, device_id: str, interface: str) -> bool:
    """Return True if the device should produce an entity for interface."""
    device = exposed_device(client, device_id)
    return device is not None and interface in (device.interfaces or [])


async def _async_detection_classes(client: ScryptedClient, device_id: str) -> list[str]:
    """Return the detection classes a device reports, minus scrypted's motion class.

    Waits for as long as the device takes, such as for its plugin to load a
    model, and asks again after an error for as long as it has a detector. The
    object detection plugin appends its model's classes to the camera's own, so
    a class can be listed twice.
    """
    delay = DETECTION_CLASSES_RETRY_DELAY
    while device_matches(client, device_id, ScryptedInterface.ObjectDetector.value):
        device = exposed_device(client, device_id)
        try:
            object_types = await client.async_call(device.getObjectTypes())
            classes = list((object_types or {}).get("classes") or [])
            return [name for name in dict.fromkeys(classes) if name != MOTION_CLASS]
        except Exception:  # noqa: BLE001 - whatever failed, ask again
            _LOGGER.debug("getObjectTypes failed for %s", device_id, exc_info=True)
        await asyncio.sleep(delay)
        delay = min(delay * 2, DETECTION_CLASSES_RETRY_MAX_DELAY)
    return []


async def async_setup_scrypted_platform(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    discover_fn: Callable[[str], list[Entity]],
    detection_fn: Callable[[str, list[str]], list[Entity]] | None = None,
) -> None:
    """Shared platform setup: initial sweep + discovery of new and changed devices.

    discover_fn(device_id) returns a device's entities. detection_fn(device_id,
    classes) returns those for the object classes it detects. They follow
    whenever the device has named its classes, so that one that is slow to
    answer, or never does, holds up nothing else.
    Entities whose unique_id already has one are dropped, so platforms keep no
    bookkeeping.
    """
    client = config_entry.runtime_data.client
    if client is None:
        return
    known: set[str] = set()
    asking: dict[str, asyncio.Task[None]] = {}

    @callback
    def _add(create_fn: Callable[..., list[Entity]], *args) -> None:
        # The platforms are taken down before the connection is. An entity
        # added in between would hold on to its unique ID, and the reloaded
        # entry could not add its own.
        if config_entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS:
            return
        entities = [e for e in create_fn(*args) if e.unique_id not in known]
        for entity in entities:
            known.add(entity.unique_id)
            # A device deleted in Home Assistant can be exposed again later.
            entity.async_on_remove(partial(known.discard, entity.unique_id))
        if entities:
            async_add_entities(entities)

    async def _discover_detections(device_id: str) -> None:
        classes = await _async_detection_classes(client, device_id)
        # Checked again: the device can be gone by the time it is answered for.
        if classes and exposed_device(client, device_id) is not None:
            _add(detection_fn, device_id, classes)

    @callback
    def _discover(device_id: str) -> None:
        _add(discover_fn, device_id)
        if detection_fn is None:
            return
        # Ask anew rather than after what may be left of a long delay: the
        # device or the connection has just changed.
        if device_id in asking:
            asking[device_id].cancel()
        asking[device_id] = config_entry.async_create_background_task(
            hass, _discover_detections(device_id), name=f"scrypted_classes_{device_id}"
        )

    @callback
    def _ask_after_reconnect(connected: bool) -> None:
        # The connection may be what kept a device from answering.
        if connected:
            for device_id in [id_ for id_, task in asking.items() if not task.done()]:
                _discover(device_id)

    config_entry.async_on_unload(
        async_dispatcher_connect(
            hass, SIGNAL_NEW_DEVICE.format(config_entry.entry_id), _discover
        )
    )
    config_entry.async_on_unload(
        async_dispatcher_connect(
            hass, SIGNAL_CONNECTION.format(config_entry.entry_id), _ask_after_reconnect
        )
    )
    for device_id in client.device_ids:
        _discover(device_id)


def _info_text(value: Any) -> str | None:
    """Return a device detail as text, the only thing the registry accepts.

    Plugins report numbers too: the ONVIF one turns a firmware of "5.4" into one.
    """
    return None if value in (None, "") else str(value)


def _info_url(value: Any) -> str | None:
    """Return a device's web address, or None unless it is a complete one.

    The registry refuses anything else, and the device's entities with it.
    """
    try:
        url = URL(value)
    except (TypeError, ValueError):
        return None
    return value if url.scheme in ("http", "https") and url.host else None


class ScryptedDeviceEntity(Entity):
    """Common behavior: device info, availability, push updates."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(
        self,
        client: ScryptedClient,
        entry: ConfigEntry,
        device_id: str,
        description,
    ) -> None:
        """Initialize the entity for a scrypted device."""
        self.client = client
        self.entry = entry
        self.device_id = device_id
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{device_id}_{description.key}"

        sdk = client.sdk
        assert sdk is not None  # entities are only created while connected
        device = sdk.systemManager.getDeviceById(device_id)
        info = device.info or {}
        # via_device took an identifier tuple, which the registry had to guess
        # how to resolve since identifiers are not unique across config
        # entries. It is deprecated in favour of the hub's registry id.
        hub_device_id = entry.runtime_data.hub_device_id
        assert hub_device_id is not None  # registered alongside the client
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_{device_id}")},
            name=_info_text(device.name),
            manufacturer=_info_text(info.get("manufacturer")),
            model=_info_text(info.get("model")),
            # A plugin that fills in both means the hardware by "version".
            sw_version=_info_text(info.get("firmware") or info.get("version")),
            serial_number=_info_text(info.get("serialNumber")),
            suggested_area=_info_text(device.room),
            via_device_id=hub_device_id,
            configuration_url=_info_url(info.get("managementUrl")),
        )

    @property
    def device(self):
        """Live DeviceProxy; property reads are local dict lookups."""
        if not self.client.sdk:
            return None
        return self.client.sdk.systemManager.getDeviceById(self.device_id)

    @property
    def raw_value(self) -> Any:
        """Raw scrypted value of this entity's backing property."""
        device = self.device
        prop = self.entity_description.state_property
        if device is None or prop is None:
            return None
        return getattr(device, prop)

    @property
    def available(self) -> bool:
        """Return True when connected and the device is present and online.

        An entity whose own value is the online property stays available while
        the device is offline, so it can report that state instead of
        disappearing.
        """
        if not self.client.connected:
            return False
        device = self.device
        if device is None:
            return False
        if getattr(self.entity_description, "state_property", None) == ONLINE_PROPERTY:
            return True
        if (
            ScryptedInterface.Online.value in (device.interfaces or [])
            and device.online is False
        ):
            return False
        return True

    async def async_added_to_hass(self) -> None:
        """Subscribe to device and connection updates."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DEVICE_UPDATE.format(self.entry.entry_id, self.device_id),
                self._handle_device_update,
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_CONNECTION.format(self.entry.entry_id),
                self._handle_connection_change,
            )
        )

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep the entity in place when its entity_id changes.

        Nothing registered in async_added_to_hass depends on the entity_id:
        every subscription is keyed by the config entry and scrypted device id.
        """

    @callback
    def _async_listen_detections(self, handler: Callable[[dict], None]) -> None:
        """Route the device's ObjectsDetected payloads to handler until removal."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_DETECTIONS.format(self.entry.entry_id, self.device_id),
                handler,
            )
        )
        self.async_on_remove(self.client.async_subscribe_detections(self.device_id))

    @callback
    def _handle_device_update(self, event_details: dict, value: Any) -> None:
        self.async_write_ha_state()

    @callback
    def _handle_connection_change(self, connected: bool) -> None:
        self.async_write_ha_state()

    async def _async_device_command(self, method: str, *args):
        """Invoke a DeviceProxy RPC, surfacing failures as service-call errors."""
        device = self.device
        if device is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="device_unavailable",
                translation_placeholders={"device": self.device_id},
            )
        try:
            return await self.client.async_call(getattr(device, method)(*args))
        except HomeAssistantError:
            raise
        except Exception as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "method": method,
                    "entity": self.entity_id,
                    "error": str(err),
                },
            ) from err
