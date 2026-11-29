"""Coordinator: live cloud state via the official device model, plus wake."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from pyimouapi.ha_device import ImouHaDevice

from .api import ImouApiError, ImouCloud, ImouQuotaError
from .const import (
    CLOUD_POLL_MINUTES,
    CONF_DEVICE_ID,
    CONF_HOST,
    DEFAULT_MAX_WAKES_PER_HOUR,
    STATUS_SLEEP,
)

_LOGGER = logging.getLogger(__name__)

# Sensor value key inside each device.sensors[...] entry.
STATE = "state"


class VD1Coordinator(DataUpdateCoordinator[ImouHaDevice]):
    """Polls the cloud rarely; never wakes the device just to read it."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        cloud: ImouCloud,
        max_wakes_per_hour: int = DEFAULT_MAX_WAKES_PER_HOUR,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="imou_vd1_local",
            update_interval=timedelta(minutes=CLOUD_POLL_MINUTES),
        )
        self.entry = entry
        self.cloud = cloud
        self.device_id = entry.data[CONF_DEVICE_ID]
        self._device: ImouHaDevice | None = None
        self._password: str | None = None
        self._max_wakes = max_wakes_per_hour
        self._wake_times: deque[float] = deque()

    async def _async_update_data(self) -> ImouHaDevice:
        try:
            if self._device is None:
                self._device = await self.cloud.async_get_ha_device(self.device_id)
                self._password = await self.cloud.async_local_password(self._device)
            else:
                await self.cloud.async_update(self._device)
        except ImouQuotaError as exc:
            raise UpdateFailed(f"cloud quota exhausted: {exc}") from exc
        except ImouApiError as exc:
            raise UpdateFailed(str(exc)) from exc
        return self._device

    # --- status helpers ------------------------------------------------ #

    def apply_push_status(self, status: str) -> None:
        """Take a status from the cloud's push, with no polling involved.

        The cloud is read every 30 minutes to stay well clear of the call
        quota (the API answers OP1013 once it is spent), which leaves the
        status sensor that stale. The push subscription we already hold
        carries status changes as they happen and costs nothing — it just
        had nowhere to land until now.
        """
        device = self._device
        if device is None:
            return
        entry = device.sensors.setdefault("status", {})
        if entry.get(STATE) == status:
            return
        entry[STATE] = status
        _LOGGER.debug("VD1: status %r received by push", status)
        self.async_set_updated_data(device)

    def _status(self) -> str | None:
        device = self._device
        if device is None:
            return None
        entry = device.sensors.get("status") or {}
        return entry.get(STATE)

    # --- wake, with limiter ------------------------------------------- #

    def wake_gate(self) -> bool:
        now = time.monotonic()
        while self._wake_times and now - self._wake_times[0] > 3600:
            self._wake_times.popleft()
        if len(self._wake_times) >= self._max_wakes:
            _LOGGER.warning("VD1: wake-up limit of %d/hour reached", self._max_wakes)
            return False
        self._wake_times.append(now)
        return True

    @property
    def wakes_last_hour(self) -> int:
        now = time.monotonic()
        while self._wake_times and now - self._wake_times[0] > 3600:
            self._wake_times.popleft()
        return len(self._wake_times)

    async def async_wake(self) -> None:
        await self.cloud.async_wake(self.device_id)
        # The 30-min poll is far too slow to reflect a wake; refresh the state
        # shortly after so the status flips from "sleep" to "online".
        self.hass.async_create_task(self._refresh_after_wake())

    async def _refresh_after_wake(self) -> None:
        await asyncio.sleep(8)
        await self.async_request_refresh()

    async def async_is_sleeping(self) -> bool:
        status = self._status()
        if status is not None:
            return status == STATUS_SLEEP
        if self._device is None:
            self._device = await self.cloud.async_get_ha_device(self.device_id)
        return self._status() == STATUS_SLEEP

    async def async_host(self) -> str:
        fixed = self.entry.data.get(CONF_HOST)
        if fixed:
            return fixed
        raise UpdateFailed("VD1 local IP address not configured")

    async def async_password(self) -> str:
        if self._password:
            return self._password
        if self._device is None:
            self._device = await self.cloud.async_get_ha_device(self.device_id)
        self._password = await self.cloud.async_local_password(self._device)
        if not self._password:
            raise UpdateFailed("VD1 local password unavailable")
        return self._password
