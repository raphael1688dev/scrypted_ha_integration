"""Tests for the scrypted NVR clips media source."""

import asyncio
from datetime import timedelta
import json
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
import jwt
import pytest
from pytest_homeassistant.common import MockConfigEntry
from yarl import URL

from homeassistant.components import media_source
from homeassistant.components.http.auth import SIGN_QUERY_PARAM
from homeassistant.components.media_player import BrowseError
from homeassistant.components.media_source import Unresolvable
from homeassistant.components.stream import HLS_PROVIDER
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components import scrypted
from custom_components.scrypted import (
    http as scrypted_http,
    media_source as clip_source,
)
from custom_components.scrypted.const import (
    CONF_AUTO_REGISTER_RESOURCES,
    CONF_DEVICE_TYPES,
    CONF_ENABLE_ENTITIES,
    CONF_SCRYPTED_NVR,
    DOMAIN,
)
from tests.conftest import setup_entry, video_clip


def today_ms(hour=15, minute=42, second=7):
    """Epoch millis for a time within today's local day."""
    now = dt_util.now()
    stamp = now.replace(hour=hour, minute=minute, second=second, microsecond=0)
    return int(stamp.timestamp() * 1000)


async def setup_media_source(hass):
    """Set up a scrypted entry and the media_source component."""
    entry = await setup_entry(hass)
    assert await async_setup_component(hass, "media_source", {})
    return entry


async def resolve_clip(hass, entry, clip_id="clip1"):
    """Resolve one of today's clips of cam1."""
    day_id = dt_util.now().strftime("%Y-%m-%d")
    return await media_source.async_resolve_media(
        hass, f"media-source://scrypted/{entry.entry_id}/cam1/{day_id}/{clip_id}", None
    )


async def never_answers(*args):
    """Stand in for a call that scrypted leaves unanswered."""
    await asyncio.Event().wait()


async def test_browse_root_lists_eligible_cameras(hass, fake_sdk):
    """Browse root lists eligible cameras."""
    await setup_media_source(hass)
    root = await media_source.async_browse_media(hass, "media-source://scrypted")
    titles = [child.title for child in root.children]
    # cam1 has VideoClips; bell1/haimport1/others do not (or are excluded)
    assert titles == ["Front Door Cam"]
    assert root.children[0].can_expand and not root.children[0].can_play


async def test_browse_camera_lists_seven_days(hass, fake_sdk):
    """Browse camera lists seven days."""
    entry = await setup_media_source(hass)
    camera = await media_source.async_browse_media(
        hass, f"media-source://scrypted/{entry.entry_id}/cam1"
    )
    assert len(camera.children) == 7
    assert camera.children[0].title == "Today"
    assert camera.children[1].title == "Yesterday"


async def test_browse_day_lists_clips_with_one_rpc(hass, fake_sdk):
    """Browse day lists clips with one rpc."""
    entry = await setup_media_source(hass)
    device = fake_sdk.systemManager.getDeviceById("cam1")
    device.getVideoClips.return_value = [
        video_clip(
            "clip1", today_ms(15, 42, 7), detection_classes=["person", "motion"]
        ),
        video_clip("clip2", today_ms(9, 5, 0), detection_classes=[]),
    ]
    day_id = dt_util.now().strftime("%Y-%m-%d")
    day = await media_source.async_browse_media(
        hass, f"media-source://scrypted/{entry.entry_id}/cam1/{day_id}"
    )

    device.getVideoClips.assert_awaited_once()
    window = device.getVideoClips.await_args.args[0]
    start = dt_util.start_of_local_day()
    end = dt_util.start_of_local_day(start.date() + timedelta(days=1))
    assert window["startTime"] == int(start.timestamp() * 1000)
    # A local day is 23 or 25 hours across a DST change, so derive the end
    # rather than assuming 24 hours.
    assert window["endTime"] == int(end.timestamp() * 1000)

    assert [c.title for c in day.children] == [
        "3:42:07 PM — person, motion",
        "9:05:00 AM",
    ]
    clip = day.children[0]
    assert clip.can_play and not clip.can_expand
    # Keyed by entry, not token, and signed: <img> requests carry no HA auth.
    thumbnail = URL(clip.thumbnail)
    assert thumbnail.path == (
        f"/api/scrypted/{entry.entry_id.lower()}/endpoint/@scrypted/nvr/public/clip1.jpg"
    )
    assert set(thumbnail.query) == {SIGN_QUERY_PARAM}


