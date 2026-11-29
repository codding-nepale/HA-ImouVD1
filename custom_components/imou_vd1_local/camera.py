"""Camera entity: local live view, with a saved last frame and a wake
percentage overlay while the stream is coming up."""

from __future__ import annotations

import io
import logging
import subprocess

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from datetime import timedelta

from . import VD1Runtime
from .const import DOMAIN, PROBE_ANALYZEDURATION, PROBE_SIZE
from .entity import VD1Entity

_LOGGER = logging.getLogger(__name__)
SNAPSHOT_INTERVAL = timedelta(seconds=15)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime: VD1Runtime = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([VD1Camera(runtime)])


class VD1Camera(VD1Entity, Camera):
    """Local live view. Pipeline runs only while the HTTP stream is read."""

    _attr_name = None
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, runtime: VD1Runtime) -> None:
        VD1Entity.__init__(self, runtime.coordinator)
        Camera.__init__(self)
        self._runtime = runtime
        self._attr_unique_id = f"{runtime.coordinator.device_id}_camera"
        self._last_image: bytes | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Keep a fresh last frame while streaming, so the card still shows the
        # last view once the device sleeps again.
        self.async_on_remove(
            async_track_time_interval(self.hass, self._snapshot, SNAPSHOT_INTERVAL)
        )

    async def _snapshot(self, _now) -> None:
        if self._runtime.stream.is_streaming:
            frame = await self.hass.async_add_executor_job(
                self._grab_frame, self._runtime.stream_url
            )
            if frame:
                self._last_image = frame

    @property
    def is_streaming(self) -> bool:
        # Reflect the real pipeline so the state reads "streaming" while live
        # (instead of a static idle).
        return self._runtime.stream.is_streaming

    async def stream_source(self) -> str | None:
        # Wake the peephole and get the pipeline running *before* handing the
        # URL over. Home Assistant and go2rtc both start a hard timer the
        # moment they open it, and the cold start alone can outlast it; this
        # is the one place the wait costs nothing.
        if not await self._runtime.stream.async_prewarm():
            _LOGGER.warning(
                "VD1: stream not ready yet; the viewer may need a second try"
            )
        return self._runtime.stream_url

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Still image. Never wakes the device.

        - streaming: grab a fresh frame and save it;
        - waking: show the last frame with the loading percentage;
        - idle: show the last saved frame.
        """
        stream = self._runtime.stream
        if stream.is_streaming:
            frame = await self.hass.async_add_executor_job(
                self._grab_frame, self._runtime.stream_url
            )
            if frame:
                self._last_image = frame
            return self._last_image
        if stream.is_waking:
            return await self.hass.async_add_executor_job(
                self._overlay, self._last_image, stream.wake_progress
            )
        return self._last_image

    @staticmethod
    def _grab_frame(url: str) -> bytes | None:
        try:
            out = subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    # Same bounded probe as the pipeline: ffmpeg's default
                    # 5 s analysis would eat half the timeout below.
                    "-analyzeduration", PROBE_ANALYZEDURATION,
                    "-probesize", PROBE_SIZE,
                    "-i", url, "-frames:v", "1",
                    "-f", "image2", "-c:v", "mjpeg", "pipe:1",
                ],
                capture_output=True,
                timeout=10,
                check=False,
            )
            return out.stdout or None
        except (subprocess.TimeoutExpired, OSError):
            return None

    @staticmethod
    def _overlay(last_image: bytes | None, percent: int) -> bytes | None:
        """Draw the loading percentage over the last frame (or a dark frame)."""
        try:
            from PIL import Image, ImageDraw, ImageFilter
        except ImportError:
            return last_image

        if last_image:
            base = Image.open(io.BytesIO(last_image)).convert("RGB")
            base = base.filter(ImageFilter.GaussianBlur(6))
            overlay = Image.new("RGB", base.size, (0, 0, 0))
            base = Image.blend(base, overlay, 0.45)
        else:
            base = Image.new("RGB", (1280, 720), (18, 18, 18))

        draw = ImageDraw.Draw(base)
        w, h = base.size
        text = f"{percent}%"
        # Scale the text to the frame without bundling a font.
        try:
            from PIL import ImageFont

            font = ImageFont.load_default(size=int(h * 0.18))
        except Exception:  # noqa: BLE001
            font = None
        bbox = draw.textbbox((0, 0), text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text(
            ((w - tw) / 2, (h - th) / 2 - bbox[1]),
            text,
            fill=(255, 255, 255),
            font=font,
        )
        # Thin progress bar under the number.
        bar_w = int(w * 0.5)
        bx = (w - bar_w) // 2
        by = int(h * 0.72)
        draw.rounded_rectangle(
            [bx, by, bx + bar_w, by + 10], radius=5, fill=(70, 70, 70)
        )
        draw.rounded_rectangle(
            [bx, by, bx + int(bar_w * percent / 100), by + 10],
            radius=5,
            fill=(232, 147, 19),  # Imou brand orange
        )

        buf = io.BytesIO()
        base.save(buf, format="JPEG", quality=80)
        return buf.getvalue()
