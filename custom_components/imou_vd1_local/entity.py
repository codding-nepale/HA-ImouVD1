"""Common entity base: attachment to the VD1 device."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import VD1Coordinator


class VD1Entity(CoordinatorEntity[VD1Coordinator]):
    """Entity attached to the VD1 door viewer."""

    _attr_has_entity_name = True

    @property
    def device_info(self) -> DeviceInfo:
        device = self.coordinator.data
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.device_id)},
            name=device.device_name if device else "Imou VD1",
            manufacturer="Imou",
            model=device.model if device else "VD1",
            sw_version=device.swversion if device else None,
        )
