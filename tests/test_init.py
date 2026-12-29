"""Tests for the Scrypted integration setup logic."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientResponseError, DummyCookieJar, ServerDisconnectedError
import pytest
from pytest_homeassistant.common import MockConfigEntry
from scrypted_sdk import ScryptedConnectionError

from homeassistant.components.lovelace.const import DOMAIN as LL_DOMAIN
from homeassistant.components.lovelace.resources import (
    ResourceStorageCollection,
    ResourceYAMLCollection,
)
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import (
    CONF_HOST,
    CONF_ICON,
    CONF_ID,
    CONF_NAME,
    CONF_URL,
    CONF_USERNAME,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components import scrypted
from custom_components.scrypted import http
from custom_components.scrypted.const import (
    CONF_AUTO_REGISTER_RESOURCES,
    CONF_ENABLE_ENTITIES,
    CONF_REGISTERED_RESOURCES,
    CONF_SCRYPTED_NVR,
    DOMAIN,
)
from tests.conftest import setup_entry
from tests.const import EXAMPLE_HOST


class FakeStorageResources(ResourceStorageCollection):
    """Storage-backed fake resources used in tests."""

    def __init__(self, items: list[dict] | None = None) -> None:
        self._items = list(items or [])
        self.loaded = False
        self.created: list[dict] = []
        self.deleted: list[int] = []

    async def async_load(self):
        self.loaded = True

    def async_items(self):
        return list(self._items)

    async def async_create_item(self, data):
        item_id = len(self._items) + 1
        item = {CONF_ID: item_id, **data}
        self._items.append(item)
        self.created.append(item)
        return item

    async def async_delete_item(self, resource_id):
        self._items = [item for item in self._items if item[CONF_ID] != resource_id]
        self.deleted.append(resource_id)

    async def async_update_item(self, resource_id, data):
        for item in self._items:
            if item[CONF_ID] == resource_id:
                item.update(data)
                return item
        raise KeyError(resource_id)


class FakeYAMLResources(ResourceYAMLCollection):
    """YAML-backed fake resources used in tests."""

    def __init__(self, items: list[dict] | None = None) -> None:
        super().__init__(items or [])
        self.deleted: list[int] = []


def test_get_card_resource_definitions():
    """One module per entry, keyed by entry ID: it loads the script and CSS."""
    assert scrypted._get_card_resource_definitions("entry") == [
        ("module", "/api/scrypted/entry/nvr-cards.js")
    ]


async def test_register_no_lovelace_data_is_noop(hass):
    """Test case for test_register_no_lovelace_data_is_noop."""
    await scrypted._async_register_lovelace_resource(hass, "entry")
    assert scrypted._RESOURCE_TRACKER not in hass.data


async def test_register_storage_creates_resources(hass):
    """Test case for test_register_storage_creates_resources."""
    resources = FakeStorageResources()
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)
    await scrypted._async_register_lovelace_resource(hass, "entry")
    tracker = hass.data[scrypted._RESOURCE_TRACKER]
    assert set(tracker["entry"]) == {"/api/scrypted/entry/nvr-cards.js"}
    assert resources.loaded
    assert len(resources.created) == 1


async def test_register_storage_skips_existing(hass):
    """Test case for test_register_storage_skips_existing."""
    resources = FakeStorageResources(
        [{CONF_ID: 1, CONF_URL: "/api/scrypted/entry/nvr-cards.js", "type": "module"}]
    )
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)
    await scrypted._async_register_lovelace_resource(hass, "entry")
    assert scrypted._RESOURCE_TRACKER not in hass.data
    assert not resources.created


async def test_register_yaml_warns(hass, caplog):
    """Test case for test_register_yaml_warns."""
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=FakeYAMLResources())
    await scrypted._async_register_lovelace_resource(hass, "entry")
    assert scrypted._RESOURCE_TRACKER not in hass.data
    assert "can't automatically be registered" in caplog.text


LEGACY_BASE = "/api/scrypted/{}/endpoint/@scrypted/nvr/assets/web-components"


def _legacy_resources(token: str, first_id: int = 1) -> list[dict]:
    base = LEGACY_BASE.format(token)
    return [
        {CONF_ID: first_id, CONF_URL: f"{base}.js", "type": "module"},
        {CONF_ID: first_id + 1, CONF_URL: f"{base}.css", "type": "css"},
    ]


def _token_entry(hass) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="Scrypted")
    entry.add_to_hass(hass)
    return entry


async def test_migrate_legacy_resources_moves_the_script_and_drops_the_css(hass):
    """The token URLs become the entry's single cards module."""
    entry = _token_entry(hass)
    resources = FakeStorageResources(
        _legacy_resources("tok") + _legacy_resources("other", first_id=3)
    )
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)

    await scrypted._async_migrate_legacy_card_resources(hass, entry, "tok")

    assert resources.loaded
    assert resources.deleted == [2]
    urls = [item[CONF_URL] for item in resources.async_items()]
    # Another entry's copy is that entry's to move.
    assert urls == [
        f"/api/scrypted/{entry.entry_id.lower()}/nvr-cards.js",
        f"{LEGACY_BASE.format('other')}.js",
        f"{LEGACY_BASE.format('other')}.css",
    ]
    assert resources.async_items()[0]["res_type"] == "module"


