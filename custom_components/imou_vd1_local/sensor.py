"""Sensors: everything the official device model exposes (battery, status,
storage…), kept live, plus a local diagnostic (wake-ups per hour)."""

from __future__ import annotations

import logging

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import VD1Runtime
from .const import DOMAIN
from .coordinator import STATE, VD1Coordinator
from .entity import VD1Entity

_LOGGER = logging.getLogger(__name__)

# Sensors that are better rendered as diagnostics than headline state.
DIAGNOSTIC_KEYS = {"storage", "online", "wifi", "diagnostics"}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime: VD1Runtime = hass.data[DOMAIN][entry.entry_id]
    coordinator = runtime.coordinator
    device = coordinator.data

    entities: list[SensorEntity] = [VD1WakeSensor(coordinator)]
    if device is not None:
        for key in sorted(device.sensors):
            # Skip sensors the device does not actually report (no value).
            if (device.sensors.get(key) or {}).get(STATE) is None:
                continue
            entities.append(VD1Sensor(coordinator, key))
    async_add_entities(entities)


class VD1Sensor(VD1Entity, SensorEntity):
    """One sensor from the official device model (device.sensors[key])."""

    def __init__(self, coordinator: VD1Coordinator, key: str) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = f"{coordinator.device_id}_{key}"
        self._attr_translation_key = key
        self._attr_name = key.replace("_", " ").title()
        if key == "battery":
            self._attr_device_class = SensorDeviceClass.BATTERY
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_name = None  # use device class name
        elif any(k in key for k in DIAGNOSTIC_KEYS):
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        device = self.coordinator.data
        if device is None:
            return None
        entry = device.sensors.get(self._key) or {}
        return entry.get(STATE)


class VD1WakeSensor(VD1Entity, SensorEntity):
    """Diagnostic: wake-ups over the rolling hour (local counter)."""

    _attr_translation_key = "wakes_last_hour"
    _attr_icon = "mdi:sleep-off"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: VD1Coordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.device_id}_wakes_last_hour"

    @property
    def native_value(self) -> int:
        return self.coordinator.wakes_last_hour
