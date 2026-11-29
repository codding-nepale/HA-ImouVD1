"""An HLS playlist in MPEG-TS segments, served to voice assistants.

Home Assistant's own HLS output uses fragmented MP4 — `init.mp4` plus `.m4s`
segments — which an Echo Show will not play: it fetches the playlist and
answers "Live View isn't available". Its WebRTC alternative is worse here,
because that media never traverses an HTTP tunnel.

So this serves the one shape that both travels and plays: plain MPEG-TS
segments, over the same public HTTPS address that already carries the Alexa
directives. The camera entity hands Alexa a URL pointing here rather than at
Home Assistant's stream component.

Alexa fetches these from the internet, so unlike the local stream view this
endpoint cannot be restricted to the local network. Two unguessable tokens
guard it instead — the integration's own and a per-session one that expires
— and it serves nothing but the files ffmpeg wrote into that session's
directory.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import secrets
import shutil
import tempfile
import time
from pathlib import Path

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .const import PROBE_ANALYZEDURATION, PROBE_SIZE
from .local_stream import VD1Stream

_LOGGER = logging.getLogger(__name__)

PLAYLIST = "index.m3u8"
# A session outlives its viewer a little, so a player that reconnects finds
# it rather than waking the peephole all over again.
SESSION_IDLE = 60.0
SESSION_MAX_AGE = 3600.0
# Only ever these names, only ever inside the session's own directory.
SAFE_NAME = re.compile(r"^[a-z0-9_]+\.(ts|m3u8)$")


def _hls_args(directory: Path) -> list[str]:
    """ffmpeg writing a live HLS playlist with MPEG-TS segments."""
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        # The input switches from the holding picture to the live stream,
        # which restarts timestamps; regenerate rather than trip on the jump.
        "-fflags", "+genpts+igndts",
        "-analyzeduration", PROBE_ANALYZEDURATION, "-probesize", PROBE_SIZE,
        "-f", "mpegts", "-i", "pipe:0",
        # No microphone on this device, but assistants expect an AAC track.
        "-f", "lavfi", "-i", "anullsrc=channel_layout=mono:sample_rate=44100",
        "-vf", "scale=1280:720",
        "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
        "-crf", "23", "-g", "20",
        "-profile:v", "main", "-level", "4.0", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k", "-shortest",
        "-f", "hls",
        "-hls_time", "2",
        "-hls_list_size", "4",
        "-hls_flags", "delete_segments+independent_segments+omit_endlist",
        "-hls_segment_type", "mpegts",
        "-hls_allow_cache", "0",
        "-hls_segment_filename", str(directory / "seg%05d.ts"),
        str(directory / PLAYLIST),
    ]


class VD1HlsSession:
    """One ffmpeg writing MPEG-TS segments for one viewing."""

    def __init__(self, stream: VD1Stream) -> None:
        self.id = secrets.token_urlsafe(32)
        self._stream = stream
        self._dir: Path | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._feeder: asyncio.Task | None = None
        self._born = time.monotonic()
        self._seen = time.monotonic()

    @property
    def expired(self) -> bool:
        now = time.monotonic()
        return (now - self._seen > SESSION_IDLE) or (
            now - self._born > SESSION_MAX_AGE
        )

    def touch(self) -> None:
        self._seen = time.monotonic()

    def file(self, name: str) -> Path | None:
        """The requested file, or None when it is not one of ours."""
        if self._dir is None or not SAFE_NAME.match(name):
            return None
        candidate = self._dir / name
        # Resolve and re-check: nothing outside this session's directory.
        with contextlib.suppress(OSError):
            if candidate.resolve().parent == self._dir.resolve():
                return candidate
        return None

    async def async_start(self) -> None:
        if self._proc is not None:
            return
        loop = asyncio.get_running_loop()
        self._dir = Path(
            await loop.run_in_executor(None, tempfile.mkdtemp, "", "vd1-hls-")
        )
        self._proc = await asyncio.create_subprocess_exec(
            *_hls_args(self._dir),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        from .http_view import async_feed  # late: avoids an import cycle

        self._feeder = loop.create_task(async_feed(self._stream, self._proc))
        loop.create_task(self._log())
        _LOGGER.debug("VD1: HLS session started")

    async def _log(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        with contextlib.suppress(Exception):
            async for line in proc.stderr:
                text = line.decode("utf-8", "replace").rstrip()
                if text:
                    _LOGGER.debug("ffmpeg(hls): %s", text)

    async def async_stop(self) -> None:
        if self._feeder is not None:
            self._feeder.cancel()
            self._feeder = None
        if self._proc is not None:
            with contextlib.suppress(ProcessLookupError):
                self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                with contextlib.suppress(ProcessLookupError):
                    self._proc.kill()
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("VD1: HLS teardown: %s", exc)
            self._proc = None
        if self._dir is not None:
            directory, self._dir = self._dir, None
            with contextlib.suppress(Exception):
                await asyncio.get_running_loop().run_in_executor(
                    None, lambda: shutil.rmtree(directory, ignore_errors=True)
                )
        _LOGGER.debug("VD1: HLS session stopped")


class VD1HlsManager:
    """Holds the live sessions and reaps the ones nobody is watching."""

    def __init__(self, hass: HomeAssistant, stream: VD1Stream, base_url: str) -> None:
        self._hass = hass
        self._stream = stream
        self._base = base_url
        self._sessions: dict[str, VD1HlsSession] = {}

    async def async_open(self) -> str:
        """Start a session and return the path to its playlist."""
        await self.async_reap()
        session = VD1HlsSession(self._stream)
        await session.async_start()
        self._sessions[session.id] = session
        return f"{self._base}/hls/{session.id}/{PLAYLIST}"

    def get(self, session_id: str) -> VD1HlsSession | None:
        return self._sessions.get(session_id)

    async def async_reap(self) -> None:
        for session_id, session in list(self._sessions.items()):
            if session.expired:
                self._sessions.pop(session_id, None)
                await session.async_stop()

    async def async_shutdown(self) -> None:
        for session in list(self._sessions.values()):
            await session.async_stop()
        self._sessions.clear()


class VD1HlsView(HomeAssistantView):
    """Serves one session's playlist and segments, to the internet.

    Alexa fetches these from its own servers, so Home Assistant's
    authentication is out of the question and so is a local-network check.
    What stands in their place: the integration token in the path, a
    per-session token that expires, a name that has to match one ffmpeg
    itself would write, and a resolved path that has to sit inside that
    session's directory.
    """

    requires_auth = False
    cors_allowed = True

    def __init__(self, token: str, manager: VD1HlsManager) -> None:
        self._token = token
        self._manager = manager
        self.url = "/api/imou_vd1_local/{token}/hls/{session}/{filename}"
        self.name = "api:imou_vd1_local:hls"

    async def get(
        self, request: web.Request, token: str, session: str, filename: str
    ) -> web.StreamResponse:
        # Bytes, not str: compare_digest raises on non-ASCII, and this
        # value arrives straight from the URL.
        if not secrets.compare_digest(
            token.encode("utf-8", "ignore"), self._token.encode()
        ):
            raise web.HTTPNotFound
        live = self._manager.get(session)
        if live is None or live.expired:
            raise web.HTTPNotFound
        path = live.file(filename)
        if path is None:
            raise web.HTTPNotFound
        live.touch()

        loop = asyncio.get_running_loop()
        try:
            data = await loop.run_in_executor(None, path.read_bytes)
        except OSError:
            # ffmpeg has not written it yet, or has already rotated it out.
            raise web.HTTPNotFound from None

        kind = (
            "application/vnd.apple.mpegurl"
            if filename.endswith(".m3u8")
            else "video/mp2t"
        )
        return web.Response(
            body=data,
            content_type=kind,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