async def test_migrate_legacy_resources_next_to_the_new_module(hass):
    """With the module already registered, the token URLs just go."""
    entry = _token_entry(hass)
    resources = FakeStorageResources(
        [{CONF_ID: 9, CONF_URL: f"/api/scrypted/{entry.entry_id.lower()}/nvr-cards.js"}]
        + _legacy_resources("tok")
    )
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)

    await scrypted._async_migrate_legacy_card_resources(hass, entry, "tok")

    assert sorted(resources.deleted) == [1, 2]
    assert [item[CONF_ID] for item in resources.async_items()] == [9]


async def test_migrate_legacy_resources_in_yaml_warns_without_the_token(hass, caplog):
    """YAML resources can't be edited: the log names the replacement, not the token."""
    entry = _token_entry(hass)
    hass.data[LL_DOMAIN] = SimpleNamespace(
        resources=FakeYAMLResources(_legacy_resources("secret-token"))
    )

    await scrypted._async_migrate_legacy_card_resources(hass, entry, "secret-token")

    assert f"/api/scrypted/{entry.entry_id.lower()}/nvr-cards.js" in caplog.text
    assert "change that Scrypted user's password" in caplog.text
    assert "secret-token" not in caplog.text


@pytest.mark.parametrize(
    "lovelace",
    [
        None,
        SimpleNamespace(resources=None),
        SimpleNamespace(resources=FakeStorageResources()),
    ],
)
async def test_migrate_legacy_resources_without_any_is_a_noop(hass, caplog, lovelace):
    """No Lovelace, no resources or no legacy copies: nothing to do or log."""
    entry = _token_entry(hass)
    if lovelace is not None:
        hass.data[LL_DOMAIN] = lovelace

    await scrypted._async_migrate_legacy_card_resources(hass, entry, "tok")

    assert "Moved the Scrypted card resources" not in caplog.text


def test_get_card_resource_definitions_lowercases_entry_id():
    """Regression: the NVR UI derives the lowercase panel path from this URL."""
    entry = MockConfigEntry(domain=DOMAIN)
    assert entry.entry_id == entry.entry_id.upper()
    assert scrypted._get_card_resource_definitions(entry.entry_id) == [
        ("module", f"/api/scrypted/{entry.entry_id.lower()}/nvr-cards.js")
    ]


async def test_migrate_moves_a_capitalized_entry_url(hass):
    """1.0.7 registered the module under the uppercase entry ID; it moves."""
    entry = _token_entry(hass)
    resources = FakeStorageResources(
        [
            {CONF_ID: 1, CONF_URL: f"/api/scrypted/{entry.entry_id}/nvr-cards.js"},
            # Another entry's copy stays as it is.
            {CONF_ID: 2, CONF_URL: "/api/scrypted/OTHER/nvr-cards.js"},
        ]
    )
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)

    await scrypted._async_migrate_legacy_card_resources(hass, entry, "tok")

    assert not resources.deleted
    assert [item[CONF_URL] for item in resources.async_items()] == [
        f"/api/scrypted/{entry.entry_id.lower()}/nvr-cards.js",
        "/api/scrypted/OTHER/nvr-cards.js",
    ]


async def test_migrate_drops_a_capitalized_copy_next_to_the_lowercase_one(hass):
    """With the lowercase module present, the capitalized copy just goes."""
    entry = _token_entry(hass)
    lower = f"/api/scrypted/{entry.entry_id.lower()}/nvr-cards.js"
    resources = FakeStorageResources(
        [
            {CONF_ID: 1, CONF_URL: lower},
            {CONF_ID: 2, CONF_URL: f"/api/scrypted/{entry.entry_id}/nvr-cards.js"},
        ]
    )
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)

    await scrypted._async_migrate_legacy_card_resources(hass, entry, "tok")

    assert resources.deleted == [2]
    assert [item[CONF_URL] for item in resources.async_items()] == [lower]


async def test_migrate_capitalized_yaml_resource_warns(hass, caplog):
    """YAML can't be edited: the log names the lowercase URL to use instead."""
    entry = _token_entry(hass)
    hass.data[LL_DOMAIN] = SimpleNamespace(
        resources=FakeYAMLResources(
            [{CONF_ID: 1, CONF_URL: f"/api/scrypted/{entry.entry_id}/nvr-cards.js"}]
        )
    )

    await scrypted._async_migrate_legacy_card_resources(hass, entry, "tok")

    assert "uses the entry ID in capitals" in caplog.text
    assert f"/api/scrypted/{entry.entry_id.lower()}/nvr-cards.js" in caplog.text


