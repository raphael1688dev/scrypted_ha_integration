"""Tests for ScryptedClient."""

import asyncio
import gc
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientConnectorError, ClientResponseError
import pytest
from pytest_homeassistant.common import MockConfigEntry
from scrypted_sdk import SystemManager

from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from custom_components.scrypted import hub as hub_module
from custom_components.scrypted.const import (
    DOMAIN,
    SIGNAL_DETECTIONS,
    SIGNAL_DEVICE_UPDATE,
    SIGNAL_NEW_DEVICE,
)
from custom_components.scrypted.http import (
    InvalidAuth,
    InvalidHost,
    async_get_scrypted_session,
)
from custom_components.scrypted.hub import ScryptedClient
from tests.conftest import FakeTransport, linked_rpc_peers


@pytest.fixture
def entry(hass):
    """Return a minimal scrypted config entry registered with hass."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "1.2.3.4", "username": "u", "password": "p"},
    )
    entry.add_to_hass(hass)
    return entry


async def test_connect_populates_devices(hass, entry, fake_sdk):
    """Connect populates devices."""
    client = ScryptedClient(hass, entry)
    await client.async_connect()
    assert client.connected
    assert "cam1" in client.device_ids
    await client.async_disconnect()
    assert not client.connected


async def test_state_change_dispatches_update(hass, entry, fake_sdk):
    """State change dispatches update."""
    client = ScryptedClient(hass, entry)
    await client.async_connect()

    updates = []

    @callback
    def _record(details, value):
        updates.append((details["property"], value))

    async_dispatcher_connect(
        hass, SIGNAL_DEVICE_UPDATE.format(entry.entry_id, "cam1"), _record
    )
    fake_sdk.systemManager.set_property("cam1", "motionDetected", True)
    await hass.async_block_till_done()
    assert updates == [("motionDetected", True)]
    await client.async_disconnect()


def record_new_devices(hass, entry):
    """Return the list that collects every device announced from now on."""
    new = []

    @callback
    def _record(device_id):
        new.append(device_id)

    async_dispatcher_connect(hass, SIGNAL_NEW_DEVICE.format(entry.entry_id), _record)
    return new


async def test_new_device_is_announced(hass, entry, fake_sdk):
    """A device added to scrypted is announced, once."""
    client = ScryptedClient(hass, entry)
    await client.async_connect()
    new = record_new_devices(hass, entry)

    await fake_sdk.update_device(
        "new1", name="New Device", type="Sensor", interfaces=["FloodSensor"]
    )
    assert new == ["new1"]
    fake_sdk.systemManager.set_property("new1", "flooded", False)
    assert new == ["new1"]
    await client.async_disconnect()


async def test_disconnect_triggers_reconnect(hass, entry, fake_sdk, mock_connect_sdk):
    """A dropped connection reconnects with backoff after a failed attempt."""
    with patch.object(hub_module, "RECONNECT_INITIAL_DELAY", 0):
        client = ScryptedClient(hass, entry)
        await client.async_connect()

        flaky_state = {"calls": 0}
        real_connect = hub_module.async_connect_sdk

        async def flaky(*args, **kwargs):
            flaky_state["calls"] += 1
            if flaky_state["calls"] == 1:
                raise hub_module.ScryptedConnectionError("boom")
            return await real_connect(*args, **kwargs)

        with patch.object(hub_module, "async_connect_sdk", flaky):
            mock_connect_sdk.transport.handlers["disconnect"]()
            assert client.connected is False

            await _until(lambda: client.connected)
            assert flaky_state["calls"] == 2

    # The server was only down: nobody is asked to log in again.
    assert not list(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))
    await client.async_disconnect()
    assert client.device_ids == []
    # disconnect handler is a no-op once closing
    mock_connect_sdk.transport.handlers["disconnect"]()
    assert client.connected is False


async def _until(condition):
    """Let the event loop run until condition() holds."""
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0)


async def test_one_drop_makes_one_connection(hass, entry, fake_sdk):
    """Closing the dropped transport reports the drop again, and must not count.

    The reconnect loop closes it in its first step, which runs before the task
    exists for anyone to see. A second loop would leave a second connection.
    """
    transports = []

    async def _connect(*args):
        await asyncio.sleep(0)
        transports.append(FakeTransport())
        return transports[-1], fake_sdk

    with patch.object(hub_module, "async_connect_sdk", _connect):
        client = ScryptedClient(hass, entry)
        await client.async_connect()
        for drops in (1, 2):
            transports[-1].handlers["disconnect"]()
            assert client.connected is False
            await _until(lambda: client.connected)
            for _ in range(5):
                await asyncio.sleep(0)
            assert len(transports) == drops + 1
            assert [transport.closed for transport in transports] == [True] * drops + [
                False
            ]
        await client.async_disconnect()


async def test_drop_during_the_handshake_is_an_error(hass, entry, mock_connect_sdk):
    """A connection already lost when the handler is registered is not kept."""
    client = ScryptedClient(hass, entry)
    mock_connect_sdk.transport.eio.state = "disconnected"
    with pytest.raises(hub_module.ScryptedConnectionError):
        await client.async_connect()
    assert client.connected is False
    assert mock_connect_sdk.transport.closed is True


async def test_connection_made_while_unloading_is_closed(
    hass, entry, fake_sdk, mock_connect_sdk
):
    """A reconnect that outlives its cancellation does not leave a connection.

    The SDK's close() swallows a cancellation that arrives at the wrong moment.
    """
    client = ScryptedClient(hass, entry)
    await client.async_connect()
    connects = []

    async def _connect(*args):
        connects.append(1)
        return mock_connect_sdk.transport, fake_sdk

    async def _swallows_cancellation():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass

    with (
        patch.object(hub_module, "async_connect_sdk", _connect),
        patch.object(hub_module, "RECONNECT_INITIAL_DELAY", 0),
    ):
        with patch.object(mock_connect_sdk.transport, "close", _swallows_cancellation):
            mock_connect_sdk.transport.handlers["disconnect"]()
        reconnect = client._reconnect_task
        await client.async_disconnect()
        mock_connect_sdk.transport.closed = False
        async with asyncio.timeout(5):
            await reconnect

    assert connects == [1]
    assert mock_connect_sdk.transport.closed is True
    assert client.connected is False


def _http_error(status):
    return ClientResponseError(SimpleNamespace(real_url="u"), (), status=status)


@pytest.mark.parametrize(
    ("login", "rejected"),
    [
        (InvalidAuth(), True),
        (_http_error(401), True),
        (_http_error(403), True),
        ("", True),
        ("token", False),
        (_http_error(502), False),
        (ClientConnectorError(SimpleNamespace(), OSError()), False),
        (TimeoutError(), False),
        (InvalidHost(), False),
    ],
)
async def test_reconnect_asks_for_new_credentials_only_when_rejected(
    hass, entry, fake_sdk, mock_connect_sdk, mock_retrieve_token, login, rejected
):
    """The SDK reports a changed password like a server that is down."""
    client = ScryptedClient(hass, entry)
    await client.async_connect()
    mock_retrieve_token["hub"].side_effect = [login, login]
    slept = []

    async def _sleep(delay):
        slept.append(delay)
        if len(slept) == 2:
            client._closing = True

    with (
        patch.object(
            hub_module,
            "async_connect_sdk",
            AsyncMock(side_effect=hub_module.ScryptedConnectionError("login failed")),
        ),
        patch("custom_components.scrypted.hub.asyncio.sleep", _sleep),
    ):
        mock_connect_sdk.transport.handlers["disconnect"]()
        await client._reconnect_task
    await hass.async_block_till_done()

    # It keeps trying either way, and asks once.
    assert mock_retrieve_token["hub"].await_count == 2
    session = mock_retrieve_token["hub"].await_args.args[1]
    assert session is async_get_scrypted_session(hass)
    assert slept == [5, 10]
    flows = list(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))
    assert len(flows) == (1 if rejected else 0)


async def test_reconnect_survives_unexpected_error(hass, entry, fake_sdk):
    """An unexpected reconnect error is logged and retried, not fatal."""
    client = ScryptedClient(hass, entry)
    await client.async_connect()

    attempts = []

    async def _connect():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("boom")
        client.connected = True

    with (
        patch.object(client, "async_connect", _connect),
        patch("custom_components.scrypted.hub.asyncio.sleep", AsyncMock()),
    ):
        client.connected = False
        await client._reconnect_loop()

    assert len(attempts) == 2


async def test_detection_subscription_is_shared(hass, entry, fake_sdk):
    """Subscribers share one listenDevice, removed with the last release."""
    client = ScryptedClient(hass, entry)
    await client.async_connect()
    manager = fake_sdk.systemManager
    key = ("cam1", "ObjectDetector")

    # A callback runs in dispatch order on the event loop, like the entities'
    # handlers; a plain function would run in the executor, in no fixed order.
    payloads = []

    @callback
    def _record(payload):
        payloads.append(payload)

    async_dispatcher_connect(
        hass, SIGNAL_DETECTIONS.format(entry.entry_id, "cam1"), _record
    )
    with patch.object(manager, "listenDevice", wraps=manager.listenDevice) as listen:
        release_first = client.async_subscribe_detections("cam1")
        release_second = client.async_subscribe_detections("cam1")
    assert listen.call_count == 1

    manager.fire_device_event("cam1", "ObjectDetector", {"detections": []})
    manager.fire_device_event("cam1", "ObjectDetector", None)
    await hass.async_block_till_done()
    assert payloads == [{"detections": []}, {}]

    release_first()
    assert key in manager.device_listeners
    release_second()
    assert key not in manager.device_listeners
    await client.async_disconnect()


async def test_reconnect_renews_held_detection_subscriptions(
    hass, entry, fake_sdk, mock_connect_sdk
):
    """A reconnect re-registers held subscriptions and drops the dead ones untouched."""
    client = ScryptedClient(hass, entry)
    await client.async_connect()
    manager = fake_sdk.systemManager
    key = ("cam1", "ObjectDetector")
    release = client.async_subscribe_detections("cam1")
    stale = client._detection_registers["cam1"]

    with patch.object(hub_module, "RECONNECT_INITIAL_DELAY", 3600):
        mock_connect_sdk.transport.handlers["disconnect"]()
    # The server-side listener went with the transport.
    manager.device_listeners.clear()

    with patch.object(stale, "removeListener") as remove_stale:
        await client.async_connect()
    remove_stale.assert_not_called()
    assert key in manager.device_listeners

    release()
    assert key not in manager.device_listeners
    await client.async_disconnect()


async def test_detection_subscription_waits_for_sdk(hass, entry, fake_sdk):
    """Subscribing while disconnected registers once the client connects."""
    client = ScryptedClient(hass, entry)
    release = client.async_subscribe_detections("cam1")
    assert fake_sdk.systemManager.device_listeners == {}

    await client.async_connect()
    assert ("cam1", "ObjectDetector") in fake_sdk.systemManager.device_listeners
    release()
    await client.async_disconnect()


async def test_detection_subscription_skips_a_deleted_device(
    hass, entry, fake_sdk, mock_connect_sdk
):
    """Scrypted cannot listen to a device it no longer has; its entity still asks."""
    client = ScryptedClient(hass, entry)
    await client.async_connect()
    release = client.async_subscribe_detections("cam1")

    with patch.object(hub_module, "RECONNECT_INITIAL_DELAY", 3600):
        mock_connect_sdk.transport.handlers["disconnect"]()
    fake_sdk.systemManager.device_listeners.clear()
    del fake_sdk.systemManager.systemState["cam1"]
    await _until(lambda: client.connected)
    assert fake_sdk.systemManager.device_listeners == {}

    release()
    await client.async_disconnect()


async def test_reconnect_announces_what_changed_while_disconnected(
    hass, entry, fake_sdk, mock_connect_sdk
):
    """Devices added or changed during an outage are announced on reconnecting.

    Scrypted does not send those changes again, so without this they would
    wait until the entry is reloaded.
    """
    client = ScryptedClient(hass, entry)
    new = record_new_devices(hass, entry)
    await client.async_connect()
    # The first connect announces nothing: the platforms sweep every device.
    assert new == []

    system_state = fake_sdk.systemManager.systemState
    mock_connect_sdk.transport.handlers["disconnect"]()
    assert client.connected is False
    system_state["new1"] = {
        "name": {"value": "New Device"},
        "type": {"value": "Camera"},
        "interfaces": {"value": ["VideoCamera"]},
    }
    system_state["bell1"]["interfaces"]["value"].append("ObjectDetector")
    system_state["cam1"]["motionDetected"]["value"] = True
    await _until(lambda: client.connected)
    assert sorted(new) == ["bell1", "new1"]
    await client.async_disconnect()


@pytest.mark.parametrize(
    ("change", "announced"),
    [
        ({"interfaces": ["VideoCamera", "Camera", "Intercom"]}, ["cam1"]),
        ({"type": "Doorbell"}, ["cam1"]),
        ({"pluginId": "@scrypted/onvif"}, ["cam1"]),
        # Nothing that decides its entities, though they still have to refresh.
        ({"name": "Renamed", "room": "Attic"}, []),
    ],
)
async def test_descriptor_change_runs_discovery_again(
    hass, entry, fake_sdk, change, announced
):
    """A change to what decides a device's entities announces the device again."""
    client = ScryptedClient(hass, entry)
    await client.async_connect()
    new = record_new_devices(hass, entry)
    updates = []

    @callback
    def _record_update(details, value):
        updates.append((details, value))

    async_dispatcher_connect(
        hass, SIGNAL_DEVICE_UPDATE.format(entry.entry_id, "cam1"), _record_update
    )
    await fake_sdk.update_device("cam1", **change)
    assert new == announced
    assert updates == [({}, None)]
    # Sent again unchanged, as scrypted does for any other field.
    await fake_sdk.update_device("cam1", **change)
    assert new == announced
    await client.async_disconnect()


