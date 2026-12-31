"""Light entities for scrypted Light devices."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any

from scrypted_sdk import ScryptedInterface

from homeassistant.components.light import (
    ColorMode,
    LightEntity,
    LightEntityDescription,
    LightServiceArgument,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import (
    ScryptedDeviceEntity,
    ScryptedEntityDescriptionMixin,
    async_setup_scrypted_platform,
    exposed_device,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class ScryptedLightDescription(LightEntityDescription, ScryptedEntityDescriptionMixin):
    """Describes a scrypted light."""


LIGHT = ScryptedLightDescription(
    key="light",
    name=None,
    interface=ScryptedInterface.OnOff.value,
    state_property="on",
)


# State is pushed by scrypted and commands are independent RPC calls.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up scrypted lights."""
    client = config_entry.runtime_data.client

    def _discover(device_id: str) -> list[ScryptedLight]:
        device = exposed_device(client, device_id)
        if (
            device is None
            or device.type != "Light"
            or LIGHT.interface not in (device.interfaces or [])
        ):
            return []
        return [ScryptedLight(client, config_entry, device_id, LIGHT)]

    await async_setup_scrypted_platform(
        hass, config_entry, async_add_entities, _discover
    )


class ScryptedLight(ScryptedDeviceEntity, LightEntity):
    """OnOff/Brightness/color control for scrypted lights."""

    entity_description: ScryptedLightDescription

    def __init__(self, client, entry, device_id, description) -> None:
        """Initialize the light with color modes derived from its interfaces."""
        super().__init__(client, entry, device_id, description)
        device = client.sdk.systemManager.getDeviceById(device_id)
        interfaces = set(device.interfaces or [])
        modes: set[ColorMode] = set()
        if ScryptedInterface.ColorSettingHsv.value in interfaces:
            modes.add(ColorMode.HS)
        elif ScryptedInterface.ColorSettingRgb.value in interfaces:
            modes.add(ColorMode.RGB)
        if ScryptedInterface.ColorSettingTemperature.value in interfaces:
            modes.add(ColorMode.COLOR_TEMP)
        if not modes:
            modes = (
                {ColorMode.BRIGHTNESS}
                if ScryptedInterface.Brightness.value in interfaces
                else {ColorMode.ONOFF}
            )
        self._attr_supported_color_modes = modes
        self._has_level = ScryptedInterface.Brightness.value in interfaces
        self._level_in_color = ColorMode.HS in modes and not self._has_level

    # Declared here as well: Home Assistant only treats async_added_to_hass as
    # entity_id-change safe when the overriding class carries the hook itself.
    async_entity_id_changed = ScryptedDeviceEntity.async_entity_id_changed

    async def async_added_to_hass(self) -> None:
        """Subscribe to updates and ask for the color temperature range."""
        await super().async_added_to_hass()
        if ColorMode.COLOR_TEMP not in self._attr_supported_color_modes:
            return
        # Not awaited here: a light whose plugin does not answer would hold up
        # the lights after it, and the setup of the whole entry with them.
        self.entry.async_create_background_task(
            self.hass,
            self._async_fetch_kelvin_range(),
            name=f"scrypted_kelvin_{self.device_id}",
        )

    async def _async_fetch_kelvin_range(self) -> None:
        """Replace Home Assistant's default range by the light's own."""
        try:
            max_kelvin = round(
                await self.client.async_call(self.device.getTemperatureMaxK())
            )
            min_kelvin = round(
                await self.client.async_call(self.device.getTemperatureMinK())
            )
        except Exception:  # noqa: BLE001 - the default range stays
            _LOGGER.debug(
                "kelvin range fetch failed for %s", self.device_id, exc_info=True
            )
            return
        self._attr_max_color_temp_kelvin = max_kelvin
        self._attr_min_color_temp_kelvin = min_kelvin
        self.async_write_ha_state()

    @property
    def is_on(self) -> bool | None:
        """Return whether the light is on."""
        return self.raw_value

    @property
    def _hsv(self) -> dict:
        device = self.device
        return (device.hsv if device else None) or {}

    @property
    def _level(self) -> float | None:
        """Return the brightness in percent, as scrypted has it."""
        if self._level_in_color:
            value = self._hsv.get("v")
            return None if value is None else value * 100
        device = self.device
        return device.brightness if device else None

    @property
    def brightness(self) -> int | None:
        """Return the brightness on the 0-255 scale."""
        level = self._level
        return None if level is None else round(level * 255 / 100)

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the color temperature in kelvin."""
        device = self.device
        value = device.colorTemperature if device else None
        return None if value is None else round(value)

    @property
    def hs_color(self) -> tuple[float, float] | None:
        """Return the hue/saturation color, or None if not reported."""
        hsv = self._hsv
        if hsv.get("h") is None:
            return None
        return (hsv["h"], (hsv.get("s") or 0) * 100)

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        """Return the RGB color, or None if not reported."""
        device = self.device
        rgb = (device.rgb if device else None) or {}
        if rgb.get("r") is None:
            return None
        return (rgb["r"], rgb.get("g") or 0, rgb.get("b") or 0)

    @property
    def color_mode(self) -> ColorMode:
        """Return the active color mode, preferring color while saturated."""
        modes = self._attr_supported_color_modes
        if len(modes) == 1:
            return next(iter(modes))
        # temp + one color mode: report color while saturated, else temp
        if ColorMode.HS in modes:
            hs = self.hs_color
            saturated = bool(hs and hs[1])
        else:
            rgb = self.rgb_color
            saturated = bool(rgb and len(set(rgb)) > 1)
        if saturated:
            return ColorMode.HS if ColorMode.HS in modes else ColorMode.RGB
        return ColorMode.COLOR_TEMP

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the light and apply any requested brightness or color."""
        await self._async_device_command("turnOn")
        level = self._level
        hs_color = kwargs.get(LightServiceArgument.HS_COLOR)
        if LightServiceArgument.BRIGHTNESS in kwargs:
            # Never 0, which turns a light off.
            level = max(1, round(kwargs[LightServiceArgument.BRIGHTNESS] * 100 / 255))
            if self._has_level:
                await self._async_device_command("setBrightness", level)
            elif self._level_in_color and hs_color is None:
                # White if a tone of white follows, else the color it has.
                keep_color = LightServiceArgument.COLOR_TEMP_KELVIN not in kwargs
                hs_color = (keep_color and self.hs_color) or (0, 0)
        if hs_color is not None:
            # Many plugins take the value for the brightness, so it has to be
            # the level the light is at, not the value of its last color.
            value = min(level / 100, 1) if level else self._hsv.get("v") or 1
            await self._async_device_command(
                "setHsv", hs_color[0], hs_color[1] / 100, value
            )
        if LightServiceArgument.COLOR_TEMP_KELVIN in kwargs:
            await self._async_device_command(
                "setColorTemperature", kwargs[LightServiceArgument.COLOR_TEMP_KELVIN]
            )
        if LightServiceArgument.RGB_COLOR in kwargs:
            await self._async_device_command(
                "setRgb", *kwargs[LightServiceArgument.RGB_COLOR]
            )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the light."""
        await self._async_device_command("turnOff")