async def test_setup_entry_migrates_legacy_resources(
    hass,
    caplog,
    mock_sync_card,
    mock_register_built_in_panel,
    mock_forward_entry_setups,
):
    """Setup moves the entry's token URLs, whether it registers resources or not."""
    resources = FakeStorageResources(_legacy_resources("token"))
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)
    caplog.set_level(logging.INFO)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Scrypted",
        data={CONF_HOST: EXAMPLE_HOST, CONF_USERNAME: "user"},
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_ENABLE_ENTITIES: False,
        },
    )
    entry.add_to_hass(hass)

    assert await scrypted.async_setup_entry(hass, entry)

    assert [item[CONF_URL] for item in resources.async_items()] == [
        f"/api/scrypted/{entry.entry_id.lower()}/nvr-cards.js"
    ]
    assert "Moved the Scrypted card resources for Scrypted" in caplog.text


async def test_unregister_storage_removes_resources(hass):
    """Test case for test_unregister_storage_removes_resources."""
    base = "/api/scrypted/tok/endpoint/@scrypted/nvr/assets/web-components"
    resources = FakeStorageResources(
        [
            {CONF_ID: 10, CONF_URL: f"{base}.js"},
            {CONF_ID: 11, CONF_URL: f"{base}.css"},
        ]
    )
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)
    hass.data[scrypted._RESOURCE_TRACKER] = {"entry": {f"{base}.js", f"{base}.css"}}
    await scrypted._async_unregister_lovelace_resource(hass, "entry")
    assert set(resources.deleted) == {10, 11}
    assert scrypted._RESOURCE_TRACKER not in hass.data


async def test_unregister_empty_tracked_urls_cleans_tracker(hass):
    """Test case for test_unregister_empty_tracked_urls_cleans_tracker."""
    hass.data[scrypted._RESOURCE_TRACKER] = {"entry": set()}
    await scrypted._async_unregister_lovelace_resource(hass, "entry")
    assert scrypted._RESOURCE_TRACKER not in hass.data


async def test_unregister_without_lovelace_data_cleans_tracker(hass):
    """Test case for test_unregister_without_lovelace_data_cleans_tracker."""
    hass.data[scrypted._RESOURCE_TRACKER] = {"entry": {"/missing"}}
    await scrypted._async_unregister_lovelace_resource(hass, "entry")
    assert scrypted._RESOURCE_TRACKER not in hass.data


async def test_unregister_without_tracker_is_noop(hass):
    """Test case for test_unregister_without_tracker_is_noop."""
    await scrypted._async_unregister_lovelace_resource(hass, "entry")
    assert scrypted._RESOURCE_TRACKER not in hass.data


async def test_unregister_logs_missing_resources(hass, caplog):
    """Test case for test_unregister_logs_missing_resources."""
    base = "/api/scrypted/tok/endpoint/@scrypted/nvr/assets/web-components"
    resources = FakeStorageResources([{CONF_ID: 10, CONF_URL: f"{base}.js"}])
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)
    hass.data[scrypted._RESOURCE_TRACKER] = {"entry": {f"{base}.js", f"{base}.css"}}
    await scrypted._async_unregister_lovelace_resource(hass, "entry")
    assert resources.deleted == [10]
    assert "was not found" in caplog.text


async def test_unregister_yaml_resources_skip_deletion(hass):
    """Test case for test_unregister_yaml_resources_skip_deletion."""
    base = "/api/scrypted/tok/endpoint/@scrypted/nvr/assets/web-components"
    resources = FakeYAMLResources(
        [
            {CONF_ID: 10, CONF_URL: f"{base}.js"},
            {CONF_ID: 11, CONF_URL: f"{base}.css"},
        ]
    )
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)
    hass.data[scrypted._RESOURCE_TRACKER] = {"entry": {f"{base}.js", f"{base}.css"}}
    await scrypted._async_unregister_lovelace_resource(hass, "entry")
    assert not resources.deleted


async def test_async_setup_without_domain_config(
    hass, mock_scrypted_view, mock_sync_card
):
    """The proxy and the bundled card are there before any entry is set up."""
    registered = []
    hass.http = SimpleNamespace(register_view=registered.append)
    with patch.object(scrypted, "async_register_card", AsyncMock()) as register_card:
        result = await scrypted.async_setup(hass, {})
    assert result is True
    # The session view and the proxy, which share one session store.
    session_view, proxy_view = registered
    assert isinstance(session_view, scrypted.ScryptedSessionView)
    assert proxy_view == "view"
    assert mock_scrypted_view.call_args.args[2] is session_view._sessions
    # One user's login cookie must not reach the next user's requests.
    session = mock_scrypted_view.call_args.args[1]
    assert isinstance(session.cookie_jar, DummyCookieJar)
    register_card.assert_awaited_once_with(hass)
    mock_sync_card.assert_awaited_once_with(hass)


