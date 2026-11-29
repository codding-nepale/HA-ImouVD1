"""Switches: the device settings the official model exposes (device.switches)."""

from __future__ import annotations

import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import VD1Runtime
from .const import DOMAIN
from .coordinator import STATE
from .entity import VD1Entity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime: VD1Runtime = hass.data[DOMAIN][entry.entry_id]
    device = runtime.coordinator.data
    if device is None:
        return
    async_add_entities(
        VD1Switch(runtime, key)
        for key in sorted(device.switches)
        if (device.switches.get(key) or {}).get(STATE) is not None
    )


class VD1Switch(VD1Entity, SwitchEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, runtime: VD1Runtime, key: str) -> None:
        super().__init__(runtime.coordinator)
        self._runtime = runtime
        self._key = key
        self._attr_unique_id = f"{runtime.coordinator.device_id}_{key}"
        self._attr_translation_key = key
        self._attr_name = key.replace("_", " ").title()

    @property
    def is_on(self) -> bool | None:
        device = self.coordinator.data
        if device is None:
            return None
        entry = device.switches.get(self._key) or {}
        state = entry.get(STATE)
        if isinstance(state, bool):
            return state
        if isinstance(state, (int, str)):
            return str(state) in ("1", "true", "True", "on")
        return None

    async def _set(self, enable: bool) -> None:
        device = self.coordinator.data
        if device is None:
            return
        await self._runtime.cloud.ha_manager.async_switch_operation(
            device, self._key, enable
        )
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set(False)