async def test_deleted_device_refreshes_its_entities(hass, entry, fake_sdk):
    """Deleting a device announces nothing but lets its entities find it gone."""
    client = ScryptedClient(hass, entry)
    await client.async_connect()
    new = record_new_devices(hass, entry)
    updates = []

    @callback
    def _record_update(details, value):
        updates.append("cam1" in client.device_ids)

    async_dispatcher_connect(
        hass, SIGNAL_DEVICE_UPDATE.format(entry.entry_id, "cam1"), _record_update
    )
    await fake_sdk.update_device("cam1")
    assert new == []
    assert updates == [False]
    await client.async_disconnect()


@pytest.mark.parametrize("first_lookup", [True, False])
async def test_abandoned_call_does_not_break_the_ones_after_it(
    hass, entry, first_lookup
):
    """A caller that gives up must not cancel the call inside the SDK.

    Runs against the SDK itself: a cancelled call would end its cleanup when
    the connection closes, and a cancelled first lookup would stay cached.
    """
    client = ScryptedClient(hass, entry)
    server, peer = linked_rpc_peers()
    test_done = asyncio.Event()

    class _Camera:
        async def takePicture(self, options):
            await test_done.wait()

    class _Api:
        async def getDeviceById(self, device_id):
            return _Camera()

    server.params["api"] = _Api()
    manager = SystemManager(
        await peer.getParam("api"), {"cam1": {"name": {"value": "Cam"}}}
    )
    camera = manager.getDeviceById("cam1")
    calls = []
    if not first_lookup:
        calls.append(asyncio.ensure_future(client.async_call(camera.takePicture({}))))
        await asyncio.sleep(0.01)

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0 if first_lookup else 0.01):
            await client.async_call(camera.takePicture({}))
    calls.append(asyncio.ensure_future(client.async_call(camera.takePicture({}))))
    await asyncio.sleep(0.01)
    assert not any(call.done() for call in calls)

    peer.kill("connection closed")
    async with asyncio.timeout(1):
        for call in calls:
            with pytest.raises(Exception, match="connection closed"):
                await call
    test_done.set()
    await asyncio.sleep(0.01)


async def test_call_ends_with_the_entry(hass, entry, caplog):
    """Unloading ends a call with an error, not by cancelling who made it."""
    client = ScryptedClient(hass, entry)
    never = asyncio.Event()
    call = asyncio.ensure_future(client.async_call(never.wait()))
    await asyncio.sleep(0)
    await entry._async_process_on_unload(hass)
    with pytest.raises(hub_module.ScryptedConnectionError):
        await call


async def test_failure_of_an_abandoned_call_is_not_logged(hass, entry, caplog):
    """Nobody waits for the call any more, so its error is nobody's business."""
    client = ScryptedClient(hass, entry)
    fail = asyncio.Event()

    async def _fails():
        await fail.wait()
        raise RuntimeError("late")

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0):
            await client.async_call(_fails())
    unhandled = Mock()
    hass.loop.set_exception_handler(unhandled)
    fail.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    gc.collect()
    unhandled.assert_not_called()