async def test_async_setup_entry_registers_resources_and_panel(
    hass,
    mock_sync_card,
    mock_register_lovelace_resource,
    mock_register_built_in_panel,
    mock_forward_entry_setups,
    mock_async_reload,
):
    """Test case for test_async_setup_entry_registers_resources_and_panel."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: True,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    result = await scrypted.async_setup_entry(hass, entry)
    await hass.async_block_till_done()
    assert result is True
    mock_register_lovelace_resource.assert_awaited()
    mock_forward_entry_setups.assert_awaited()
    assert hass.data[DOMAIN][entry.entry_id] == entry
    assert entry.options[CONF_SCRYPTED_NVR] is False
    assert CONF_SCRYPTED_NVR not in entry.data
    assert not mock_async_reload.called


async def test_async_setup_entry_moves_auto_register_flag(
    hass,
    mock_sync_card,
    mock_register_lovelace_resource,
    mock_register_built_in_panel,
    mock_forward_entry_setups,
    mock_async_reload,
):
    """Test case for test_async_setup_entry_moves_auto_register_flag."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
            CONF_AUTO_REGISTER_RESOURCES: True,
            CONF_SCRYPTED_NVR: True,
        },
    )
    entry.add_to_hass(hass)
    result = await scrypted.async_setup_entry(hass, entry)
    # Migrated in place; setup carries on without a reload.
    assert result is True
    assert not mock_async_reload.called
    assert CONF_AUTO_REGISTER_RESOURCES not in entry.data
    assert CONF_SCRYPTED_NVR not in entry.data
    assert entry.options[CONF_AUTO_REGISTER_RESOURCES] is True
    assert entry.options[CONF_SCRYPTED_NVR] is True


async def test_async_setup_entry_without_data_requires_reauth(hass):
    """An entry with no stored credentials asks for reauthentication."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    with pytest.raises(ConfigEntryAuthFailed):
        await scrypted.async_setup_entry(hass, entry)


async def test_ensure_entry_options_no_changes(hass, mock_async_update_entry):
    """Test case for test_ensure_entry_options_no_changes."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_USERNAME: "user",
        },
        options={
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    changed = await scrypted._async_ensure_entry_options(hass, entry)
    assert changed is False
    mock_async_update_entry.assert_not_called()


async def test_ensure_entry_options_adds_defaults(hass, mock_async_update_entry):
    """Test case for test_ensure_entry_options_adds_defaults."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={},
    )
    entry.add_to_hass(hass)
    changed = await scrypted._async_ensure_entry_options(hass, entry)
    assert changed is True
    mock_async_update_entry.assert_called_once()
    # The panel's title and icon move to options; the connection stays in data.
    kwargs = mock_async_update_entry.call_args.kwargs
    assert kwargs["data"] == {CONF_HOST: EXAMPLE_HOST, CONF_USERNAME: "user"}
    assert kwargs["options"][CONF_NAME] == "Scrypted"
    assert kwargs["options"][CONF_ICON] == "mdi:test"


async def test_async_setup_entry_invalid_host_is_a_setup_error(
    hass, patch_retrieve_token
):
    """A malformed host cannot be fixed by reauth, which keeps the host."""

    async def _invalid_host(*args, **kwargs):
        raise http.InvalidHost("invalid Scrypted host")

    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_HOST: "a:b:c", CONF_USERNAME: "user"}
    )
    entry.add_to_hass(hass)
    with patch_retrieve_token(_invalid_host), pytest.raises(ConfigEntryError):
        await scrypted.async_setup_entry(hass, entry)


async def test_migrate_drops_host_unique_id_and_moves_token_sensor(hass):
    """1.2: no IP-based unique ID; the token sensor keyed by entry, orphans gone."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "1.2.3.4", CONF_USERNAME: "u", "password": "p"},
        options={CONF_NAME: "Scrypted", CONF_ICON: "mdi:memory"},
        unique_id="1_2_3_4",
        version=1,
        minor_version=1,
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    current = registry.async_get_or_create(
        "sensor", DOMAIN, "1.2.3.4", config_entry=entry, suggested_object_id="tok"
    )
    orphan = registry.async_get_or_create(
        "sensor", DOMAIN, "9.9.9.9", config_entry=entry, suggested_object_id="old"
    )
    device_sensor = registry.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_cam1_battery", config_entry=entry
    )

    assert await scrypted.async_migrate_entry(hass, entry)

    assert entry.unique_id is None
    assert entry.minor_version == 2
    assert registry.async_get(current.entity_id).unique_id == f"{entry.entry_id}_token"
    assert registry.async_get(orphan.entity_id) is None
    assert registry.async_get(device_sensor.entity_id) is not None


async def test_migrate_keeps_an_already_migrated_token_sensor(hass):
    """When the new unique ID exists, every legacy token sensor is an orphan."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_HOST: "1.2.3.4"}, version=1, minor_version=1
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    migrated = registry.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_token", config_entry=entry
    )
    legacy = registry.async_get_or_create(
        "sensor", DOMAIN, "1.2.3.4", config_entry=entry
    )

    assert await scrypted.async_migrate_entry(hass, entry)

    assert registry.async_get(migrated.entity_id) is not None
    assert registry.async_get(legacy.entity_id) is None


async def test_migrate_without_token_sensor_and_from_the_future(hass):
    """Nothing to move is fine; a newer major version is refused."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_HOST: "1.2.3.4"}, version=1, minor_version=1
    )
    entry.add_to_hass(hass)
    assert await scrypted.async_migrate_entry(hass, entry)
    assert entry.minor_version == 2
    # Already current: nothing changes.
    assert await scrypted.async_migrate_entry(hass, entry)

    future = MockConfigEntry(domain=DOMAIN, data={}, version=2)
    future.add_to_hass(hass)
    assert await scrypted.async_migrate_entry(hass, future) is False