async def test_day_window_spans_dst_transition(hass, fake_sdk):
    """Fall-back day in America/New_York is 25 hours; the window must cover all of it."""
    await hass.config.async_set_time_zone("America/New_York")
    entry = await setup_media_source(hass)
    device = fake_sdk.systemManager.getDeviceById("cam1")

    await media_source.async_browse_media(
        hass, f"media-source://scrypted/{entry.entry_id}/cam1/2026-11-01"
    )
    window = device.getVideoClips.await_args.args[0]
    assert window["endTime"] - window["startTime"] == 25 * 3600 * 1000


async def test_resolve_clip_with_resources(hass, fake_sdk):
    """A clip that comes with a link to its video is played from there."""
    entry = await setup_media_source(hass)
    device = fake_sdk.systemManager.getDeviceById("cam1")
    device.getVideoClips.return_value = [video_clip("clip1", today_ms())]

    play = await resolve_clip(hass, entry)
    url = URL(play.url)
    assert url.path == (
        f"/api/scrypted/{entry.entry_id.lower()}/endpoint/@scrypted/nvr/public/clip1.mp4"
    )
    assert set(url.query) == {SIGN_QUERY_PARAM}
    assert play.mime_type == "video/mp4"
    device.getVideoClip.assert_not_awaited()


async def test_cloud_links_are_left_alone(hass, fake_sdk):
    """Clips a camera's maker hosts are opened there, not through the proxy."""
    entry = await setup_media_source(hass)
    clip = video_clip("clip1", today_ms())
    clip["resources"] = {
        "video": {"href": "https://share.example/abc.mp4?Signature=a%2Bb%3D&Expires=1"},
        "thumbnail": {"href": "https://share.example/abc.jpg?Signature=c"},
    }
    device = fake_sdk.systemManager.getDeviceById("cam1")
    device.getVideoClips.return_value = [clip]

    play = await resolve_clip(hass, entry)
    assert play.url == clip["resources"]["video"]["href"]
    assert play.mime_type == "video/mp4"
    day_id = dt_util.now().strftime("%Y-%m-%d")
    day = await media_source.async_browse_media(
        hass, f"media-source://scrypted/{entry.entry_id}/cam1/{day_id}"
    )
    assert day.children[0].thumbnail == clip["resources"]["thumbnail"]["href"]


@pytest.mark.parametrize("href", ["https://[camera/1.mp4", "http://nas:99999/1", 5])
async def test_malformed_link_costs_only_what_it_leads_to(hass, fake_sdk, href):
    """One bad link hides neither its clip nor the others of the day."""
    entry = await setup_media_source(hass)
    clips = [video_clip("clip1", today_ms()), video_clip("clip2", today_ms())]
    clips[0]["resources"] = {"video": {"href": href}, "thumbnail": {"href": href}}
    device = fake_sdk.systemManager.getDeviceById("cam1")
    device.getVideoClips.return_value = clips

    day_id = dt_util.now().strftime("%Y-%m-%d")
    day = await media_source.async_browse_media(
        hass, f"media-source://scrypted/{entry.entry_id}/cam1/{day_id}"
    )
    assert [bool(clip.thumbnail) for clip in day.children] == [False, True]
    # Played like a clip without a link.
    fake_sdk.mediaManager.convertMediaObjectToBuffer.return_value = b"/endpoint/1.mp4"
    play = await resolve_clip(hass, entry)
    assert URL(play.url).path.endswith("/endpoint/1.mp4")


