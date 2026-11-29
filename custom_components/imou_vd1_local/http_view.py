"""HTTP view that serves the local MPEG-TS stream to go2rtc / HA's stream.

The URL carries an unguessable token and the view skips Home Assistant's
authentication, so that the stream worker and go2rtc can fetch it internally;
callers from outside the local network are refused regardless of the token.
The HTTP connection is the viewer lifecycle: it opens the pipeline on connect
and releases it on disconnect, after which the device sleeps.
"""

from __future__ import annotations

import ipaddress
import logging

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from .local_stream import VD1Stream

_LOGGER = logging.getLogger(__name__)


def _is_local_caller(request: web.Request) -> bool:
    """True when the request comes from this machine or the local network.

    The token alone is not enough to keep this endpoint private: Home
    Assistant writes the full stream URL — token included — into every stream
    worker log line, and those logs get pasted into issues and forums. On an
    instance published through a tunnel or reverse proxy, a leaked token would
    hand a live view of the doorway to anyone on the internet. The readers we
    serve (HA's stream worker, go2rtc) are always local, so refusing anything
    that is not makes the leak harmless.
    """
    try:
        addr = ipaddress.ip_address(request.remote or "")
    except ValueError:
        return False
    return addr.is_loopback or addr.is_private or addr.is_link_local


class VD1StreamView(HomeAssistantView):
    """Streams MPEG-TS from one VD1 pipeline."""

    requires_auth = False
    cors_allowed = True

    def __init__(self, token: str, stream: VD1Stream) -> None:
        self._token = token
        self._stream = stream
        self.url = f"/api/imou_vd1_local/{token}"
        self.name = f"api:imou_vd1_local:{token}"

    async def get(self, request: web.Request) -> web.StreamResponse:
        if not _is_local_caller(request):
            _LOGGER.warning(
                "VD1: refused a non-local request for the stream from %s",
                request.remote,
            )
            # 404, not 403: a remote prober learns nothing about the path.
            raise web.HTTPNotFound

        # The response headers are held back until the first byte of video is
        # actually in hand. Sending "200 OK" straight away and then staying
        # silent through the cold start is what made Home Assistant's stream
        # worker sit on a dead connection until its 30 s budget ran out
        # ("Immediate exit requested"). A failure now surfaces as a plain 503,
        # which the consumer reports immediately and legibly.
        # "?tap=1" is the snapshot grabber: it reads along, but must not wake
        # the peephole nor keep it from going back to sleep.
        keepalive = request.query.get("tap") != "1"
        response: web.StreamResponse | None = None
        try:
            async for chunk in self._stream.subscribe(keepalive=keepalive):
                if response is None:
                    response = web.StreamResponse()
                    response.content_type = self._stream.content_type
                    await response.prepare(request)
                await response.write(chunk)
        except (ConnectionResetError, ConnectionError):
            pass
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("VD1 stream view ended: %s", exc)

        if response is None:
            raise web.HTTPServiceUnavailable(text="VD1 stream unavailable")
        return response
