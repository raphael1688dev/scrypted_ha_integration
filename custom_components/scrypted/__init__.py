"""The Scrypted integration."""

from collections.abc import Collection
from dataclasses import dataclass
import logging
import re

from aiohttp import ClientError, ClientResponseError
from scrypted_sdk import ScryptedConnectionError

from homeassistant.components.frontend import (
    async_register_built_in_panel,
    async_remove_panel,
)
from homeassistant.components.lovelace.const import (
    CONF_RESOURCE_TYPE_WS,
    DOMAIN as LL_DOMAIN,
)
from homeassistant.components.lovelace.resources import (
    ResourceStorageCollection,
    ResourceYAMLCollection,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_ICON,
    CONF_ID,
    CONF_NAME,
    CONF_URL,
    Platform,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.typing import ConfigType

from .card import async_register_card, async_sync_card
from .const import (
    CARDS_JS_FILENAME,
    CONF_AUTO_REGISTER_RESOURCES,
    CONF_DEVICE_TYPES,
    CONF_ENABLE_ENTITIES,
    CONF_REGISTERED_RESOURCES,
    CONF_SCRYPTED_NVR,
    DEFAULT_DEVICE_TYPES,
    DEFAULT_ICON,
    DEFAULT_NAME,
    DOMAIN,
)
from .entity import exposed_device
from .http import (
    InvalidAuth,
    InvalidHost,
    ScryptedSessions,
    ScryptedSessionView,
    ScryptedView,
    async_get_scrypted_session,
    proxy_entry_id,
    retrieve_token,
)
from .hub import ScryptedClient
from .sdk import get_base_url
from .sensor import async_migrate_token_sensor, token_sensor_unique_id


@dataclass
class ScryptedRuntimeData:
    """Objects for this config entry's lifetime."""

    token: str
    client: ScryptedClient | None
    # Registry id of the device representing the scrypted server. Device
    # entities link to it through via_device_id; None when entities are off.
    hub_device_id: str | None = None


PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.EVENT,
    Platform.FAN,
    Platform.LIGHT,
    Platform.LOCK,
    Platform.MEDIA_PLAYER,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.VACUUM,
]

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
_RESOURCE_TRACKER = f"{DOMAIN}_lovelace_resources"
# The NVR cards as registered before the proxy was keyed by entry: the script
# and stylesheet directly, under a URL holding the entry's Scrypted token.
_LEGACY_CARD_RESOURCE_URL = re.compile(
    rf"^/api/{DOMAIN}/(?P<token>[^/]+)"
    r"/endpoint/@scrypted/nvr/assets/web-components\.(?P<ext>js|css)$"
)
# The NVR cards module under any spelling of an entry ID. 1.0.7 registered it
# under the uppercase ID, which the NVR UI turns into a panel path that does
# not exist.
_CARD_RESOURCE_URL = re.compile(
    rf"^/api/{DOMAIN}/(?P<entry_id>[^/]+)/{re.escape(CARDS_JS_FILENAME)}$"
)
_OPTION_DEFAULTS = {
    # The sidebar panel's title and icon; entries before 1.0.2 kept them in data.
    CONF_NAME: DEFAULT_NAME,
    CONF_ICON: DEFAULT_ICON,
    CONF_AUTO_REGISTER_RESOURCES: False,
    CONF_SCRYPTED_NVR: False,
    CONF_ENABLE_ENTITIES: True,
    CONF_DEVICE_TYPES: DEFAULT_DEVICE_TYPES,
}


def _get_card_resource_definitions(entry_id: str) -> list[tuple[str, str]]:
    """Return the Lovelace resources that power the Scrypted NVR cards.

    One module: it loads the cards' script and stylesheet once the browser
    holds a proxy session (see nvr-cards.js). The URL uses the lowercased
    entry ID, like every browser-facing proxy URL; the Scrypted NVR UI
    derives the panel path from it.
    """
    return [("module", f"/api/{DOMAIN}/{proxy_entry_id(entry_id)}/{CARDS_JS_FILENAME}")]