async def test_resolve_nvr_clip_plays_the_mp4_file(hass, fake_sdk):
    """A clip without a link is played from the MP4 file scrypted makes of it."""
    entry = await setup_media_source(hass)
    device = fake_sdk.systemManager.getDeviceById("cam1")
    clip = video_clip("clip1", 1700000000000, with_resources=False)
    # One with nothing but motion, whose ID lacks the duration.
    clip |= {"videoId": "1700000000000", "resources": NVR_THUMBNAIL}
    device.getVideoClips.return_value = [clip]
    to_buffer = fake_sdk.mediaManager.convertMediaObjectToBuffer
    to_buffer.return_value = bytearray(
        b"/endpoint/@scrypted/nvr/clip/12/1700000000000-30000-1.mp4"
    )

    play = await resolve_clip(hass, entry)
    device.getVideoClip.assert_awaited_once_with(
        json.dumps({"startTime": 1700000000000, "duration": clip["duration"]})
    )
    to_buffer.assert_awaited_once_with(
        device.getVideoClip.return_value, "text/x-local-uri"
    )
    assert URL(play.url).path == (
        f"/api/scrypted/{entry.entry_id.lower()}"
        "/endpoint/@scrypted/nvr/clip/12/1700000000000-30000-1.mp4"
    )
    assert play.mime_type == "video/mp4"
    fake_sdk.mediaManager.convertMediaObjectToJSON.assert_not_awaited()


@pytest.mark.parametrize(
    "to_buffer",
    [
        AsyncMock(side_effect=RuntimeError("no converter found")),
        # Scrypted core hosts what is not a video file too.
        AsyncMock(return_value=b"https://10.0.0.2:10443/endpoint/45/public/0a1b2c"),
    ],
)
async def test_resolve_clip_without_a_file_falls_back_to_a_stream(
    hass, fake_sdk, to_buffer
):
    """A clip scrypted has no video file of is streamed as HLS."""
    entry = await setup_media_source(hass)
    device = fake_sdk.systemManager.getDeviceById("cam1")
    device.getVideoClips.return_value = [
        video_clip("clip1", today_ms(), with_resources=False)
    ]
    fake_sdk.mediaManager.convertMediaObjectToBuffer = to_buffer

    fake_sdk.mediaManager.convertMediaObjectToJSON.return_value = {
        "url": "rtsp://127.0.0.1:1/x",
        "urls": ["rtsp://192.168.0.9:1/x"],
    }

    fake_stream = Mock()
    fake_stream.add_provider = Mock()
    fake_stream.start = AsyncMock()
    fake_stream.endpoint_url = Mock(return_value="/api/hls/xyz/master_playlist.m3u8")
    create_stream_mock = Mock(return_value=fake_stream)
    with patch(
        "custom_components.scrypted.media_source.create_stream", create_stream_mock
    ):
        play = await resolve_clip(hass, entry)

    device.getVideoClip.assert_awaited_once_with("clip1")
    fake_sdk.mediaManager.convertMediaObjectToJSON.assert_awaited_once()
    assert (
        fake_sdk.mediaManager.convertMediaObjectToJSON.await_args.args[1]
        == "x-scrypted/x-ffmpeg-input"
    )
    assert create_stream_mock.call_args.args[1] == "rtsp://192.168.0.9:1/x"
    fake_stream.add_provider.assert_called_once_with(HLS_PROVIDER)
    fake_stream.start.assert_awaited_once()
    # What the media browser's player accepts and can open.
    assert play.url == "/api/hls/xyz/playlist.m3u8"
    assert play.mime_type == "application/x-mpegURL"


async def test_resolve_clip_ffmpeg_input_without_urls_unresolvable(hass, fake_sdk):
    """Resolve clip ffmpeg input without urls unresolvable."""
    entry = await setup_media_source(hass)
    device = fake_sdk.systemManager.getDeviceById("cam1")
    device.getVideoClips.return_value = [
        video_clip("clip1", today_ms(), with_resources=False)
    ]

    fake_sdk.mediaManager.convertMediaObjectToJSON.return_value = {"container": "rtsp"}

    with pytest.raises(Unresolvable, match="clip1 has no playable stream"):
        await resolve_clip(hass, entry)