async def test_async_setup_entry_handles_missing_token(hass, mock_retrieve_token_none):
    """An empty token means the login was not accepted."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    with pytest.raises(ConfigEntryAuthFailed):
        await scrypted.async_setup_entry(hass, entry)


async def test_async_setup_entry_rejected_login_requires_reauth(
    hass, mock_retrieve_token_error
):
    """Scrypted's 200-without-token reply to bad credentials asks for reauth."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    with pytest.raises(ConfigEntryAuthFailed):
        await scrypted.async_setup_entry(hass, entry)


@pytest.mark.parametrize(
    "error",
    [
        ClientResponseError(MagicMock(), (), status=500),
        # aiohttp's ContentTypeError for a reply that is not JSON.
        ClientResponseError(MagicMock(), (), status=200),
        ServerDisconnectedError(),
        TimeoutError(),
        ValueError("not JSON"),
    ],
)
async def test_async_setup_entry_transient_login_error_is_retried(
    hass, patch_retrieve_token, error
):
    """A login that fails for any reason but the credentials is retried.

    Home Assistant retries ConfigEntryNotReady. Anything else leaves the entry
    failed until someone reloads it, which a Scrypted that was only slow to
    start does not deserve, and none of these should ask for new credentials.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)

    async def _raise(*args, **kwargs):
        raise error

    with patch_retrieve_token(_raise), pytest.raises(ConfigEntryNotReady):
        await scrypted.async_setup_entry(hass, entry)


@pytest.mark.parametrize("status", [401, 403])
async def test_async_setup_entry_auth_error_requires_reauth(
    hass, patch_retrieve_token, status
):
    """HTTP 401/403 from token retrieval asks for reauthentication."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)

    async def _raise(*args, **kwargs):
        raise ClientResponseError(MagicMock(), (), status=status)

    with patch_retrieve_token(_raise), pytest.raises(ConfigEntryAuthFailed):
        await scrypted.async_setup_entry(hass, entry)


async def test_async_setup_entry_client_connector_error(
    hass, mock_retrieve_token_client_error
):
    """Test case for test_async_setup_entry_client_connector_error."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    with pytest.raises(ConfigEntryNotReady):
        await scrypted.async_setup_entry(hass, entry)


async def test_async_setup_entry_other_exception_propagates(
    hass, mock_retrieve_token_runtime_error
):
    """Test case for test_async_setup_entry_other_exception_propagates."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    with pytest.raises(RuntimeError):
        await scrypted.async_setup_entry(hass, entry)


async def test_async_unload_entry(
    hass, mock_unregister_lovelace_resource, mock_remove_panel
):
    """Test case for test_async_unload_entry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
    )
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = entry
    hass.data.setdefault(scrypted._RESOURCE_TRACKER, {})[entry.entry_id] = set()
    result = await scrypted.async_unload_entry(hass, entry)
    assert result is True
    mock_unregister_lovelace_resource.assert_awaited()
    assert f"{DOMAIN}_{entry.entry_id.lower()}" in mock_remove_panel.removed_panels
    assert DOMAIN not in hass.data


async def test_panel_registered_with_entry_id(
    hass, mock_sync_card, mock_register_built_in_panel, mock_forward_entry_setups
):
    """The panel's address holds the entry ID: browser history keeps it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    result = await scrypted.async_setup_entry(hass, entry)
    assert result is True
    assert (
        mock_register_built_in_panel.captured_kwargs["frontend_url_path"]
        == f"{DOMAIN}_{entry.entry_id.lower()}"
    )


async def test_panel_unregistered_with_entry_id(
    hass, mock_unregister_lovelace_resource, mock_remove_panel
):
    """The panel is unregistered under the same entry-based URL path."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
    )
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = entry
    result = await scrypted.async_unload_entry(hass, entry)
    assert result is True
    assert mock_remove_panel.removed_panels == [f"{DOMAIN}_{entry.entry_id.lower()}"]


async def test_panel_reload_uses_consistent_url_path(
    hass, mock_sync_card, mock_panel_lifecycle
):
    """Test that panel can be reloaded without 'Overwriting panel' errors.

    This verifies that both registration and unregistration use the same
    entry-based URL path, allowing clean reloads.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)

    # First setup
    result = await scrypted.async_setup_entry(hass, entry)
    assert result is True
    panel = f"{DOMAIN}_{entry.entry_id.lower()}"
    assert panel in mock_panel_lifecycle["registered"]

    # Unload
    result = await scrypted.async_unload_entry(hass, entry)
    assert result is True
    assert panel not in mock_panel_lifecycle["registered"]

    # Second setup (simulating reload) - should not raise ValueError
    result = await scrypted.async_setup_entry(hass, entry)
    assert result is True
    assert panel in mock_panel_lifecycle["registered"]


