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

from .const import FIRST_CHUNK_BUDGET, PROBE_ANALYZEDURATION, PROBE_SIZE
from .local_stream import QUEUE_MAX, VD1Stream

_LOGGER = logging.getLogger(__name__)

# The shape voice assistants agree on: H.264 Main, 1280x720, AAC audio.
# Home Assistant advertises exactly this to Alexa (alexa/capabilities.py
# declares HLS 1280x720 H264 AAC); Google's displays and HomeKit want the
# same H.264 baseline. Anything else is a promise their hardware will hold
# us to, even when a phone app lets it slide.
# A holding picture, encoded to the same shape the assistant stream will
# carry. It is written into the encoder first so the endpoint answers with
# real video within a second: go2rtc is given five seconds to negotiate
# WebRTC and Home Assistant's HLS worker thirty, while waking the peephole
# alone takes eight. Everything is scaled to 1280x720 before the encoder, so
# the switch from this to live pictures never changes its input geometry.
FILLER_SECONDS = "30"
FILLER_ARGS = [
    "ffmpeg", "-hide_banner", "-loglevel", "error",
    "-f", "lavfi", "-i", "color=c=0x101010:s=1280x720:r=10",
    "-t", FILLER_SECONDS,
    "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
    "-crf", "30", "-g", "10",
    "-profile:v", "main", "-level", "4.0", "-pix_fmt", "yuv420p", "-an",
    "-f", "mpegts", "-muxdelay", "0.1", "pipe:1",
]

ASSISTANT_ARGS = [
    "ffmpeg", "-hide_banner", "-loglevel", "warning",
    # The input switches from the holding picture to the live stream, which
    # restarts timestamps; regenerate them rather than trip over the jump.
    "-fflags", "+genpts+igndts",
    "-analyzeduration", PROBE_ANALYZEDURATION, "-probesize", PROBE_SIZE,
    "-f", "mpegts", "-i", "pipe:0",
    # The peephole has no microphone, but the advertised configuration
    # includes AAC, so a silent track is what makes the contract true.
    "-f", "lavfi", "-i", "anullsrc=channel_layout=mono:sample_rate=44100",
    "-vf", "scale=1280:720",
    "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
    "-crf", "23", "-g", "10",  # a keyframe a second: the least delay a
    # segmented format allows, at about a third more bitrate on a link that
    # never leaves the machine.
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


_FILLER_CACHE: bytes | None = None


async def async_filler() -> bytes:
    """The holding picture, encoded once and kept for every later viewer."""
    global _FILLER_CACHE  # noqa: PLW0603 - one process-wide clip, built lazily
    if _FILLER_CACHE is None:
        proc = await asyncio.create_subprocess_exec(
            *FILLER_ARGS,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        data, _ = await proc.communicate()
        _FILLER_CACHE = data or b""
        _LOGGER.debug("VD1: holding picture ready (%d bytes)", len(_FILLER_CACHE))
    return _FILLER_CACHE


async def async_feed(stream: VD1Stream, proc: asyncio.subprocess.Process) -> None:
    """Hold an encoder fed: the waiting picture first, then live video.

    Without this an encoder stays silent through the cold start — eight
    seconds to wake the peephole, then the local connection and the probes —
    and every reader gives up long before the first frame. Here it has
    pictures from the first second, so the stream is negotiable immediately
    and simply turns into the real view.
    """
    assert proc.stdin is not None
    # Bounded, and dropping the oldest when full, exactly as the fan-out
    # does. An unbounded queue here would quietly undo that cap: a slow
    # encoder would let this grow at the bitrate of the stream, with nothing
    # to stop it.
    queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=QUEUE_MAX)

    def offer(item: bytes | None) -> None:
        if queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                queue.get_nowait()  # drop oldest, stay live
        with contextlib.suppress(asyncio.QueueFull):
            queue.put_nowait(item)

    async def pull() -> None:
        try:
            async for chunk in stream.subscribe():
                offer(chunk)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("VD1: encoder source ended: %s", exc)
        finally:
            offer(None)

    puller = asyncio.get_running_loop().create_task(pull())
    try:
        filler = await async_filler()
        # MPEG-TS packets are 188 bytes; never split one. Roughly half a
        # second of the holding picture per turn keeps it near real time.
        step = max(188, (len(filler) // (int(FILLER_SECONDS) * 2) // 188) * 188)
        sent = 0
        chunk: bytes | None = None
        while True:
            try:
                chunk = await asyncio.wait_for(queue.get(), timeout=0.5)
                break
            except asyncio.TimeoutError:
                if sent < len(filler):
                    proc.stdin.write(filler[sent : sent + step])
                    await proc.stdin.drain()
                    sent += step
        _LOGGER.debug("VD1: live pictures reached the encoder")
        while chunk is not None:
            proc.stdin.write(chunk)
            await proc.stdin.drain()
            chunk = await queue.get()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("VD1: encoder feed ended: %s", exc)
    finally:
        puller.cancel()
        with contextlib.suppress(Exception):
            proc.stdin.close()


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
            async with contextlib.aclosing(
                self._stream.subscribe(keepalive=keepalive)
            ) as chunks:
                # Give up before the reader does. A cold start that drags on —
                # a peephole slow to wake, a local connection that will not
                # open — used to leave this silent past the thirty seconds
                # Home Assistant's worker allows, which it reports as an
                # opaque "Immediate exit requested" and then retries, forever.
                # Answering 503 first says what happened, and backs it off
                # just the same.
                try:
                    async with asyncio.timeout(FIRST_CHUNK_BUDGET):
                        first = await anext(chunks)
                except (TimeoutError, StopAsyncIteration):
                    _LOGGER.warning(
                        "VD1: no video within %.0f s, giving up before the "
                        "reader does; stalled while %s (%d%%)",
                        FIRST_CHUNK_BUDGET,
                        self._stream.phase,
                        self._stream.wake_progress,
                    )
                    raise web.HTTPServiceUnavailable(
                        text="VD1 stream did not start in time"
                    ) from None

                response = web.StreamResponse()
                response.content_type = self._stream.content_type
                await response.prepare(request)
                await response.write(first)
                async for chunk in chunks:
                    await response.write(chunk)
        except (ConnectionResetError, ConnectionError):
            pass
        except web.HTTPException:
            raise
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
        feeder = asyncio.get_running_loop().create_task(async_feed(self._stream, proc))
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