async def test_resolve_unknown_clip_unresolvable(hass, fake_sdk):
    """Resolve unknown clip unresolvable."""
    entry = await setup_media_source(hass)
    with pytest.raises(Unresolvable, match="ghost"):
        await resolve_clip(hass, entry, "ghost")


async def _fails(*args):
    raise RuntimeError("Unexpected token")


@pytest.mark.parametrize("get_video_clip", [_fails, never_answers])
async def test_resolve_clip_failure_is_unresolvable(hass, fake_sdk, get_video_clip):
    """A clip scrypted cannot find, or never answers for, says so in the browser."""
    entry = await setup_media_source(hass)
    device = fake_sdk.systemManager.getDeviceById("cam1")
    device.getVideoClips.return_value = [
        video_clip("clip1", today_ms(), with_resources=False)
    ]
    object.__setattr__(device, "getVideoClip", get_video_clip)
    with (
        patch.object(clip_source, "CLIP_TIMEOUT", 0.01),
        pytest.raises(Unresolvable, match="Could not load clip clip1"),
    ):
        await resolve_clip(hass, entry)


async def test_browse_day_does_not_wait_for_ever(hass, fake_sdk):
    """Clips that scrypted never lists are reported as an error."""
    entry = await setup_media_source(hass)
    device = fake_sdk.systemManager.getDeviceById("cam1")
    object.__setattr__(device, "getVideoClips", never_answers)
    day_id = dt_util.now().strftime("%Y-%m-%d")
    with (
        patch.object(clip_source, "CLIP_TIMEOUT", 0.01),
        pytest.raises(BrowseError, match="Could not load clips"),
    ):
        await media_source.async_browse_media(
            hass, f"media-source://scrypted/{entry.entry_id}/cam1/{day_id}"
        )


NVR_THUMBNAIL = {
    "thumbnail": {"href": "/endpoint/@scrypted/nvr/hotlink-ok/thumbnail/12/1700.jpg"}
}


@pytest.mark.parametrize(
    ("clip", "expected"),
    [
        # An NVR clip with nothing but motion: its ID lacks the duration.
        (
            {"videoId": "1700", "resources": NVR_THUMBNAIL},
            json.dumps({"startTime": 1700, "duration": 30000}),
        ),
        # One with detections has both in its ID.
        (
            {"videoId": '{"startTime":1700}', "resources": NVR_THUMBNAIL},
            '{"startTime":1700}',
        ),
        # Another plugin's ID is its own business.
        ({"videoId": "1700"}, "1700"),
        ({"videoId": "a/b.mp4", "resources": NVR_THUMBNAIL}, "a/b.mp4"),
        ({}, "clip1"),
    ],
)
def test_video_id(clip, expected):
    """The NVR's getVideoClip reads the start and duration from the ID."""
    clip = {"id": "clip1", "startTime": 1700, "duration": 30000, **clip}
    assert clip_source._video_id(clip) == expected


async def test_browse_errors(hass, fake_sdk):
    """Browse errors."""
    entry = await setup_media_source(hass)
    device = fake_sdk.systemManager.getDeviceById("cam1")
    day_id = dt_util.now().strftime("%Y-%m-%d")

    # RPC failure surfaces as BrowseError
    device.getVideoClips.side_effect = RuntimeError("boom")
    with pytest.raises(BrowseError):
        await media_source.async_browse_media(
            hass, f"media-source://scrypted/{entry.entry_id}/cam1/{day_id}"
        )

    # unknown device
    with pytest.raises(BrowseError):
        await media_source.async_browse_media(
            hass, f"media-source://scrypted/{entry.entry_id}/nope"
        )

    # disconnected client
    entry.runtime_data.client.sdk = None
    with pytest.raises(BrowseError):
        await media_source.async_browse_media(
            hass, f"media-source://scrypted/{entry.entry_id}/cam1"
        )
    entry.runtime_data.client.sdk = fake_sdk


