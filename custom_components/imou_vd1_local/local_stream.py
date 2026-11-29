"""Local video stream for the VD1, exposed over HTTP (go2rtc / HA stream read it).

Pipeline, in the Home Assistant event loop:

  cloud: wake if asleep
    -> local 8086 connection (Digest with single-use nonce, HA2 over GET)
    -> strip the DHAV transport framing
    -> ffmpeg -c:v copy -f mpegts: repackage the H.265 as-is, to stdout
    -> a broadcaster fans ffmpeg's stdout out to every HTTP subscriber

An HTTP view streams `subscribe()`. The stream starts on the first subscriber
and stops after a grace delay once the last one leaves; the device then sleeps
by itself. TLS must be disabled cloud-side first (else 8086 rejects plaintext).

This HTTP approach is reliable in Home Assistant (unlike ffmpeg acting as an
RTSP server, which races on readiness): the web server is always up, and the
pipeline starts when a client actually connects.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import struct
import time

from .const import (
    LOCAL_USER,
    PREWARM_GRACE,
    PREWARM_TIMEOUT,
    PROBE_ANALYZEDURATION,
    PROBE_SIZE,
    VIDEO_PORT,
    WAKE_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)

PATH = "/live/realmonitor.xav?channel=1&subtype=0&method=0"
URI = "/live/realmonitor.xav?channel=1&subtype=0"
FRAME_MARKER = 0x24
FRAME_HEADER = 6
KEEPALIVE = 30.0
QUEUE_MAX = 256  # ~chunks buffered per subscriber before dropping (live)
WAKE_EXPECTED = 8.0  # measured ~6 s; used for the loading percentage


def _digest(realm: str, nonce: str, password: str) -> str:
    ha1 = hashlib.md5(f"{LOCAL_USER}:{realm}:{password}".encode()).hexdigest()  # noqa: S324
    ha2 = hashlib.md5(f"GET:{URI}".encode()).hexdigest()  # noqa: S324
    return hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()  # noqa: S324


def _play(host: str, cseq: int, auth: str | None, method: str = "0") -> bytes:
    path = PATH.replace("method=0", f"method={method}")
    lines = [
        f"PLAY {path} HTTP/1.1",
        f"Host: {host}:{VIDEO_PORT}",
        f"Cseq: {cseq}",
        "Accpet-Sdp: Private",
        "User-Agent: Http Stream Client/1.0",
        "Connection: keep-alive",
        "Speed: 1.000000",
    ]
    if auth:
        lines.insert(3, f"Authorization: {auth}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def _quoted(text: str, field: str) -> str:
    marker = f'{field}="'
    return text.split(marker, 1)[1].split('"', 1)[0] if marker in text else ""


def _header(headers: str, name: str) -> str:
    for line in headers.splitlines():
        if line.lower().startswith(f"{name.lower()}:"):
            return line.split(":", 1)[1].strip()
    return ""


class VD1Stream:
    """One on-demand local pipeline, fanned out to HTTP subscribers."""

    def __init__(
        self,
        hass_loop: asyncio.AbstractEventLoop,
        host_getter,
        password_getter,
        waker,
        is_sleeping,
        cooldown: float,
        wake_gate,
        tls_off=None,
        on_stopped=None,
        codec: str = "h264",
        scale: str | None = "1920:1080",
    ) -> None:
        self._loop = hass_loop
        self._on_stopped = on_stopped  # async () -> None, optional
        self._codec = codec
        self._scale = scale  # "WIDTH:HEIGHT" or None for native
        self._host_getter = host_getter
        self._password_getter = password_getter
        self._waker = waker
        self._is_sleeping = is_sleeping
        self._cooldown = cooldown
        self._wake_gate = wake_gate
        self._tls_off = tls_off

        self._subscribers: set[asyncio.Queue[bytes | None]] = set()
        self._lock = asyncio.Lock()
        self._ffmpeg: asyncio.subprocess.Process | None = None
        self._pump: asyncio.Task | None = None
        self._fanout: asyncio.Task | None = None
        self._cooldown_task: asyncio.Task | None = None
        self._prewarm: asyncio.Task | None = None
        self._prewarm_result: asyncio.Future[bool] | None = None
        self._waking = False
        self._wake_started = 0.0
        self._streaming = False
        self._closed = False

    @property
    def is_waking(self) -> bool:
        return self._waking

    @property
    def is_streaming(self) -> bool:
        return self._streaming

    @property
    def wake_progress(self) -> int:
        """0-99 % loading progress while waking (100 only once streaming)."""
        if self._streaming:
            return 100
        if not self._waking:
            return 0
        elapsed = time.monotonic() - self._wake_started
        return max(1, min(99, int(elapsed / WAKE_EXPECTED * 100)))

    @property
    def active(self) -> bool:
        return self._ffmpeg is not None

    @property
    def content_type(self) -> str:
        return "video/mp2t"

    async def subscribe(self):
        """Async generator of MPEG-TS bytes for one HTTP client."""
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=QUEUE_MAX)
        async with self._lock:
            if self._cooldown_task:
                self._cooldown_task.cancel()
                self._cooldown_task = None
            self._subscribers.add(queue)
            if self._ffmpeg is None:
                try:
                    await self._start()
                except Exception as exc:  # noqa: BLE001
                    self._subscribers.discard(queue)
                    _LOGGER.warning("VD1: could not start stream: %s", exc)
                    raise
        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    return
                yield chunk
        finally:
            async with self._lock:
                self._subscribers.discard(queue)
                if (
                    not self._subscribers
                    and self._cooldown_task is None
                    and not self._closed
                ):
                    self._cooldown_task = self._loop.create_task(
                        self._cooldown_then_stop()
                    )

    async def async_prewarm(
        self, timeout: float = PREWARM_TIMEOUT, grace: float = PREWARM_GRACE
    ) -> bool:
        """Bring the pipeline up *before* a consumer connects.

        Home Assistant's stream worker gives `av.open()` 30 s in total
        (`stream.const.SOURCE_TIMEOUT`) and go2rtc is stricter still. The cold
        start here — cloud wake-up, local Digest connection, ffmpeg's input
        probe — eats most of that budget, so the consumer gives up before the
        first byte ever arrives ("Immediate exit requested") and every retry
        pays the same cold start again.

        Warming up moves that wait outside their clock: this returns once
        bytes really flow, and holds the pipeline open for `grace` seconds so
        the consumer that connects next finds it hot. Returns False if the
        stream could not be brought up within `timeout`.
        """
        if self._streaming:
            return True
        task, result = self._prewarm, self._prewarm_result
        # A settled result while nothing is streaming means the previous
        # warm-up is spent: start a real one rather than hand back a stale
        # success. (During the grace period `_streaming` is still True, so we
        # already returned above.)
        if task is None or task.done() or result is None or result.done():
            if task is not None and not task.done():
                task.cancel()
            result = self._loop.create_future()
            self._prewarm_result = result
            self._prewarm = self._loop.create_task(self._prewarm_run(result, grace))
        try:
            # shield(): a timeout here must not kill the warm-up, so that a
            # retry a few seconds later finds the pipeline already up.
            return await asyncio.wait_for(asyncio.shield(result), timeout)
        except asyncio.TimeoutError:
            _LOGGER.debug("VD1: warm-up still not ready after %.0f s", timeout)
            return False

    async def _prewarm_run(self, result: asyncio.Future[bool], grace: float) -> None:
        """Hold one internal subscription until data flows, then let go."""
        end: float | None = None
        try:
            async with contextlib.aclosing(self.subscribe()) as chunks:
                async for _chunk in chunks:
                    if not result.done():
                        result.set_result(True)
                        end = time.monotonic() + grace
                    if end is not None and time.monotonic() >= end:
                        break
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("VD1: warm-up stopped: %s", exc)
        finally:
            if not result.done():
                result.set_result(False)

    async def _cooldown_then_stop(self) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(self._cooldown)
            async with self._lock:
                if not self._subscribers:
                    await self._stop()

    async def _start(self) -> None:
        self._waking = True
        self._wake_started = time.monotonic()
        self._streaming = False
        if self._tls_off is not None:
            with contextlib.suppress(Exception):
                await self._tls_off()

        if await self._is_sleeping():
            if not self._wake_gate():
                self._waking = False
                raise RuntimeError("wake-up rate limit reached")
            _LOGGER.debug("VD1 asleep: waking up")
            await self._waker()
            await self._await_port()

        host = await self._host_getter()
        password = await self._password_getter()
        args = self._ffmpeg_args(self._codec, self._scale)
        _LOGGER.debug("VD1: starting stream, host=%s, args=%s", host, " ".join(args))
        self._ffmpeg = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._loop.create_task(self._log_ffmpeg(self._ffmpeg))
        self._pump = self._loop.create_task(self._pump_dhav(host, password))
        self._fanout = self._loop.create_task(self._fan_out(self._ffmpeg))

    @staticmethod
    def _ffmpeg_args(codec: str, scale: str | None) -> list[str]:
        """Build the ffmpeg command, output MPEG-TS on stdout.

        codec="copy": raw H.265, zero CPU, needs an HEVC decoder (scale ignored).
        codec="h264": transcode to H.264 (works on HomeKit, Alexa, all
          browsers), scaled to `scale` ("W:H" or None for native). VAAPI if
          /dev/dri is present, else software libx264 (CRF 23). Watching only.
        """
        # Les bornes de sonde sont decisives : par defaut ffmpeg analyse 5 s
        # d'entree avant d'ecrire quoi que ce soit, ce qui mange a lui seul un
        # cinquieme du budget de 30 s du worker de Home Assistant.
        base = [
            "ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-fflags", "+genpts",
            "-analyzeduration", PROBE_ANALYZEDURATION,
            "-probesize", PROBE_SIZE,
        ]
        tail = ["-an", "-f", "mpegts", "-muxdelay", "0.1", "pipe:1"]

        if codec == "copy":
            return [*base, "-f", "dhav", "-i", "pipe:0", "-c:v", "copy", *tail]

        if os.path.exists("/dev/dri/renderD128"):
            vf = f"scale_vaapi={scale}" if scale else None
            args = [
                *base,
                "-hwaccel", "vaapi",
                "-hwaccel_device", "/dev/dri/renderD128",
                "-hwaccel_output_format", "vaapi",
                "-f", "dhav", "-i", "pipe:0",
            ]
            if vf:
                args += ["-vf", vf]
            return [*args, "-c:v", "h264_vaapi", "-qp", "23", "-g", "30", *tail]

        args = [*base, "-f", "dhav", "-i", "pipe:0"]
        if scale:
            args += ["-vf", f"scale={scale}"]
        return [
            *args,
            "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
            "-crf", "23", "-g", "30",
            *tail,
        ]

    async def _log_ffmpeg(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is not None:
            with contextlib.suppress(Exception):
                async for line in proc.stderr:
                    text = line.decode("utf-8", "replace").rstrip()
                    if text:
                        _LOGGER.warning("ffmpeg: %s", text)
        rc = await proc.wait()
        _LOGGER.warning("VD1: ffmpeg exited with code %s", rc)

    async def _fan_out(self, proc: asyncio.subprocess.Process) -> None:
        """Read ffmpeg's MPEG-TS stdout and push to every subscriber queue."""
        assert proc.stdout is not None
        try:
            while self._ffmpeg is proc:
                chunk = await proc.stdout.read(32768)
                if not chunk:
                    break
                for queue in list(self._subscribers):
                    if queue.full():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            queue.get_nowait()  # drop oldest, stay live
                    with contextlib.suppress(asyncio.QueueFull):
                        queue.put_nowait(chunk)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("VD1: fan-out ended: %s", exc)
        finally:
            for queue in list(self._subscribers):
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(None)

    async def _await_port(self) -> None:
        deadline = time.monotonic() + WAKE_TIMEOUT
        host = await self._host_getter()
        while time.monotonic() < deadline:
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, VIDEO_PORT), timeout=2
                )
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
                return
            except (OSError, asyncio.TimeoutError):
                await asyncio.sleep(0.5)
        raise RuntimeError("VD1 did not open its port after wake-up")

    async def _pump_dhav(self, host: str, password: str) -> None:
        try:
            reader, writer = await self._connect_stream(host, password)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("VD1: could not open stream: %s", exc)
            await self._stop()
            return

        ffmpeg = self._ffmpeg
        if ffmpeg is None or ffmpeg.stdin is None:
            return
        keepalive_task = self._loop.create_task(self._keepalive(writer, host))
        _LOGGER.debug("VD1: local stream connected, feeding ffmpeg")
        self._waking = False
        self._streaming = True
        buffer = bytearray()
        try:
            while self._ffmpeg is ffmpeg:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                buffer += chunk
                self._demux(buffer, ffmpeg.stdin)
                with contextlib.suppress(Exception):
                    await ffmpeg.stdin.drain()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("VD1: pump interrupted: %s", exc)
        finally:
            keepalive_task.cancel()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _connect_stream(self, host: str, password: str):
        last_exc: Exception | None = None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                reader, writer = await asyncio.open_connection(host, VIDEO_PORT)
                writer.write(_play(host, 1, None))
                await writer.drain()
                headers = await self._read_headers(reader)
                realm = _quoted(_header(headers, "WWW-Authenticate"), "realm")
                nonce = _quoted(_header(headers, "WWW-Authenticate"), "nonce")
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
                if not (realm and nonce):
                    raise OSError("no Digest challenge")

                reader, writer = await asyncio.open_connection(host, VIDEO_PORT)
                auth = (
                    f'Digest username="{LOCAL_USER}", realm="{realm}", '
                    f'nonce="{nonce}", uri="{URI}", '
                    f'response="{_digest(realm, nonce, password)}"'
                )
                writer.write(_play(host, 2, auth))
                await writer.drain()
                headers = await self._read_headers(reader)
                first = headers.splitlines()[0] if headers else ""
                if "200" not in first:
                    writer.close()
                    raise OSError(f"PLAY refused: {first}")
                sdp_len = int(_header(headers, "Private-Length") or 0)
                await self._skip(reader, sdp_len)
                return reader, writer
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                await asyncio.sleep(1.0)
        raise last_exc or OSError("stream not opened")

    @staticmethod
    async def _read_headers(reader: asyncio.StreamReader) -> str:
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < 65536:
            chunk = await asyncio.wait_for(reader.read(4096), timeout=8)
            if not chunk:
                break
            buf += chunk
        return buf.split(b"\r\n\r\n", 1)[0].decode("latin-1")

    @staticmethod
    async def _skip(reader: asyncio.StreamReader, count: int) -> None:
        while count > 0:
            chunk = await reader.read(min(count, 16384))
            if not chunk:
                return
            count -= len(chunk)

    async def _keepalive(self, writer: asyncio.StreamWriter, host: str) -> None:
        cseq = 2
        while True:
            await asyncio.sleep(KEEPALIVE)
            cseq += 1
            try:
                writer.write(_play(host, cseq, None, method="2"))
                await writer.drain()
            except Exception:  # noqa: BLE001
                return

    @staticmethod
    def _demux(buffer: bytearray, out) -> None:
        while True:
            if bytes(buffer[:8]) == b"HTTP/1.1":
                end = buffer.find(b"\r\n\r\n")
                if end == -1:
                    return
                del buffer[: end + 4]
                continue
            if len(buffer) < FRAME_HEADER:
                return
            if buffer[0] != FRAME_MARKER:
                nxt = buffer.find(bytes([FRAME_MARKER]), 1)
                if nxt == -1:
                    buffer.clear()
                    return
                del buffer[:nxt]
                continue
            length = struct.unpack(">I", bytes(buffer[2:6]))[0]
            if length > 4 * 1024 * 1024:
                del buffer[:1]
                continue
            if len(buffer) < FRAME_HEADER + length:
                return
            payload = bytes(buffer[FRAME_HEADER : FRAME_HEADER + length])
            del buffer[: FRAME_HEADER + length]
            with contextlib.suppress(Exception):
                out.write(payload)

    async def _stop(self) -> None:
        self._waking = False
        self._streaming = False
        if self._pump:
            self._pump.cancel()
            self._pump = None
        if self._fanout:
            self._fanout.cancel()
            self._fanout = None
        if self._ffmpeg:
            with contextlib.suppress(ProcessLookupError):
                self._ffmpeg.terminate()
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(self._ffmpeg.wait(), timeout=5)
            self._ffmpeg = None
        for queue in list(self._subscribers):
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(None)
        _LOGGER.debug("VD1: stream stopped, device will sleep")
        # Not after shutdown: the config entry is gone, and the callback would
        # ask a dismantled coordinator to refresh.
        if self._on_stopped is not None and not self._closed:
            self._loop.create_task(self._on_stopped())

    async def async_shutdown(self) -> None:
        self._closed = True
        if self._prewarm:
            self._prewarm.cancel()
            self._prewarm = None
        async with self._lock:
            if self._cooldown_task:
                self._cooldown_task.cancel()
            self._subscribers.clear()
            await self._stop()
