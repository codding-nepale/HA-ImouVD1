"""Capteur binaire : mouvement, via le push cloud. S'efface seul après délai."""

from __future__ import annotations

import logging

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from . import VD1Runtime
from .const import DOMAIN
from .entity import VD1Entity
from .push import SIGNAL_MOTION, _signal

_LOGGER = logging.getLogger(__name__)
MOTION_CLEAR_SECONDS = 20


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime: VD1Runtime = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([VD1Motion(runtime)])


class VD1Motion(VD1Entity, BinarySensorEntity):
    _attr_translation_key = "motion"
    _attr_device_class = BinarySensorDeviceClass.MOTION

    def __init__(self, runtime: VD1Runtime) -> None:
        super().__init__(runtime.coordinator)
        self._attr_unique_id = f"{runtime.coordinator.device_id}_motion"
        self._attr_is_on = False
        self._cancel_clear = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                _signal(SIGNAL_MOTION, self.coordinator.device_id),
                self._on_motion,
            )
        )

    @callback
    def _on_motion(self, payload: dict) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()
        if self._cancel_clear:
            self._cancel_clear()
        self._cancel_clear = async_call_later(
            self.hass, MOTION_CLEAR_SECONDS, self._clear
        )

    @callback
    def _clear(self, _now) -> None:
        self._attr_is_on = False
        self._cancel_clear = None
        self.async_write_ha_state()
