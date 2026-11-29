"""HTTP view that serves the local MPEG-TS stream to go2rtc / HA's stream.

The URL carries an unguessable token and the view skips Home Assistant's
authentication, so that the stream worker and go2rtc can fetch it internally;
callers from outside the local network are refused regardless of the token.
The HTTP connection is the viewer lifecycle: it opens the pipeline on connect
and releases it on disconnect, after which the device sleeps.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from .const import PROBE_ANALYZEDURATION, PROBE_SIZE
from .local_stream import VD1Stream

_LOGGER = logging.getLogger(__name__)

# The shape voice assistants agree on: H.264 Main, 1280x720, AAC audio.
# Home Assistant advertises exactly this to Alexa (alexa/capabilities.py
# declares HLS 1280x720 H264 AAC); Google's displays and HomeKit want the
# same H.264 baseline. Anything else is a promise their hardware will hold
# us to, even when a phone app lets it slide.
ASSISTANT_ARGS = [
    "ffmpeg", "-hide_banner", "-loglevel", "warning",
    "-analyzeduration", PROBE_ANALYZEDURATION, "-probesize", PROBE_SIZE,
    "-f", "mpegts", "-i", "pipe:0",
    # The peephole has no microphone, but the advertised configuration
    # includes AAC, so a silent track is what makes the contract true.
    "-f", "lavfi", "-i", "anullsrc=channel_layout=mono:sample_rate=44100",
    "-vf", "scale=1280:720",
    "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
    "-crf", "23", "-g", "20",  # ~2 s between keyframes: short HLS segments
    "-profile:v", "main", "-level", "4.0", "-pix_fmt", "yuv420p",
    "-c:a", "aac", "-b:a", "64k",
    "-shortest",
    "-f", "mpegts", "-muxdelay", "0.1", "pipe:1",
]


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


class VD1AssistantStreamView(HomeAssistantView):
    """The same live view, re-encoded into what voice assistants expect.

    Home Assistant advertises exactly one camera configuration to a voice
    assistant — for Alexa, HLS 1280×720 H.264 with AAC audio — and then
    serves whatever the camera happens to produce. Phone apps play anything
    they can decode, so the mismatch goes unnoticed there; the dedicated
    hardware holds the promise. An Echo Show, for one, fails with a
    connection error when it meets a 2880×1620 stream with no audio track
    at all.

    So this endpoint re-encodes to that common shape, silent AAC track
    included. It is a second encode, but a cheap one (measured at 9.6× real
    time on two cores: decoding H.264 costs far less than the HEVC decode
    already paid upstream), and it only runs while an assistant is watching.
    """

    requires_auth = False
    cors_allowed = True

    # One encoder per request, so the count is capped: a reconnect may briefly
    # overlap with the connection it replaces, nothing beyond that.
    MAX_ENCODERS = 2

    def __init__(self, token: str, stream: VD1Stream) -> None:
        self._stream = stream
        self._encoders = 0
        self.url = f"/api/imou_vd1_local/{token}/assistant"
        self.name = f"api:imou_vd1_local:{token}:assistant"

    async def get(self, request: web.Request) -> web.StreamResponse:
        if not _is_local_caller(request):
            _LOGGER.warning(
                "VD1: refused a non-local request for the assistant stream from %s",
                request.remote,
            )
            raise web.HTTPNotFound

        if self._encoders >= self.MAX_ENCODERS:
            _LOGGER.warning("VD1: too many assistant streams at once, refusing")
            raise web.HTTPServiceUnavailable(text="VD1 assistant stream busy")
        self._encoders += 1
        try:
            return await self._stream_to(request)
        finally:
            self._encoders -= 1

    async def _stream_to(self, request: web.Request) -> web.StreamResponse:
        proc = await asyncio.create_subprocess_exec(
            *ASSISTANT_ARGS,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        feeder = asyncio.get_running_loop().create_task(self._feed(proc))
        response: web.StreamResponse | None = None
        try:
            assert proc.stdout is not None
            while True:
                chunk = await proc.stdout.read(32768)
                if not chunk:
                    break
                if response is None:
                    response = web.StreamResponse()
                    response.content_type = "video/mp2t"
                    await response.prepare(request)
                await response.write(chunk)
        except (ConnectionResetError, ConnectionError):
            pass
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("VD1 assistant stream view ended: %s", exc)
        finally:
            feeder.cancel()
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                # An encoder that ignores SIGTERM would otherwise outlive the
                # request and hold a slot for good.
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("VD1: assistant encoder teardown: %s", exc)

        if response is None:
            _LOGGER.warning("VD1: the assistant stream produced nothing")
            raise web.HTTPServiceUnavailable(text="VD1 assistant stream unavailable")
        return response

    async def _feed(self, proc: asyncio.subprocess.Process) -> None:
        """Pipe the main stream into the assistant encoder, as a real viewer."""
        try:
            assert proc.stdin is not None
            async for chunk in self._stream.subscribe():
                proc.stdin.write(chunk)
                await proc.stdin.drain()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("VD1: assistant feed ended: %s", exc)
        finally:
            if proc.stdin is not None:
                with contextlib.suppress(Exception):
                    proc.stdin.close()
