"""Intégration Imou VD1 (local) : live local, réveil/veille via le cloud."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .api import ImouCloud
from .const import (
    CLOUD_HOSTS,
    CONF_APP_ID,
    CONF_APP_SECRET,
    CONF_COOLDOWN,
    CONF_MAX_WAKES_PER_HOUR,
    CONF_RESOLUTION,
    CONF_TURN_API_TOKEN,
    CONF_TURN_KEY_ID,
    CONF_VIDEO_CODEC,
    DEFAULT_COOLDOWN,
    DEFAULT_MAX_WAKES_PER_HOUR,
    DEFAULT_RESOLUTION,
    DEFAULT_VIDEO_CODEC,
    DOMAIN,
    RESOLUTIONS,
)
from .coordinator import VD1Coordinator
from .hls import VD1HlsManager, VD1HlsView
from .local_stream import VD1Stream
from .turn import VD1Turn, valid_key_id

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.CAMERA,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.SELECT,
    Platform.SWITCH,
]


@dataclass
class VD1Runtime:
    cloud: ImouCloud
    coordinator: VD1Coordinator
    stream: VD1Stream
    stream_url: str
    assistant_url: str
    hls: VD1HlsManager
    # None unless a Cloudflare TURN key is configured; the assistants'
    # camera then offers it to Alexa alongside its own addresses.
    turn: VD1Turn | None = None


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    region = entry.data.get("region", next(iter(CLOUD_HOSTS)))
    host = CLOUD_HOSTS.get(region, next(iter(CLOUD_HOSTS.values())))
    cloud = ImouCloud(
        entry.data[CONF_APP_ID], entry.data[CONF_APP_SECRET], host
    )

    max_wakes = entry.options.get(CONF_MAX_WAKES_PER_HOUR, DEFAULT_MAX_WAKES_PER_HOUR)
    coordinator = VD1Coordinator(hass, entry, cloud, max_wakes_per_hour=max_wakes)
    await coordinator.async_config_entry_first_refresh()

    cooldown = entry.options.get(CONF_COOLDOWN, DEFAULT_COOLDOWN)
    async def _tls_off() -> None:
        await cloud.async_set_tls(coordinator.device_id, enabled=False)

    async def _on_stopped() -> None:
        # The device sleeps shortly after the stream stops; refresh the state
        # so the status returns to "sleep".
        await asyncio.sleep(40)
        await coordinator.async_request_refresh()

    codec = entry.options.get(CONF_VIDEO_CODEC, DEFAULT_VIDEO_CODEC)
    resolution = entry.options.get(CONF_RESOLUTION, DEFAULT_RESOLUTION)
    scale = RESOLUTIONS.get(resolution, RESOLUTIONS[DEFAULT_RESOLUTION])
    stream = VD1Stream(
        hass.loop,
        host_getter=coordinator.async_host,
        password_getter=coordinator.async_password,
        waker=coordinator.async_wake,
        is_sleeping=coordinator.async_is_sleeping,
        cooldown=cooldown,
        wake_gate=coordinator.wake_gate,
        tls_off=_tls_off,
        on_stopped=_on_stopped,
        codec=codec,
        scale=scale,
    )

    # HTTP view that serves the MPEG-TS stream; go2rtc / HA's stream read it.
    import secrets

    from .http_view import VD1AssistantStreamView, VD1StreamView

    token = secrets.token_urlsafe(24)
    hass.http.register_view(VD1StreamView(token, stream))
    # Second endpoint, re-encoded to what voice assistants expect. Same
    # token, same pipeline; it only runs when something actually reads it.
    hass.http.register_view(VD1AssistantStreamView(token, stream))
    port = hass.http.server_port or 8123
    base = f"http://127.0.0.1:{port}/api/imou_vd1_local/{token}"
    # Voice assistants fetch their segments from the internet, so this one
    # is addressed by path only: Home Assistant prefixes its public URL.
    hls = VD1HlsManager(hass, stream, f"/api/imou_vd1_local/{token}")
    hass.http.register_view(VD1HlsView(token, hls))
    entry.async_on_unload(hls.async_start_reaper())

    # A relay for the Echo Show, which reaches neither our local addresses
    # nor WebRTC media through the HTTP tunnel. Optional: without a key the
    # camera negotiates exactly as before.
    turn: VD1Turn | None = None
    key_id = (entry.options.get(CONF_TURN_KEY_ID) or "").strip()
    api_token = (entry.options.get(CONF_TURN_API_TOKEN) or "").strip()
    if key_id and api_token:
        if valid_key_id(key_id):
            turn = VD1Turn(hass, key_id, api_token)
            turn.async_start()
            entry.async_on_unload(turn.async_stop)
        else:
            _LOGGER.warning(
                "VD1: the TURN key identifier is not in the expected form; "
                "ignoring it rather than putting it in a URL"
            )

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = VD1Runtime(
        cloud=cloud,
        coordinator=coordinator,
        stream=stream,
        stream_url=base,
        assistant_url=f"{base}/assistant",
        hls=hls,
        turn=turn,
    )

    # Evenements (sonnette, mouvement) via webhook push.
    from .push import async_register_push

    await async_register_push(hass, entry, cloud, coordinator)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        runtime: VD1Runtime = hass.data[DOMAIN].pop(entry.entry_id)
        await runtime.hls.async_shutdown()
        await runtime.stream.async_shutdown()
        await runtime.cloud.async_close()
    return unloaded


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
