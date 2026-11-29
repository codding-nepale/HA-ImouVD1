"""Réception des événements Imou par webhook push (sonnette, mouvement).

La plateforme ne signe pas ses push : défense en profondeur seulement —
identifiant de webhook non devinable, filtrage sur l'identifiant d'appareil,
rejet silencieux de tout le reste. L'URL publique de Home Assistant (p. ex.
Cloudflare) doit être joignable depuis Internet.

Le catalogue v2 du VD1 n'expose pas d'événement « bouton » : le msgType exact
de la sonnette n'est pas connu d'avance. On dispatche le mouvement sur les
types connus, la sonnette sur les types plausibles, et on journalise tout
type inconnu pour qu'il soit identifié en conditions réelles.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

from aiohttp.web import Request, Response
from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.network import NoURLAvailableError, get_url

from .const import DOMAIN, STATUS_OFFLINE, STATUS_ONLINE, STATUS_SLEEP

_LOGGER = logging.getLogger(__name__)

SIGNAL_MOTION = f"{DOMAIN}_motion"

MOTION_TYPES = {"131330", "218103808", "motion", "humanDetect", "217"}

# The callback is registered with callbackFlag="alarm,deviceStatus", so the
# cloud already pushes status changes as they happen — no polling, no call
# quota spent. Spellings vary by firmware and region, hence a map rather
# than a comparison.
STATUS_WORDS = {
    "online": STATUS_ONLINE,
    "on": STATUS_ONLINE,
    "offline": STATUS_OFFLINE,
    "off": STATUS_OFFLINE,
    "sleep": STATUS_SLEEP,
    "sleeping": STATUS_SLEEP,
    "dormant": STATUS_SLEEP,
}
STATUS_KEYS = ("status", "deviceStatus", "onlineStatus", "devStatus", "state")


def _signal(base: str, device_id: str) -> str:
    return f"{base}_{device_id}"


async def async_register_push(
    hass: HomeAssistant, entry: ConfigEntry, cloud, coordinator
) -> None:
    """Enregistre le webhook et déclare son URL au cloud Imou."""
    device_id = coordinator.device_id
    webhook_id = entry.data.get("webhook_id") or webhook.async_generate_id()
    if entry.data.get("webhook_id") != webhook_id:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "webhook_id": webhook_id}
        )

    async def handler(
        hass: HomeAssistant, webhook_id: str, request: Request
    ) -> Response:
        try:
            payload: dict[str, Any] = await request.json()
        except Exception:  # noqa: BLE001
            return Response(status=204)
        _dispatch(hass, coordinator, device_id, payload)
        return Response(status=200)

    webhook.async_register(
        hass, DOMAIN, "Imou VD1", webhook_id, handler, local_only=False
    )
    entry.async_on_unload(lambda: webhook.async_unregister(hass, webhook_id))

    # webhook.async_generate_url() would happily hand back an internal
    # address: it allows internal URLs and IPs, and never uses the Nabu Casa
    # one (allow_cloud is False there). The cloud has to reach this from the
    # internet, so ask for exactly that and say so plainly when there is none,
    # rather than posting a LAN address and reading back "invalid parameter".
    try:
        base = get_url(
            hass,
            allow_internal=False,
            allow_ip=False,
            require_ssl=True,
            require_standard_port=True,
        )
    except NoURLAvailableError:
        _LOGGER.warning(
            "VD1: no public HTTPS address for this Home Assistant, so the "
            "Imou cloud has nowhere to push to. Doorbell and motion events "
            "stay off until one is set in Settings > System > Network "
            "(https, port 443, trusted certificate). Local live view is "
            "unaffected"
        )
        return

    callback_url = f"{base}{webhook.async_generate_path(webhook_id)}"
    try:
        shape = await cloud.async_set_message_callback(callback_url)
        # The URL carries the webhook id, which is the only thing guarding an
        # unauthenticated endpoint. Logs get pasted into issues; keep it out.
        _LOGGER.warning(
            "VD1: Imou push callback registered, accepted shape: %s "
            "(URL withheld from the log)",
            shape,
        )
    except Exception as exc:  # noqa: BLE001
        current = await cloud.async_describe_message_callback()
        _LOGGER.warning(
            "VD1: the Imou cloud refused our callback (%s). Host offered: %s. "
            "Currently registered there: %s",
            exc,
            urlparse(base).hostname,
            current,
        )


def _status_from(payload: dict[str, Any]) -> str | None:
    """The device status carried by a push, whatever shape it arrives in."""
    body = payload.get("body")
    sources = (payload, body if isinstance(body, dict) else {})
    for source in sources:
        for key in STATUS_KEYS:
            value = source.get(key)
            if isinstance(value, str) and value.lower() in STATUS_WORDS:
                return STATUS_WORDS[value.lower()]
    return None


def _dispatch(
    hass: HomeAssistant, coordinator, device_id: str, payload: dict[str, Any]
) -> None:
    did = str(
        payload.get("deviceId")
        or payload.get("did")
        or (payload.get("body") or {}).get("deviceId")
        or ""
    )
    if did and did != device_id:
        return

    msg_type = str(
        payload.get("msgType")
        or payload.get("type")
        or (payload.get("body") or {}).get("msgType")
        or ""
    )

    status = _status_from(payload)
    if status is not None:
        coordinator.apply_push_status(status)
        return

    low = msg_type.lower()
    if msg_type in MOTION_TYPES or "motion" in low or "detect" in low:
        async_dispatcher_send(hass, _signal(SIGNAL_MOTION, device_id), payload)
    else:
        # Keys only, never values: a push may carry URLs or tokens.
        _LOGGER.info(
            "VD1: unhandled push msgType=%r, fields=%s",
            msg_type,
            sorted(payload)[:12],
        )