async def test_malformed_clip_skipped(hass, fake_sdk):
    """Malformed clip skipped."""
    entry = await setup_media_source(hass)
    device = fake_sdk.systemManager.getDeviceById("cam1")
    good = video_clip("ok", today_ms())
    bad = video_clip("bad", today_ms())
    del bad["startTime"]
    device.getVideoClips.return_value = [good, bad]
    day_id = dt_util.now().strftime("%Y-%m-%d")
    day = await media_source.async_browse_media(
        hass, f"media-source://scrypted/{entry.entry_id}/cam1/{day_id}"
    )
    assert [c.identifier.rsplit("/", 1)[-1] for c in day.children] == ["ok"]


async def test_browse_unknown_device_within_day(hass, fake_sdk):
    """Browse unknown device within day."""
    entry = await setup_media_source(hass)
    day_id = dt_util.now().strftime("%Y-%m-%d")
    with pytest.raises(BrowseError):
        await media_source.async_browse_media(
            hass, f"media-source://scrypted/{entry.entry_id}/nope/{day_id}"
        )


async def test_browse_invalid_day(hass, fake_sdk):
    """Browse invalid day."""
    entry = await setup_media_source(hass)
    with pytest.raises(BrowseError):
        await media_source.async_browse_media(
            hass, f"media-source://scrypted/{entry.entry_id}/cam1/not-a-day"
        )


async def test_browse_unknown_entry(hass, fake_sdk):
    """Browse unknown entry."""
    await setup_media_source(hass)
    with pytest.raises(BrowseError):
        await media_source.async_browse_media(
            hass, "media-source://scrypted/ghost-entry"
        )


async def test_resolve_malformed_identifier(hass, fake_sdk):
    """Resolve malformed identifier."""
    entry = await setup_media_source(hass)
    with pytest.raises(media_source.Unresolvable):
        await media_source.async_resolve_media(
            hass, f"media-source://scrypted/{entry.entry_id}/cam1", None
        )


async def test_browse_root_with_multiple_entries_lists_entries(hass, fake_sdk):
    """Browse root with multiple entries lists entries."""
    entry1 = await setup_media_source(hass)

    async def _fake_retrieve(data, session):
        return "token2"

    entry2 = MockConfigEntry(
        domain=DOMAIN,
        data={
            "host": "5.6.7.8",
            "username": "u2",
            "password": "p2",
            "name": "Scrypted 2",
            "icon": "mdi:memory",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: True,
            CONF_DEVICE_TYPES: ["Camera", "Doorbell", "Sensor"],
        },
    )
    entry2.add_to_hass(hass)
    with patch.object(scrypted, "retrieve_token", _fake_retrieve):
        assert await hass.config_entries.async_setup(entry2.entry_id)
        await hass.async_block_till_done()

    root = await media_source.async_browse_media(hass, "media-source://scrypted")
    titles = {child.title for child in root.children}
    assert titles == {entry1.title, entry2.title}

    camera = await media_source.async_browse_media(
        hass, f"media-source://scrypted/{entry1.entry_id}"
    )
    assert [child.title for child in camera.children] == ["Front Door Cam"]


async def test_resolve_rpc_failure_is_unresolvable(hass, fake_sdk):
    """A failure while resolving surfaces as Unresolvable, not BrowseError."""
    entry = await setup_media_source(hass)
    device = fake_sdk.systemManager.getDeviceById("cam1")
    device.getVideoClips.side_effect = RuntimeError("rpc down")
    day_id = dt_util.now().strftime("%Y-%m-%d")

    with pytest.raises(Unresolvable):
        await media_source.async_resolve_media(
            hass,
            f"media-source://scrypted/{entry.entry_id}/cam1/{day_id}/clip1",
            None,
        )


