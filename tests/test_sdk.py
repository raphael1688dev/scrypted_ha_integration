"""Tests for the connection to a scrypted server."""

from unittest.mock import AsyncMock, patch

import pytest

from custom_components.scrypted.http import async_get_scrypted_session
from custom_components.scrypted.sdk import async_connect_sdk

CONNECT = "custom_components.scrypted.sdk.connect_scrypted_client"


async def test_connection_settings(hass):
    """What the SDK leaves to its caller, or gets wrong for Home Assistant."""
    with patch(CONNECT, AsyncMock()) as connect:
        await async_connect_sdk(hass, "192.0.2.5", "user", "secret")
    assert connect.await_args.args[1:] == ("https://192.0.2.5:10443", "user", "secret")
    # No cookies: another user's login must not decide who the integration is.
    assert connect.await_args.kwargs["login_session"] is async_get_scrypted_session(
        hass
    )
    transport = connect.await_args.kwargs["transport"]
    # A 12 megapixel picture is one message above aiohttp's limit of 4 MiB.
    assert transport.eio.websocket_extra_options["max_msg_size"] >= 32 * 1024 * 1024
    # Ctrl-C has to keep stopping Home Assistant.
    assert not transport.eio.handle_sigint
    await transport.close()


async def test_failed_connection_leaves_nothing_open(hass):
    """The session made for a connection is closed when connecting fails."""
    with (
        patch(CONNECT, AsyncMock(side_effect=TimeoutError)) as connect,
        pytest.raises(TimeoutError),
    ):
        await async_connect_sdk(hass, "192.0.2.5", "user", "secret")
    assert connect.await_args.kwargs["transport"].eio.http.closed