def _format_yaml_resources(entry_id: str) -> str:
    """Return the card resources as configuration.yaml lines."""
    return "\n".join(
        f"  - url: {url}\n    type: {resource_type}"
        for resource_type, url in _get_card_resource_definitions(entry_id)
    )


async def _async_migrate_legacy_card_resources(
    hass: HomeAssistant, config_entry: ConfigEntry, token: str
) -> None:
    """Move this entry's NVR cards to their current URL.

    That covers the URLs that held its Scrypted token and the cards module
    under the uppercase entry ID that 1.0.7 registered. Runs for every entry,
    registering resources or not: a hand-registered copy needs moving just
    the same. A token URL's script becomes the cards module and its
    stylesheet goes, as the module loads it.
    """
    lovelace_data = hass.data.get(LL_DOMAIN)
    if not lovelace_data or not lovelace_data.resources:
        return
    resources: ResourceStorageCollection | ResourceYAMLCollection = (
        lovelace_data.resources
    )
    # Loads a storage collection on first use; YAML collections are static.
    await resources.async_get_info()
    ((resource_type, url),) = _get_card_resource_definitions(config_entry.entry_id)
    legacy = [
        (item, match["ext"])
        for item in resources.async_items()
        if (match := _LEGACY_CARD_RESOURCE_URL.match(item[CONF_URL]))
        and match["token"] == token
    ]
    capitalized = [
        (item, "js")
        for item in resources.async_items()
        if (match := _CARD_RESOURCE_URL.match(item[CONF_URL]))
        and item[CONF_URL] != url
        and proxy_entry_id(match["entry_id"]) == proxy_entry_id(config_entry.entry_id)
    ]
    if not legacy and not capitalized:
        return
    if isinstance(resources, ResourceYAMLCollection):
        if not legacy:
            _LOGGER.warning(
                "The Scrypted card resource in your Lovelace YAML for %s uses "
                "the entry ID in capitals, which breaks the NVR panel link. "
                "Replace it with:\n%s",
                config_entry.title,
                _format_yaml_resources(config_entry.entry_id),
            )
            return
        _LOGGER.warning(
            "The Scrypted card resources in your Lovelace YAML include the "
            "Scrypted login token for %s, which is no longer used. Replace "
            "them with:\n%s\nthen change that Scrypted user's password, "
            "which issues a new token",
            config_entry.title,
            _format_yaml_resources(config_entry.entry_id),
        )
        return
    present = any(item[CONF_URL] == url for item in resources.async_items())
    for item, ext in capitalized + legacy:
        if ext == "js" and not present:
            await resources.async_update_item(
                item[CONF_ID], {CONF_RESOURCE_TYPE_WS: resource_type, CONF_URL: url}
            )
            present = True
        else:
            await resources.async_delete_item(item[CONF_ID])
    _LOGGER.info(
        "Moved the Scrypted card resources for %s to %s", config_entry.title, url
    )


