"""Selects: multi-choice settings from the official model (device.selects)."""

from __future__ import annotations

import logging

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import VD1Runtime
from .const import DOMAIN
from .coordinator import STATE
from .entity import VD1Entity

_LOGGER = logging.getLogger(__name__)
OPTIONS = "options"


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
        VD1Select(runtime, key)
        for key in sorted(device.selects)
        if (device.selects.get(key) or {}).get(OPTIONS)
    )


class VD1Select(VD1Entity, SelectEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, runtime: VD1Runtime, key: str) -> None:
        super().__init__(runtime.coordinator)
        self._runtime = runtime
        self._key = key
        self._attr_unique_id = f"{runtime.coordinator.device_id}_{key}"
        self._attr_translation_key = key
        self._attr_name = key.replace("_", " ").title()

    @property
    def options(self) -> list[str]:
        device = self.coordinator.data
        if device is None:
            return []
        entry = device.selects.get(self._key) or {}
        return [str(o) for o in (entry.get(OPTIONS) or [])]

    @property
    def current_option(self) -> str | None:
        device = self.coordinator.data
        if device is None:
            return None
        entry = device.selects.get(self._key) or {}
        state = entry.get(STATE)
        return None if state is None else str(state)

    async def async_select_option(self, option: str) -> None:
        device = self.coordinator.data
        if device is None:
            return
        await self._runtime.cloud.ha_manager.async_select_option(
            device, self._key, option
        )
        await self.coordinator.async_request_refresh()
