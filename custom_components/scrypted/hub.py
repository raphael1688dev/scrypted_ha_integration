"""Connection lifecycle for the Scrypted engine.io RPC client."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Coroutine
from functools import partial
import logging
from typing import Any

from aiohttp import ClientError, ClientResponseError
from scrypted_sdk import (
    EioRpcTransport,
    ScryptedConnectionError,
    ScryptedInterface,
    ScryptedStatic,
)

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    SIGNAL_CONNECTION,
    SIGNAL_DETECTIONS,
    SIGNAL_DEVICE_UPDATE,
    SIGNAL_NEW_DEVICE,
)
from .http import InvalidAuth, async_get_scrypted_session, retrieve_token
from .sdk import async_connect_sdk

__all__ = ["ScryptedClient"]

_LOGGER = logging.getLogger(__name__)

RECONNECT_INITIAL_DELAY = 5
RECONNECT_MAX_DELAY = 300

# What decides which entities a device gets (see entity.exposed_device): its
# type, its plugin and its interfaces.
type DeviceDescriptor = tuple[str | None, str | None, frozenset[str]]


class ScryptedClient:
    """Owns the SDK connection for a config entry and fans out events."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the client for a config entry."""
        self.hass = hass
        self.entry = entry
        self.sdk: ScryptedStatic | None = None
        self.transport: EioRpcTransport | None = None
        self.connected = False
        # Every device's descriptor as the platforms last heard of it; None
        # until the first connect.
        self._descriptors: dict[str, DeviceDescriptor] | None = None
        self._closing = False
        self._reconnect_task: asyncio.Task | None = None
        # Entities holding each device's shared ObjectDetector subscription,
        # and the live server-side registration for it.
        self._detection_refs: Counter[str] = Counter()
        self._detection_registers: dict[str, Any] = {}

    @property
    def host(self) -> str:
        """Return the configured scrypted host."""
        return self.entry.data[CONF_HOST]

    @property
    def device_ids(self) -> list[str]:
        """Return the ids of every device in the scrypted system state."""
        if not self.sdk:
            return []
        return list(self.sdk.systemManager.getSystemState())

    async def async_connect(self) -> None:
        """Connect and register listeners. Raises ScryptedConnectionError."""
        self.transport, self.sdk = await async_connect_sdk(
            self.hass,
            self.host,
            self.entry.data[CONF_USERNAME],
            self.entry.data.get(CONF_PASSWORD, ""),
        )

        @self.transport.eio.on("disconnect")
        def on_disconnect(*args):
            self._handle_disconnect()

        if self._closing or self.transport.eio.state != "connected":
            # Either the entry is unloading (closing a transport can swallow
            # the reconnect task's cancellation), or the connection dropped
            # before the handler above could hear of it, which nothing would
            # report again.
            await self.transport.close()
            raise ScryptedConnectionError("connection closed during the handshake")

        self.sdk.systemManager.listen(self._on_system_event)
        self._watch_descriptors(self.sdk.remote)
        # Registrations die with the transport, so a reconnect renews every
        # subscription an entity still holds.
        for device_id in self._detection_refs:
            self._register_detections(device_id)

        # What changed in scrypted while the connection was down is not sent
        # again, so a reconnect announces those devices here. The first
        # connect has nothing to announce: the platforms sweep the whole
        # system state when they are set up.
        previous = self._descriptors
        self._descriptors = {
            device_id: descriptor
            for device_id in self.device_ids
            if (descriptor := self._descriptor(device_id))
        }
        self.connected = True
        async_dispatcher_send(
            self.hass, SIGNAL_CONNECTION.format(self.entry.entry_id), True
        )
        if previous is not None:
            for device_id, descriptor in self._descriptors.items():
                if previous.get(device_id) != descriptor:
                    self._announce(device_id)

    async def async_disconnect(self) -> None:
        """Shut down for good (entry unload)."""
        self._closing = True
        if self._reconnect_task:
            self._reconnect_task.cancel()
            self._reconnect_task = None
        self.connected = False
        if self.transport:
            await self.transport.close()
        self.transport = None
        self.sdk = None

    async def async_call[T](self, call: Coroutine[Any, Any, T]) -> T:
        """Await an SDK call in a task of its own, as every caller has to.

        Otherwise a caller that gives up (a snapshot timing out, a closed
        browser tab) would cancel the call inside the SDK, which does not
        survive that: once the connection drops it stops at the cancelled call
        and leaves the ones after it without an answer, and a device whose
        first lookup was cancelled answers every later call with that
        cancellation. The task ends with the answer, the connection or the
        entry, whichever comes first.
        """
        task = self.entry.async_create_background_task(
            self.hass, call, name="scrypted_call"
        )
        # The caller may be gone by the time the call fails.
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        if not task.done():
            await asyncio.wait((task,))
        if task.cancelled():
            raise ScryptedConnectionError("the config entry was unloaded")
        return task.result()

    def _descriptor(self, device_id: str) -> DeviceDescriptor | None:
        """Return what decides a device's entities, None for an unknown device."""
        assert self.sdk is not None  # only called with a live connection
        device = self.sdk.systemManager.getDeviceById(device_id)
        if device is None:
            return None
        return device.type, device.pluginId, frozenset(device.interfaces or ())

    def _watch_descriptors(self, remote: Any) -> None:
        """Have _on_descriptor_update called whenever the SDK replaces a device.

        Scrypted sends a new, changed or deleted device as a call that swaps
        its whole state, and the SDK tells no listener about it.
        """
        update_device_state = remote.updateDeviceState

        async def _update_device_state(device_id: str, state: dict | None) -> None:
            await update_device_state(device_id, state)
            self._on_descriptor_update(device_id)

        remote.updateDeviceState = _update_device_state

    @callback
    def _on_descriptor_update(self, device_id: str) -> None:
        """Announce a device that may now get other entities, and refresh its own."""
        assert self._descriptors is not None  # set by the connect
        previous = self._descriptors.pop(device_id, None)
        if descriptor := self._descriptor(device_id):
            self._descriptors[device_id] = descriptor
            # A plugin can add an interface to a device later (a mixin
            # providing MotionSensor or ObjectDetector).
            if descriptor != previous:
                self._announce(device_id)
        # Also for a deleted device: its entities find it gone.
        async_dispatcher_send(
            self.hass,
            SIGNAL_DEVICE_UPDATE.format(self.entry.entry_id, device_id),
            {},
            None,
        )

    @callback
    def _announce(self, device_id: str) -> None:
        """Run discovery for a device; platforms drop entities they already have."""
        async_dispatcher_send(
            self.hass, SIGNAL_NEW_DEVICE.format(self.entry.entry_id), device_id
        )

    @callback
    def _on_system_event(self, device_id: str, event_details: dict, value: Any) -> None:
        """System listener: runs on the HA event loop (engine.io read task)."""
        async_dispatcher_send(
            self.hass,
            SIGNAL_DEVICE_UPDATE.format(self.entry.entry_id, device_id),
            event_details,
            value,
        )

    @callback
    def async_subscribe_detections(self, device_id: str) -> CALLBACK_TYPE:
        """Hold the device's shared ObjectDetector subscription; return a release.

        Stateless ObjectsDetected payloads never reach the system listener, and
        each listenDevice is its own server-side subscription carrying every
        payload, motion included, several times a second. Entities therefore
        share one per device and receive payloads on SIGNAL_DETECTIONS.
        """
        self._detection_refs[device_id] += 1
        if self._detection_refs[device_id] == 1:
            self._register_detections(device_id)

        @callback
        def _release() -> None:
            self._detection_refs[device_id] -= 1
            if self._detection_refs[device_id]:
                return
            del self._detection_refs[device_id]
            if register := self._detection_registers.pop(device_id, None):
                register.removeListener()

        return _release

    def _register_detections(self, device_id: str) -> None:
        # Scrypted fails to listen to a device that has been deleted.
        if not self.sdk or device_id not in self.sdk.systemManager.getSystemState():
            return
        self._detection_registers[device_id] = self.sdk.systemManager.listenDevice(
            device_id,
            ScryptedInterface.ObjectDetector.value,
            partial(self._on_detections, device_id),
        )

    @callback
    def _on_detections(
        self, device_id: str, device: Any, event_details: dict, data: Any
    ) -> None:
        """Dispatch a detection payload; runs on the HA event loop (engine.io read task)."""
        async_dispatcher_send(
            self.hass,
            SIGNAL_DETECTIONS.format(self.entry.entry_id, device_id),
            data or {},
        )

    @callback
    def _handle_disconnect(self) -> None:
        # Closing the dropped transport fires its disconnect event once more,
        # from within the first step of the reconnect loop started below. A
        # second loop would leave a second connection, delivering every event
        # twice.
        if self._closing or not self.connected:
            return
        _LOGGER.warning("Scrypted %s disconnected; reconnecting", self.host)
        self.connected = False
        # The registrations died with the transport; removing one would RPC
        # over a closed peer.
        self._detection_registers.clear()
        async_dispatcher_send(
            self.hass, SIGNAL_CONNECTION.format(self.entry.entry_id), False
        )
        self._reconnect_task = self.entry.async_create_background_task(
            self.hass, self._reconnect_loop(), name="scrypted_reconnect"
        )

    async def _reconnect_loop(self) -> None:
        delay = RECONNECT_INITIAL_DELAY
        while not self._closing:
            try:
                if await self._async_reconnect():
                    return
            except Exception:
                # Anything escaping here would end the task and leave the entry
                # offline until it is reloaded by hand.
                _LOGGER.exception("Unexpected error reconnecting to %s", self.host)
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX_DELAY)

    async def _async_reconnect(self) -> bool:
        """Try to connect once; ask for new credentials if they are the reason."""
        if self.transport:
            await self.transport.close()
        try:
            await self.async_connect()
        except ScryptedConnectionError as err:
            _LOGGER.debug("Scrypted reconnect failed: %s", err)
            if await self._async_login_rejected():
                # Does nothing while the user is already being asked. The
                # attempts go on: the old password may be restored.
                self.entry.async_start_reauth(self.hass)
            return False
        _LOGGER.info("Scrypted %s reconnected", self.host)
        return True

    async def _async_login_rejected(self) -> bool:
        """Return True if scrypted answers but refuses the stored credentials.

        The SDK's own login reports that no differently from a server that is
        down.
        """
        try:
            token = await retrieve_token(
                self.entry.data, async_get_scrypted_session(self.hass)
            )
        except InvalidAuth:
            return True
        except ClientResponseError as err:
            return err.status in (401, 403)
        except (ClientError, TimeoutError, ValueError):
            return False
        return not token