async def _async_remove_token_sensor(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Remove the retired token sensor and the token history it recorded.

    It published the Scrypted token as its state, so the recorder kept it.
    """
    entity_registry = er.async_get(hass)
    if not (
        entity_id := entity_registry.async_get_entity_id(
            Platform.SENSOR, DOMAIN, token_sensor_unique_id(config_entry)
        )
    ):
        return
    if hass.services.has_service("recorder", "purge_entities"):
        try:
            await hass.services.async_call(
                "recorder",
                "purge_entities",
                {"entity_id": [entity_id], "keep_days": 0},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning(
                "Could not purge the recorded history of %s: %s", entity_id, err
            )
    entity_registry.async_remove(entity_id)


async def _async_register_lovelace_resource(
    hass: HomeAssistant, entry_id: str, owned: Collection[str] = ()
) -> None:
    """Register the Lovelace resources used by the custom cards.

    We inspect the current Lovelace storage collection and only create entries for URLs
    that are missing. When an entry is auto-created we remember which URLs belong to the
    config entry so a later unload can tear down exactly the resources the integration added.

    owned holds the URLs this integration created in an earlier run (kept in
    the entry by _async_remember_resources): a resource found under one of
    them is still the integration's to remove, where any other existing one
    was registered by hand and is left alone.
    """
    lovelace_data = hass.data.get(LL_DOMAIN)
    if not lovelace_data or not lovelace_data.resources:
        return

    resources: ResourceStorageCollection | ResourceYAMLCollection = (
        lovelace_data.resources
    )
    # Loads a storage collection on first use; YAML collections are static.
    await resources.async_get_info()

    # Keep track of which URLs we created so we can cleanly undo only those later.
    tracker: dict[str, set[str]] = hass.data.setdefault(_RESOURCE_TRACKER, {})
    entry_tracker = tracker.setdefault(entry_id, set())

    for resource_type, resource_url in _get_card_resource_definitions(entry_id):
        # Skip creation when Home Assistant already has an entry for this URL.
        try:
            resource_id = next(
                data.get(CONF_ID)
                for data in resources.async_items()
                if data[CONF_URL] == resource_url
            )
        except StopIteration:
            if isinstance(resources, ResourceYAMLCollection):
                _LOGGER.warning(
                    "Scrypted Lovelace resource can't automatically be registered "
                    "because this Home Assistant instance manages resources via YAML. "
                    "Please register the following resource manually:\n"
                    "  - url: %s\n    type: %s",
                    resource_url,
                    resource_type,
                )
                continue

            data = await resources.async_create_item(
                {CONF_RESOURCE_TYPE_WS: resource_type, CONF_URL: resource_url}
            )
            entry_tracker.add(resource_url)
            _LOGGER.debug(
                "Registered Scrypted Lovelace resource (resource ID %s) for entry %s",
                data.get(CONF_ID),
                entry_id,
            )
        else:
            if resource_url in owned and not isinstance(
                resources, ResourceYAMLCollection
            ):
                entry_tracker.add(resource_url)
            _LOGGER.debug(
                "Scrypted Lovelace resource already registered with resource ID %s",
                resource_id,
            )

    if not entry_tracker:
        tracker.pop(entry_id, None)
    if not tracker:
        hass.data.pop(_RESOURCE_TRACKER, None)


@callback
def _async_remember_resources(
    hass: HomeAssistant, config_entry: ConfigEntry, forget: bool = False
) -> None:
    """Keep the URLs this integration registered in the entry.

    The tracker in hass.data does not outlive a restart. Without this record
    a resource found already registered after one could not be told from a
    hand-registered copy, and would stay behind when the option is turned off
    or the entry is removed.
    """
    tracked = (
        set()
        if forget
        else hass.data.get(_RESOURCE_TRACKER, {}).get(config_entry.entry_id, set())
    )
    if sorted(tracked) == list(config_entry.data.get(CONF_REGISTERED_RESOURCES, ())):
        return
    data = dict(config_entry.data)
    if tracked:
        data[CONF_REGISTERED_RESOURCES] = sorted(tracked)
    else:
        data.pop(CONF_REGISTERED_RESOURCES, None)
    hass.config_entries.async_update_entry(config_entry, data=data)


async def _async_remove_resources(
    hass: HomeAssistant, entry_id: str, urls: Collection[str]
) -> None:
    """Remove the Lovelace resources with these URLs, whether tracked or not."""
    hass.data.setdefault(_RESOURCE_TRACKER, {})[entry_id] = set(urls)
    await _async_unregister_lovelace_resource(hass, entry_id)


async def _async_unregister_lovelace_resource(
    hass: HomeAssistant, entry_id: str
) -> None:
    """Remove any Lovelace resources created for this entry.

    During unload we look up the URLs that were created while the entry was active and
    remove only those resources, leaving any manually registered URLs intact.
    """
    tracker: dict[str, set[str]] | None = hass.data.get(_RESOURCE_TRACKER)
    if not tracker or entry_id not in tracker:
        return

    tracked_urls = tracker.pop(entry_id)
    if not tracked_urls:
        if not tracker:
            hass.data.pop(_RESOURCE_TRACKER, None)
        return

    lovelace_data = hass.data.get(LL_DOMAIN)
    if not lovelace_data or not lovelace_data.resources:
        if not tracker:
            hass.data.pop(_RESOURCE_TRACKER, None)
        return

    resources: ResourceStorageCollection | ResourceYAMLCollection = (
        lovelace_data.resources
    )
    # Loads a storage collection on first use; YAML collections are static.
    await resources.async_get_info()

    for resource_url in tracked_urls:
        # Only delete resources that are still present and managed via storage.
        try:
            resource_id = next(
                data.get(CONF_ID)
                for data in resources.async_items()
                if data[CONF_URL] == resource_url
            )
        except StopIteration:
            _LOGGER.debug(
                "Scrypted resource %s was not found while unloading entry %s",
                resource_url,
                entry_id,
            )
            continue

        if isinstance(resources, ResourceYAMLCollection):
            _LOGGER.debug(
                "Resources switched to YAML mode after registration, skipping automatic removal for %s",
                resource_url,
            )
            continue

        await resources.async_delete_item(resource_id)
        _LOGGER.debug(
            "Removed Scrypted Lovelace resource (resource ID %s) for entry %s",
            resource_id,
            entry_id,
        )

    if not tracker:
        hass.data.pop(_RESOURCE_TRACKER, None)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the proxy view and the bundled card, shared by every config entry."""
    session = async_get_scrypted_session(hass)
    sessions = ScryptedSessions()
    hass.http.register_view(ScryptedSessionView(sessions))
    hass.http.register_view(ScryptedView(hass, session, sessions))
    await async_register_card(hass)
    # Not only once an entry is set up: after a reboot Scrypted can take
    # minutes to answer, and a page opened meanwhile never loads a module that
    # is added later, so its cards would stay broken until it is reloaded.
    await async_sync_card(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate an entry to the current config flow version.

    1.2 drops the host-based unique ID (Scrypted has no stable server ID, and
    an IP address is not one) and gives the token sensor a unique ID that does
    not change with the host.
    """
    if config_entry.version > 1:
        return False
    if config_entry.minor_version < 2:
        async_migrate_token_sensor(hass, config_entry)
        hass.config_entries.async_update_entry(
            config_entry, unique_id=None, minor_version=2
        )
    return True


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Set up a Scrypted config entry."""

    if not config_entry.data:
        # Entries created before credentials were stored have nothing to log
        # in with; the reauth flow collects them.
        raise ConfigEntryAuthFailed("Scrypted credentials are missing")

    # No listener reloads on this update: the entry is not loaded yet.
    await _async_ensure_entry_options(hass, config_entry)

    try:
        token = await retrieve_token(
            config_entry.data, async_get_scrypted_session(hass)
        )
    except InvalidHost as err:
        # Only reconfiguring the host can fix this; reauth keeps the host.
        raise ConfigEntryError(str(err)) from err
    except InvalidAuth as err:
        # Scrypted answers a rejected login with 200 and no token.
        raise ConfigEntryAuthFailed(str(err)) from err
    except ClientResponseError as err:
        if err.status in (401, 403):
            raise ConfigEntryAuthFailed(
                f"Scrypted authentication failed (HTTP {err.status})"
            ) from err
        # A server that is still starting, or a proxy in front of it, answers
        # with something other than the login reply. Retried, not reauth.
        raise ConfigEntryNotReady(
            f"Scrypted answered the login with HTTP {err.status}"
        ) from err
    except (ClientError, TimeoutError, ValueError) as err:
        # Unreachable, too slow, a dropped connection, or a reply that is not
        # JSON: none of these is about the credentials, and none is permanent.
        raise ConfigEntryNotReady(
            f"Could not log in to Scrypted ({type(err).__name__}). "
            "Is the Scrypted host down? Retrying."
        ) from err
    if not token:
        raise ConfigEntryAuthFailed("Scrypted returned an empty token")

    client: ScryptedClient | None = None
    if config_entry.options.get(CONF_ENABLE_ENTITIES, True):
        client = ScryptedClient(hass, config_entry)
        try:
            await client.async_connect()
        except ScryptedConnectionError as err:
            # Token retrieval succeeded so the server is up; engine.io failing
            # is unexpected — retry the whole entry setup.
            raise ConfigEntryNotReady(
                f"Scrypted engine.io connect failed: {err}"
            ) from err

    try:
        return await _async_finish_setup(hass, config_entry, token, client)
    except BaseException:
        # Home Assistant never unloads an entry whose setup failed, so what
        # setup started has to be undone here: a client left connected would
        # keep its reconnect loop and dispatch next to its successor's.
        await _async_abort_setup(hass, config_entry, client)
        raise


async def _async_abort_setup(
    hass: HomeAssistant, config_entry: ConfigEntry, client: ScryptedClient | None
) -> None:
    """Undo a setup that failed after the client connected."""
    if client is not None:
        await client.async_disconnect()
    entries = hass.data.get(DOMAIN, {})
    if entries.pop(config_entry.entry_id, None) is not None:
        # Published, so the panel may be registered too.
        async_remove_panel(hass, _panel_url_path(config_entry), warn_if_unknown=False)
    if not entries:
        hass.data.pop(DOMAIN, None)


async def _async_finish_setup(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    token: str,
    client: ScryptedClient | None,
) -> bool:
    """Set up everything that follows the login and the SDK connection."""
    hub_device_id: str | None = None
    device_registry = dr.async_get(hass)
    if client is None:
        # Entities are turned off, so the devices have nothing left to show.
        for device_entry in dr.async_entries_for_config_entry(
            device_registry, config_entry.entry_id
        ):
            device_registry.async_remove_device(device_entry.id)
    else:
        hub_device = device_registry.async_get_or_create(
            config_entry_id=config_entry.entry_id,
            identifiers={(DOMAIN, config_entry.entry_id)},
            manufacturer="Scrypted",
            name=config_entry.options[CONF_NAME],
            configuration_url=get_base_url(config_entry.data[CONF_HOST]),
        )
        hub_device_id = hub_device.id
        _async_prune_devices(hass, config_entry, client)

    # Published only once the login and the connection are done: the proxy
    # view resolves entries through this mapping. A failure from here on is
    # undone by _async_abort_setup, as a failed setup never reaches
    # async_unload_entry.
    hass.data.setdefault(DOMAIN, {})[config_entry.entry_id] = config_entry
    config_entry.runtime_data = ScryptedRuntimeData(
        token=token, client=client, hub_device_id=hub_device_id
    )

    await _async_remove_token_sensor(hass, config_entry)
    await _async_migrate_legacy_card_resources(hass, config_entry, token)
    owned = config_entry.data.get(CONF_REGISTERED_RESOURCES, ())
    if config_entry.options.get(CONF_AUTO_REGISTER_RESOURCES):
        await _async_register_lovelace_resource(hass, config_entry.entry_id, owned)
        _async_remember_resources(hass, config_entry)
    elif owned:
        # The option was turned off while the resources this integration
        # added were still registered.
        await _async_remove_resources(hass, config_entry.entry_id, owned)
        _async_remember_resources(hass, config_entry, forget=True)
    # On every (re)load: a separately installed card takes precedence.
    await async_sync_card(hass)

    custom_panel_config = {
        "name": "ha-panel-scrypted",
        # "embed_iframe": True,
        "trust_external": False,
        # The panel sizes itself against the viewport, so it has to own the
        # safe-area insets too. Without this HA also pads the panel container
        # and the two disagree, pushing the bottom of the iframe off-screen.
        "handle_safe_area": True,
        "module_url": (
            f"/api/{DOMAIN}/{proxy_entry_id(config_entry.entry_id)}/entrypoint.js"
        ),
    }

    panel_conf = {
        "_panel_custom": custom_panel_config,
        "version": "1.0.0",
        # Every entry shares one panel element, so the element reads which
        # entry's page to show from here rather than from its own source.
        "iframe_url": (
            f"/api/{DOMAIN}/{proxy_entry_id(config_entry.entry_id)}/entrypoint.html"
        ),
    }

    async_register_built_in_panel(
        hass,
        "custom",
        sidebar_title=config_entry.options[CONF_NAME],
        sidebar_icon=config_entry.options[CONF_ICON],
        frontend_url_path=_panel_url_path(config_entry),
        config=panel_conf,
        require_admin=False,
    )

    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)
    return True


def _panel_url_path(config_entry: ConfigEntry) -> str:
    """Return the panel's address; browser history keeps it, so no token."""
    return f"{DOMAIN}_{proxy_entry_id(config_entry.entry_id)}"


@callback
def _async_prune_devices(
    hass: HomeAssistant, config_entry: ConfigEntry, client: ScryptedClient
) -> None:
    """Remove devices that would no longer produce entities.

    That covers devices deleted in scrypted and devices the options now hide
    (an unselected type or an excluded plugin); either would otherwise linger
    as unavailable until deleted by hand. Scrypted keeps devices in its
    database while their plugin restarts or the camera is offline, so one
    missing from a fresh system state was deleted, and a recreated device gets
    a new id anyway. Runs only after a successful connect, which loads the
    whole system state, so a dropped connection never removes anything.
    """
    assert client.sdk is not None  # only called right after a connect
    device_registry = dr.async_get(hass)
    prefix = f"{config_entry.entry_id}_"
    for device_entry in dr.async_entries_for_config_entry(
        device_registry, config_entry.entry_id
    ):
        for domain, identifier in device_entry.identifiers:
            if domain != DOMAIN or not identifier.startswith(prefix):
                continue
            if exposed_device(client, identifier.removeprefix(prefix)) is None:
                device_registry.async_remove_device(device_entry.id)
            break


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow removing a device from the UI once scrypted stops exposing it.

    The hub device and any device that would still produce entities (present
    in the scrypted system state with an allowlisted type) stay protected.
    """
    # HA offers device removal regardless of entry state, and runtime_data only
    # exists while the entry is loaded.
    data = getattr(config_entry, "runtime_data", None)
    client = data.client if data else None
    prefix = f"{config_entry.entry_id}_"

    for domain, identifier in device_entry.identifiers:
        if domain != DOMAIN:
            continue
        if identifier == config_entry.entry_id:
            # The hub device representing the scrypted server itself.
            return False
        if not identifier.startswith(prefix):
            continue
        if exposed_device(client, identifier.removeprefix(prefix)) is not None:
            # Still exposed by the integration; deleting it would only have
            # it reappear on the next event or reload.
            return False
    return True


async def async_remove_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Remove the dashboard resources that load this entry's NVR cards.

    Unloading a loaded entry removes only those it has a record of adding.
    What is left goes here, whoever registered it: the ones added before 1.0.12
    carry no record, and the proxy answers nothing for a removed entry.
    """
    await _async_remove_resources(
        hass,
        config_entry.entry_id,
        [url for _, url in _get_card_resource_definitions(config_entry.entry_id)],
    )


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(
        config_entry, PLATFORMS
    )
    if not unload_ok:
        return False

    if (data := getattr(config_entry, "runtime_data", None)) and data.client:
        await data.client.async_disconnect()

    await _async_unregister_lovelace_resource(hass, config_entry.entry_id)

    hass.data[DOMAIN].pop(config_entry.entry_id)
    if not hass.data[DOMAIN]:
        hass.data.pop(DOMAIN)
    async_remove_panel(hass, _panel_url_path(config_entry))
    return True


async def _async_ensure_entry_options(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> bool:
    """Move option fields into options and ensure defaults exist."""
    data = dict(config_entry.data)
    options = dict(config_entry.options)
    changed = False

    for key, default in _OPTION_DEFAULTS.items():
        if key in data:
            if key not in options:
                options[key] = data[key]
            data.pop(key)
            changed = True

        if key not in options:
            options[key] = default
            changed = True

    if changed:
        hass.config_entries.async_update_entry(config_entry, data=data, options=options)

    return changed
