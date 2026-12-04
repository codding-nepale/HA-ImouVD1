"""A relay so the Echo Show can reach the stream it negotiates.

An Echo Show no longer fetches HLS. Measured here over many sessions: it
asks for a playlist, is handed a working one -- a probe from Amazon's own
network in Dublin read both the playlist and a 180 kB MPEG-TS segment
through Cloudflare, so nothing is blocked -- and then never fetches it.
Live view goes through `Alexa.RTCSessionController` instead, which is
WebRTC.

WebRTC media is DTLS-SRTP to an address and a port. It cannot travel
through the HTTP tunnel that carries the directives, and when the Echo
sits on a different subnet from Home Assistant, the host candidates are
unreachable too: negotiation succeeds in under two seconds and nothing
ever connects. A relay both ends can reach is the only remaining path,
and it needs no open port and no public server of one's own.

Cloudflare Realtime hands one out, free to a terabyte a month, on the
same account that already carries the tunnel. Credentials there are
short-lived by design: the TURN key is durable, the username and password
it mints expire. So this holds a pair, renews it well before it lapses,
and answers Home Assistant's synchronous callback from that cache.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from urllib.parse import quote

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from webrtc_models import RTCIceServer

from .const import (
    TURN_CREDENTIAL_URL,
    TURN_RENEW_BEFORE,
    TURN_RETRY,
    TURN_TIMEOUT,
    TURN_TTL,
)

_LOGGER = logging.getLogger(__name__)

# The key names a Cloudflare TURN key and nothing else, and it lands in a
# URL path. Checked rather than trusted: a value carrying a slash or a dot
# segment would aim the request at some other Cloudflare endpoint, with our
# bearer token attached.
KEY_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


def valid_key_id(key_id: str) -> bool:
    """Whether this is a key identifier we are willing to put in a URL."""
    return bool(KEY_ID.match(key_id))


class VD1Turn:
    """Cloudflare TURN credentials, kept fresh in the background."""

    def __init__(self, hass: HomeAssistant, key_id: str, api_token: str) -> None:
        self._hass = hass
        self._key_id = key_id
        self._api_token = api_token
        self._servers: list[RTCIceServer] = []
        self._cancel: Callable[[], None] | None = None
        self._task: asyncio.Task | None = None
        self._stopped = False

    @callback
    def ice_servers(self) -> list[RTCIceServer]:
        """The relay currently on hand, if any.

        Home Assistant asks for this from a synchronous callback while it
        builds the SDP answer, so it never reaches the network: an empty
        list simply means this negotiation goes without a relay.
        """
        return list(self._servers)

    @callback
    def async_start(self) -> None:
        """Begin fetching credentials, and keep them renewed.

        Deliberately not awaited: Cloudflare is a remote call, and setting
        the integration up must not wait on it. The first viewing is
        minutes away; the relay will be there well before.
        """
        self._task = self._hass.async_create_task(
            self._async_renew(), "imou_vd1_local TURN credentials"
        )

    @callback
    def async_stop(self) -> None:
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._cancel is not None:
            self._cancel()
            self._cancel = None
        self._servers = []

    async def _async_renew(self, _now=None) -> None:
        if self._stopped:
            return
        try:
            servers = await self._async_fetch()
        except Exception as err:  # noqa: BLE001 - every failure ends the same
            # Only the type is logged: the message can carry the request
            # URL, and the key identifier sits inside it.
            _LOGGER.warning(
                "VD1: could not renew the TURN relay (%s), retrying in %d s; "
                "any credentials already held stay in use until they lapse",
                type(err).__name__,
                TURN_RETRY,
            )
            delay: float = TURN_RETRY
        else:
            self._servers = servers
            delay = max(TURN_TTL - TURN_RENEW_BEFORE, TURN_RETRY)
            _LOGGER.debug(
                "VD1: TURN relay ready, %d entries, renewing in %d s",
                len(servers),
                delay,
            )
        # Re-arm only if nobody unloaded us while that call was in flight.
        if not self._stopped:
            self._cancel = async_call_later(self._hass, delay, self._async_renew)

    async def _async_fetch(self) -> list[RTCIceServer]:
        session = async_get_clientsession(self._hass)
        url = TURN_CREDENTIAL_URL.format(key=quote(self._key_id, safe=""))
        async with asyncio.timeout(TURN_TIMEOUT):
            response = await session.post(
                url,
                headers={"Authorization": f"Bearer {self._api_token}"},
                json={"ttl": TURN_TTL},
            )
            response.raise_for_status()
            payload = await response.json()

        servers: list[RTCIceServer] = []
        for entry in payload.get("iceServers") or []:
            if not (urls := entry.get("urls")):
                continue
            servers.append(
                RTCIceServer(
                    urls,
                    entry.get("username"),
                    entry.get("credential"),
                )
            )
        if not servers:
            raise ValueError("no ICE servers in the response")
        return servers