async def test_setup_entry_creates_client_and_unloads(hass):
    """Entities enabled: client connects on setup and disconnects on unload."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "host": "1.2.3.4",
            "username": "u",
            "password": "p",
            "name": "Scrypted",
            "icon": "mdi:memory",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: True,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    client = entry.runtime_data.client
    assert client is not None
    assert client.connected

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert client.connected is False


async def test_setup_entry_entities_disabled(hass):
    """Entities disabled: no client, panel-only setup still succeeds."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "host": "1.2.3.4",
            "username": "u",
            "password": "p",
            "name": "Scrypted",
            "icon": "mdi:memory",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.client is None


async def test_turning_entities_off_removes_the_devices(hass, fake_sdk):
    """Without entities no device stays behind, unavailable for ever."""
    entry = await setup_entry(hass)
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    other = MockConfigEntry(domain="other")
    other.add_to_hass(hass)
    other_device = device_registry.async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("other", "1")}
    )
    assert dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    assert er.async_entries_for_config_entry(entity_registry, entry.entry_id)

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_ENABLE_ENTITIES: False}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert not dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    assert not er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    assert device_registry.async_get(other_device.id) is not None


async def test_setup_entry_auth_error_starts_reauth(hass, patch_retrieve_token):
    """HTTP 401 from token retrieval leaves the entry failed with a reauth flow."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "example", CONF_USERNAME: "u"},
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)

    async def _raise(data, session):
        raise ClientResponseError(request_info=MagicMock(), history=(), status=401)

    with patch_retrieve_token(_raise):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]
    assert flows[0]["context"]["entry_id"] == entry.entry_id


async def test_setup_entry_not_ready_on_engineio_failure(hass):
    """engine.io connect failure raises ConfigEntryNotReady (setup retry)."""

    async def _fail(self):
        raise ScryptedConnectionError("nope")

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "1.2.3.4",
            CONF_USERNAME: "u",
            CONF_NAME: "Scrypted",
            CONF_ICON: "mdi:memory",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: True,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    with patch.object(scrypted.ScryptedClient, "async_connect", _fail):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_unload_entry_fails_when_platforms_fail(hass):
    """Unload aborts when platform unload fails."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "example"})
    entry.add_to_hass(hass)
    with patch.object(
        hass.config_entries,
        "async_unload_platforms",
        AsyncMock(return_value=False),
    ):
        assert await scrypted.async_unload_entry(hass, entry) is False


async def test_remove_config_entry_device(hass, fake_sdk):
    """Devices are only removable once scrypted stops exposing them."""
    entry = await setup_entry(hass)
    device_registry = dr.async_get(hass)
    hub = device_registry.async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    cam = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_cam1"), entry.entry_id
    )
    bell = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_bell1"), entry.entry_id
    )
    assert hub and cam and bell

    # hub and still-exposed devices are not removable
    assert not await scrypted.async_remove_config_entry_device(hass, entry, hub)
    assert not await scrypted.async_remove_config_entry_device(hass, entry, cam)

    # device gone from scrypted -> removable
    fake_sdk.systemManager.systemState.pop("cam1")
    assert await scrypted.async_remove_config_entry_device(hass, entry, cam)

    # device still in scrypted but type no longer in the allowlist -> removable
    fake_sdk.systemManager.systemState["bell1"]["type"]["value"] = "Vacuum"
    assert await scrypted.async_remove_config_entry_device(hass, entry, bell)