async def test_resolve_empty_video_href_falls_back_to_stream(hass, fake_sdk):
    """An empty video href is not a playable URL and falls through to HLS."""
    entry = await setup_media_source(hass)
    device = fake_sdk.systemManager.getDeviceById("cam1")
    clip = video_clip("clip1", today_ms(15, 42, 7))
    clip["resources"]["video"]["href"] = ""
    clip.pop("videoId")
    device.getVideoClips.return_value = [clip]

    with patch(
        "custom_components.scrypted.media_source.create_stream"
    ) as mock_create_stream:
        stream = mock_create_stream.return_value
        stream.start = AsyncMock()
        stream.endpoint_url.return_value = "/api/hls/abc/master_playlist.m3u8"
        result = await resolve_clip(hass, entry)

    assert result.url == "/api/hls/abc/playlist.m3u8"
    # Missing videoId falls back to the clip id.
    device.getVideoClip.assert_awaited_once_with("clip1")
    # The stream must not outlive a session that never produces data.
    stream.add_provider.return_value.idle_timer.start.assert_called_once()


@pytest.mark.parametrize(
    ("origin", "query"),
    [
        ("", {}),
        # Links as other plugins and the NVR make them: absolute, with a query
        # that needs escaping, or with a size, which Home Assistant leaves out
        # of the signature.
        (
            "https://192.168.0.9:10443",
            {"params": '{"deviceId":"12","videoId":"a b&c+d#e%2F.mp4"}'},
        ),
        ("", {"detectionId": "7", "height": "512", "left": "1"}),
    ],
)
async def test_signed_media_urls_open_the_proxy(
    hass, fake_sdk, hass_client_no_auth, hass_ws_client, origin, query
):
    """Through the real server: signed media URLs need no bearer token.

    The thumbnail and the resolved clip URL each carry their own signature, so
    a browser or media player gets through, while the same path unsigned is
    refused.
    """
    entry = await setup_media_source(hass)
    device = fake_sdk.systemManager.getDeviceById("cam1")
    clip = video_clip("clip1", today_ms())
    for resource in clip["resources"].values():
        resource["href"] = str(URL(origin + resource["href"]).with_query(query))
    device.getVideoClips.return_value = [clip]
    day_id = dt_util.now().strftime("%Y-%m-%d")

    day = await media_source.async_browse_media(
        hass, f"media-source://scrypted/{entry.entry_id}/cam1/{day_id}"
    )
    thumbnail = day.children[0].thumbnail

    ws = await hass_ws_client(hass)
    await ws.send_json(
        {
            "id": 1,
            "type": "media_source/resolve_media",
            "media_content_id": (
                f"media-source://scrypted/{entry.entry_id}/cam1/{day_id}/clip1"
            ),
        }
    )
    resolved = await ws.receive_json()
    assert resolved["success"], resolved
    clip_url = resolved["result"]["url"]
    # Good for as long as the links Home Assistant signs, as a player asks for
    # more of a clip whenever it is resumed.
    claims = jwt.decode(
        URL(clip_url).query[SIGN_QUERY_PARAM], options={"verify_signature": False}
    )
    assert claims["exp"] - claims["iat"] == 24 * 60 * 60

    browser = await hass_client_no_auth()
    with patch.object(
        scrypted_http.ScryptedView,
        "_handle_request",
        # A fresh response each time: a sent one can't be sent again.
        AsyncMock(side_effect=lambda *_: web.Response(text="proxied")),
    ) as handle_request:
        for url in (thumbnail, clip_url):
            resp = await browser.get(url)
            assert resp.status == 200, url
        unsigned = await browser.get(URL(thumbnail).path)
    assert unsigned.status == 401
    assert handle_request.await_count == 2
    # The signature is Home Assistant's, not Scrypted's: it is not forwarded.
    for call in handle_request.await_args_list:
        assert dict(scrypted_http._upstream_query(call.args[0])) == query
