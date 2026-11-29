"""Imou cloud access.

Everything that goes through the cloud lives here — and nothing else: video
stays strictly local (project constraint). For the non-video data plane
(battery, status, settings, sensors) we reuse the official ``pyimouapi``
device model (``ImouHaDeviceManager`` / ``ImouHaDevice``), exactly like the
official integration, so battery and sensors update live. Only the live video
path is our own local implementation.
"""

from __future__ import annotations

import logging

from pyimouapi.device import ImouDeviceManager
from pyimouapi.ha_device import ImouHaDevice, ImouHaDeviceManager
from pyimouapi.openapi import ImouOpenApiClient
from pyimouapi.play_token import (
    aes_key_from_play_token_key,
    decrypt_play_token,
    dev_login_password,
)

from .const import (
    API_MESSAGE_CALLBACK_SET,
    API_PROPERTY_SET,
    API_WAKE,
    LOCAL_USER,
    PROP_TLS,
)

_LOGGER = logging.getLogger(__name__)


class ImouAuthError(Exception):
    """Invalid App ID / App Secret."""


class ImouQuotaError(Exception):
    """Cloud call quota exhausted (OP1013)."""


class ImouApiError(Exception):
    """Generic cloud error."""


def _raise_for_code(exc: Exception) -> None:
    code = str(getattr(exc, "api_code", "") or "")
    if code in ("OP1011", "OP1007"):
        raise ImouAuthError(str(exc)) from exc
    if code == "OP1013":
        raise ImouQuotaError(str(exc)) from exc


class ImouCloud:
    """Thin wrapper around pyimouapi, oriented at a single VD1."""

    def __init__(self, app_id: str, app_secret: str, host: str) -> None:
        self._client = ImouOpenApiClient(app_id, app_secret, host)
        self._devices = ImouDeviceManager(self._client)
        self._ha = ImouHaDeviceManager(self._devices)

    async def async_close(self) -> None:
        await self._client.async_close()

    # --- credentials / discovery -------------------------------------- #

    async def async_validate(self) -> None:
        """Verify the credentials (raises ImouAuthError otherwise)."""
        try:
            await self._client.async_get_token()
        except Exception as exc:  # noqa: BLE001
            _raise_for_code(exc)
            raise ImouAuthError(str(exc)) from exc

    async def async_list_vd1(self) -> list[ImouHaDevice]:
        """Return the account's VD1 devices as official HA device models."""
        try:
            devices = await self._ha.async_get_devices()
        except Exception as exc:  # noqa: BLE001
            _raise_for_code(exc)
            raise ImouApiError(str(exc)) from exc
        return [d for d in devices if "VD" in str(d.model or "").upper()]

    async def async_get_ha_device(self, device_id: str) -> ImouHaDevice:
        """Build the official HA device model for one VD1 and refresh it."""
        try:
            devices = await self._ha.async_get_devices(
                configure_device_ids={device_id}
            )
        except Exception as exc:  # noqa: BLE001
            _raise_for_code(exc)
            raise ImouApiError(str(exc)) from exc
        device = next((d for d in devices if d.device_id == device_id), None)
        if device is None:
            raise ImouApiError(f"VD1 {device_id} not found")
        await self.async_update(device)
        return device

    async def async_update(self, device: ImouHaDevice) -> None:
        """Refresh the device's live state (battery, status, sensors…)."""
        try:
            await self._ha.async_update_device_status(device)
        except Exception as exc:  # noqa: BLE001
            _raise_for_code(exc)
            raise ImouApiError(str(exc)) from exc

    async def async_local_password(self, device: ImouHaDevice) -> str | None:
        """Decrypt the local login password from the device's play token."""
        token = device.play_token_v2 or ""
        if not token:
            return None
        try:
            key_hex = await self._client.async_get_play_token_key(device.device_id)
        except Exception:  # noqa: BLE001
            return None
        if not key_hex:
            return None
        key = aes_key_from_play_token_key(key_hex)
        if key is None:
            return None
        plain = decrypt_play_token(token, key)
        if plain is None:
            return None
        return dev_login_password(plain)

    # --- actions ------------------------------------------------------- #

    async def async_wake(self, device_id: str) -> None:
        """Wake the device (one call, negligible against the quota)."""
        try:
            await self._client.async_request_api(
                API_WAKE, {"deviceId": device_id, "url": "/device/wakeup"}
            )
        except Exception as exc:  # noqa: BLE001
            _raise_for_code(exc)
            raise ImouApiError(str(exc)) from exc

    async def async_set_tls(self, device_id: str, enabled: bool) -> None:
        """Enable/disable the private-service TLS.

        Disabling TLS is required: otherwise the local video port 8086 rejects
        every plaintext connection (measured 2026-11-28).
        """
        try:
            await self._client.async_request_api(
                API_PROPERTY_SET,
                {"deviceId": device_id, "properties": {PROP_TLS: 1 if enabled else 0}},
            )
        except Exception as exc:  # noqa: BLE001
            _raise_for_code(exc)
            raise ImouApiError(str(exc)) from exc

    async def async_reboot(self, device_id: str) -> None:
        try:
            await self._client.async_request_api(
                "/openapi/v2/device.reboot.execute", {"deviceId": device_id}
            )
        except Exception as exc:  # noqa: BLE001
            _raise_for_code(exc)
            raise ImouApiError(str(exc)) from exc

    async def async_set_message_callback(self, url: str) -> str:
        """Register the events callback URL (push); return the shape accepted.

        The cloud answers OP1003, "invalid parameter", without saying which
        one, and each attempt costs a file copy and a restart to try again.
        So try the plausible shapes here, in order, and report the one that
        worked so it can become the only one.

        The first candidate carries exactly the three fields the cloud
        itself reports through getMessageCallback — status, callbackUrl,
        callbackFlag. The library always adds basePush, which that read-back
        does not list.
        """
        attempts = {
            "three fields (status, callbackUrl, callbackFlag)": {
                "status": "on",
                "callbackUrl": url,
                "callbackFlag": "alarm,deviceStatus",
            },
            "alarm flag only": {
                "status": "on",
                "callbackUrl": url,
                "callbackFlag": "alarm",
            },
            "with basePush=2": {
                "status": "on",
                "callbackUrl": url,
                "callbackFlag": "alarm,deviceStatus",
                "basePush": "2",
            },
        }
        last: Exception | None = None
        for label, params in attempts.items():
            try:
                await self._client.async_request_api(API_MESSAGE_CALLBACK_SET, params)
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("VD1: callback shape %r refused: %s", label, exc)
                last = exc
                continue
            return label
        raise ImouApiError(str(last))

    async def async_describe_message_callback(self) -> str:
        """What the cloud currently has registered, in a form safe to log.

        Used to make sense of an OP1003 refusal, which says "invalid
        parameter" without saying which one. The callback URL is left out:
        it carries the webhook id, and that id is all that guards an
        unauthenticated endpoint.
        """
        try:
            data = await self._client.async_get_message_callback()
        except Exception as exc:  # noqa: BLE001
            return f"unreadable ({exc})"
        if not isinstance(data, dict):
            return "no settings returned"
        shown = {
            key: value
            for key, value in data.items()
            if "url" not in key.lower() and "token" not in key.lower()
        }
        return f"{shown or 'empty'} (fields: {sorted(data)})"

    @property
    def ha_manager(self) -> ImouHaDeviceManager:
        return self._ha

    @property
    def local_user(self) -> str:
        return LOCAL_USER