async def test_remove_config_entry_device_entities_disabled(hass, fake_sdk):
    """With entities disabled, any leftover device is removable."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "x"})
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(client=None)
    device_entry = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={
            ("other_domain", "irrelevant"),
            (DOMAIN, "other_entry_device"),
            (DOMAIN, f"{entry.entry_id}_ghost"),
        },
    )
    assert await scrypted.async_remove_config_entry_device(hass, entry, device_entry)


async def test_reload_prunes_devices_the_options_now_hide(hass, fake_sdk):
    """Narrowing the options removes devices scrypted still reports."""
    entry = await setup_entry(hass)  # Camera, Doorbell, Sensor
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    leak_identifier = (DOMAIN, f"{entry.entry_id}_leak1")
    leak = device_registry.async_get_device_by_identifier(
        leak_identifier, entry.entry_id
    )
    assert leak
    leak_entity_ids = [
        e.entity_id for e in er.async_entries_for_device(entity_registry, leak.id)
    ]
    assert leak_entity_ids

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "device_types": ["Camera", "Doorbell"]}
    )
    # The options flow reloads after saving; a direct update has to ask.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert (
        device_registry.async_get_device_by_identifier(leak_identifier, entry.entry_id)
        is None
    )
    assert not [e for e in leak_entity_ids if entity_registry.async_get(e)]
    # still-exposed devices and the hub survive
    assert device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_cam1"), entry.entry_id
    )
    assert device_registry.async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )


async def test_reload_prunes_devices_scrypted_no_longer_reports(hass, fake_sdk):
    """A device deleted in scrypted is removed on the next reload."""
    entry = await setup_entry(hass)
    device_registry = dr.async_get(hass)
    ghost = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={
            ("other_domain", "irrelevant"),
            (DOMAIN, "other_entry_device"),
            (DOMAIN, f"{entry.entry_id}_ghost"),
        },
    )

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert device_registry.async_get(ghost.id) is None
    # still-exposed devices and the hub survive
    assert device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_cam1"), entry.entry_id
    )
    assert device_registry.async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )


async def test_failed_reconnect_on_reload_prunes_nothing(hass, fake_sdk):
    """Without a fresh system state, no device is removed."""
    entry = await setup_entry(hass)
    device_registry = dr.async_get(hass)
    ghost = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{entry.entry_id}_ghost")},
    )

    with patch.object(
        scrypted.ScryptedClient,
        "async_connect",
        side_effect=ScryptedConnectionError("down"),
    ):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert device_registry.async_get(ghost.id) is not None


async def test_failed_connect_does_not_publish_entry(hass, mock_forward_entry_setups):
    """A setup that cannot connect leaves no proxy mapping behind."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: True,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)

    with (
        patch.object(
            scrypted.ScryptedClient,
            "async_connect",
            AsyncMock(side_effect=ScryptedConnectionError("nope")),
        ),
        pytest.raises(ConfigEntryNotReady),
    ):
        await scrypted.async_setup_entry(hass, entry)

    # The proxy view resolves entries through hass.data; an entry left there
    # would keep being served although it never loaded.
    assert not hass.data.get(DOMAIN)


async def test_panel_opts_out_of_automatic_safe_area_padding(
    hass, mock_sync_card, mock_register_built_in_panel, mock_forward_entry_setups
):
    """The panel handles safe-area insets itself, so HA must not also pad it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)

    assert await scrypted.async_setup_entry(hass, entry)

    # entrypoint.js sizes :host against the viewport and subtracts the insets
    # itself. If HA also padded the container the two boxes would disagree and
    # the bottom of the iframe would land off-screen on a device with a home
    # indicator.
    panel_custom = mock_register_built_in_panel.captured_kwargs["config"][
        "_panel_custom"
    ]
    assert panel_custom["handle_safe_area"] is True


async def test_panel_config_names_its_own_entry(
    hass, mock_sync_card, mock_register_built_in_panel, mock_forward_entry_setups
):
    """Each panel's config carries its entry's page, not a shared one."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: EXAMPLE_HOST,
            CONF_ICON: "mdi:test",
            CONF_NAME: "Scrypted",
            CONF_USERNAME: "user",
        },
        options={
            CONF_AUTO_REGISTER_RESOURCES: False,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: False,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)

    assert await scrypted.async_setup_entry(hass, entry)

    # All entries share the ha-panel-scrypted element, which reads this to
    # decide which entry's Scrypted page to show.
    config = mock_register_built_in_panel.captured_kwargs["config"]
    assert (
        config["iframe_url"]
        == f"/api/{DOMAIN}/{entry.entry_id.lower()}/entrypoint.html"
    )
    assert (
        config["_panel_custom"]["module_url"]
        == f"/api/{DOMAIN}/{entry.entry_id.lower()}/entrypoint.js"
    )
    # The Scrypted token appears nowhere a browser can see it.
    kwargs = mock_register_built_in_panel.captured_kwargs
    assert "token" not in repr(kwargs)


CARDS_URL = "/api/scrypted/{}/nvr-cards.js"


def _resource_entry(hass, *, auto_register, owned=None, entities=False):
    """Add an entry with the resource option set and, optionally, owned URLs."""
    data = {
        CONF_HOST: EXAMPLE_HOST,
        CONF_ICON: "mdi:test",
        CONF_NAME: "Scrypted",
        CONF_USERNAME: "user",
    }
    if owned is not None:
        data[CONF_REGISTERED_RESOURCES] = owned
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=data,
        options={
            CONF_AUTO_REGISTER_RESOURCES: auto_register,
            CONF_SCRYPTED_NVR: False,
            CONF_ENABLE_ENTITIES: entities,
            "device_types": ["Camera", "Doorbell"],
        },
    )
    entry.add_to_hass(hass)
    return entry


async def test_register_tracks_an_existing_resource_it_owns(hass):
    """A resource this integration registered before a restart is tracked again."""
    url = CARDS_URL.format("entry")
    resources = FakeStorageResources([{CONF_ID: 1, CONF_URL: url, "type": "module"}])
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)
    await scrypted._async_register_lovelace_resource(hass, "entry", [url])
    assert hass.data[scrypted._RESOURCE_TRACKER] == {"entry": {url}}
    assert not resources.created


async def test_auto_registered_resource_is_removed_after_a_restart(
    hass, mock_sync_card, mock_register_built_in_panel, mock_forward_entry_setups
):
    """The resource the integration added goes with the entry, restart or not.

    The tracker in hass.data is gone after a restart, when the resource is
    found already registered. The entry remembers that it is the
    integration's own, so unloading still removes it.
    """
    resources = FakeStorageResources()
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)
    entry = _resource_entry(hass, auto_register=True)
    url = CARDS_URL.format(entry.entry_id.lower())

    assert await scrypted.async_setup_entry(hass, entry)
    assert [item[CONF_URL] for item in resources.async_items()] == [url]
    assert entry.data[CONF_REGISTERED_RESOURCES] == [url]

    # A restart: nothing in memory, the resource and the entry data remain.
    hass.data.pop(scrypted._RESOURCE_TRACKER)
    hass.data.pop(DOMAIN)

    assert await scrypted.async_setup_entry(hass, entry)
    assert not resources.deleted
    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await scrypted.async_unload_entry(hass, entry)
    assert resources.async_items() == []


async def test_hand_registered_resource_is_never_claimed(
    hass, mock_sync_card, mock_register_built_in_panel, mock_forward_entry_setups
):
    """A resource the user registered is left alone and not recorded as owned."""
    entry = _resource_entry(hass, auto_register=True)
    url = CARDS_URL.format(entry.entry_id.lower())
    resources = FakeStorageResources([{CONF_ID: 1, CONF_URL: url, "type": "module"}])
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)

    assert await scrypted.async_setup_entry(hass, entry)
    assert CONF_REGISTERED_RESOURCES not in entry.data
    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await scrypted.async_unload_entry(hass, entry)
    assert not resources.deleted


async def test_turning_the_option_off_removes_an_owned_resource(
    hass, mock_sync_card, mock_register_built_in_panel, mock_forward_entry_setups
):
    """With the option off, a resource the integration left behind is removed."""
    entry = _resource_entry(hass, auto_register=False, owned=["placeholder"])
    url = CARDS_URL.format(entry.entry_id.lower())
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_REGISTERED_RESOURCES: [url]}
    )
    resources = FakeStorageResources([{CONF_ID: 1, CONF_URL: url, "type": "module"}])
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)

    assert await scrypted.async_setup_entry(hass, entry)
    assert resources.deleted == [1]
    assert CONF_REGISTERED_RESOURCES not in entry.data


@pytest.mark.parametrize("recorded", [True, False])
async def test_remove_entry_removes_its_resources(hass, recorded):
    """Removing an entry that is not loaded still removes its resources.

    With or without a record of who registered them: versions before 1.0.12
    kept none, and the URL answers nothing once the entry is gone.
    """
    entry = _resource_entry(hass, auto_register=True)
    url = CARDS_URL.format(entry.entry_id.lower())
    if recorded:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_REGISTERED_RESOURCES: [url]}
        )
    resources = FakeStorageResources(
        [
            {CONF_ID: 1, CONF_URL: url, "type": "module"},
            {CONF_ID: 2, CONF_URL: "/local/other.js", "type": "module"},
            {CONF_ID: 3, CONF_URL: CARDS_URL.format("other"), "type": "module"},
        ]
    )
    hass.data[LL_DOMAIN] = SimpleNamespace(resources=resources)

    await scrypted.async_remove_entry(hass, entry)
    assert resources.deleted == [1]
    assert scrypted._RESOURCE_TRACKER not in hass.data


async def test_setup_failing_after_the_connect_disconnects_the_client(
    hass, mock_sync_card, mock_panel_lifecycle
):
    """A setup that fails late leaves no client, proxy mapping or panel behind.

    Home Assistant does not unload an entry whose setup failed, so the client
    would stay connected, with its reconnect loop, next to the one the next
    attempt creates.
    """
    entry = _resource_entry(hass, auto_register=False, entities=True)
    clients = []
    real_connect = scrypted.ScryptedClient.async_connect

    async def _connect(self):
        clients.append(self)
        await real_connect(self)

    with (
        patch.object(scrypted.ScryptedClient, "async_connect", _connect),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(side_effect=RuntimeError("platform failed")),
        ),
        pytest.raises(RuntimeError),
    ):
        await scrypted.async_setup_entry(hass, entry)

    (client,) = clients
    assert client.connected is False
    assert client.sdk is None
    assert DOMAIN not in hass.data
    assert mock_panel_lifecycle["registered"] == []


async def test_setup_failing_before_publishing_keeps_other_entries(
    hass, mock_sync_card
):
    """A failure before the entry is published leaves another entry's mapping."""
    entry = _resource_entry(hass, auto_register=False, entities=True)
    hass.data[DOMAIN] = {"other": object()}
    with (
        patch.object(scrypted.dr, "async_get", side_effect=RuntimeError("boom")),
        patch.object(scrypted, "async_remove_panel") as remove_panel,
        pytest.raises(RuntimeError),
    ):
        await scrypted.async_setup_entry(hass, entry)
    assert list(hass.data[DOMAIN]) == ["other"]
    # Never published, so no panel of its own to remove.
    remove_panel.assert_not_called()
