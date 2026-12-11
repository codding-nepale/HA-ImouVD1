"""Camera entity: local live view, with a saved last frame and a wake
percentage overlay while the stream is coming up."""

from __future__ import annotations

import io
import logging
import subprocess
import time

from homeassistant.components.camera import (
    Camera,
    CameraEntityFeature,
    WebRTCClientConfiguration,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from datetime import timedelta

from . import VD1Runtime
from .const import (
    DOMAIN,
    PREWARM_ASSISTANT_TIMEOUT,
    PREWARM_VIEW_TIMEOUT,
    PROBE_ANALYZEDURATION,
    PROBE_SIZE,
)
from .entity import VD1Entity

_LOGGER = logging.getLogger(__name__)
SNAPSHOT_INTERVAL = timedelta(seconds=15)
# Home Assistant asks for a still this often when it serves the camera as a
# still stream. Twice a second is what turns the loading screen into an
# animation instead of a frozen picture.
# Four stills a second. At two the spinner jumped a hundred and eighty
# degrees between frames, which reads as a freeze rather than a turn.
FRAME_INTERVAL = 0.25
# A turn every two seconds: forty-five degrees per frame at that rate,
# slow enough to follow and fast enough to look alive.
SPINNER_PERIOD = 2.0
# While the peephole wakes, push the state this often so the interface
# fetches a new picture even on the paths that only refresh on a change.
WAKING_TICK = timedelta(milliseconds=500)
# Lower bound between two real frame grabs, each of which spawns ffmpeg.
GRAB_INTERVAL = 5.0
# The loading screen is drawn at this width: it is redrawn twice a second, and
# re-encoding a 2880-pixel-wide JPEG that often would cost far more than it is
# worth for a placeholder.
OVERLAY_WIDTH = 1280


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime: VD1Runtime = hass.data[DOMAIN][entry.entry_id]
    primary = VD1Camera(runtime)
    async_add_entities([primary, VD1AssistantCamera(runtime, primary)])


class VD1Camera(VD1Entity, Camera):
    """Local live view. Pipeline runs only while the HTTP stream is read."""

    _attr_name = None
    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_frame_interval = FRAME_INTERVAL

    def __init__(self, runtime: VD1Runtime) -> None:
        VD1Entity.__init__(self, runtime.coordinator)
        Camera.__init__(self)
        self._runtime = runtime
        self._attr_unique_id = f"{runtime.coordinator.device_id}_camera"
        self._last_image: bytes | None = None
        self._last_grab = 0.0
        # Blurred backdrop of the loading screen, kept between frames: it only
        # changes when a new picture is saved.
        self._overlay_src: bytes | None = None
        self._overlay_base = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._register_snapshot_timer()

    def _register_snapshot_timer(self) -> None:
        # Keep a fresh last frame while streaming, so the card still shows the
        # last view once the device sleeps again.
        self.async_on_remove(
            async_track_time_interval(self.hass, self._snapshot, SNAPSHOT_INTERVAL)
        )
        # And keep the loading screen moving: some of the interface only asks
        # for a new picture when the entity says something changed, so a
        # still image would simply sit there.
        self.async_on_remove(
            async_track_time_interval(self.hass, self._tick_while_waking, WAKING_TICK)
        )

    @callback
    def _tick_while_waking(self, _now) -> None:
        if self._runtime.stream.is_waking:
            self.async_write_ha_state()

    async def _snapshot(self, _now) -> None:
        if self._runtime.stream.is_streaming:
            self._last_grab = time.monotonic()
            frame = await self.hass.async_add_executor_job(
                self._grab_frame, f"{self._runtime.stream_url}?tap=1"
            )
            if frame:
                self._last_image = frame

    @property
    def is_streaming(self) -> bool:
        # Reflect the real pipeline so the state reads "streaming" while live
        # (instead of a static idle).
        return self._runtime.stream.is_streaming

    async def stream_source(self) -> str | None:
        """Start the pipeline, then hand the URL over without lingering.

        This call is on a short leash: Home Assistant allows it ten
        seconds flat and answers the interface with "Timeout getting
        stream source" the moment it runs over. A cold start takes longer
        than that on its own -- cloud wake, local connection, the
        peephole's next keyframe -- so waiting it out here turned every
        first click into a failure the interface then retried, which is
        where the thirty to forty seconds came from.

        So wait only long enough to come back hot when the peephole is
        already up, and otherwise let go. The warm-up carries on in the
        background, and the stream worker that opens this URL has its own
        thirty seconds, which the view spends holding the connection open
        until real video arrives.
        """
        if not await self._runtime.stream.async_prewarm(
            timeout=PREWARM_VIEW_TIMEOUT
        ):
            _LOGGER.debug("VD1: handing over a stream that is still warming up")
        return self._runtime.stream_url

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Still image. Never wakes the device.

        - waking: the loading screen, redrawn on every call so it animates;
        - streaming: the saved frame, refreshed at most every GRAB_INTERVAL;
        - idle: the last saved frame.

        Home Assistant calls this twice a second while it serves the still
        stream, so nothing here may spawn a process on every call.
        """
        stream = self._runtime.stream
        if stream.is_waking:
            return await self.hass.async_add_executor_job(
                self._overlay, self._last_image, stream.wake_progress
            )
        if stream.is_streaming:
            now = time.monotonic()
            if now - self._last_grab >= GRAB_INTERVAL:
                self._last_grab = now
                frame = await self.hass.async_add_executor_job(
                    self._grab_frame, f"{self._runtime.stream_url}?tap=1"
                )
                if frame:
                    self._last_image = frame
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

    def _backdrop(self, last_image: bytes | None):
        """Blurred, darkened, downscaled backdrop — built once, then reused.

        Rebuilding this on every frame would mean decoding, blurring and
        rescaling a 2880×1620 JPEG twice a second. It only changes when a new
        picture is saved, so it is cached against the bytes it came from.
        """
        from PIL import Image, ImageFilter

        if self._overlay_base is not None and self._overlay_src is last_image:
            return self._overlay_base

        if last_image:
            base = Image.open(io.BytesIO(last_image)).convert("RGB")
            if base.width > OVERLAY_WIDTH:
                height = round(base.height * OVERLAY_WIDTH / base.width)
                base = base.resize((OVERLAY_WIDTH, height), Image.BILINEAR)
            base = base.filter(ImageFilter.GaussianBlur(6))
            base = Image.blend(base, Image.new("RGB", base.size, (0, 0, 0)), 0.45)
        else:
            base = Image.new("RGB", (OVERLAY_WIDTH, OVERLAY_WIDTH * 9 // 16), (18, 18, 18))

        self._overlay_src = last_image
        self._overlay_base = base
        return base

    def _overlay(self, last_image: bytes | None, percent: int) -> bytes | None:
        """The loading screen: percentage, progress bar, and a spinning arc.

        The arc is driven by the clock rather than by the percentage, so the
        screen keeps moving through a step that takes its time — a stalled
        number on a still picture reads as a freeze, not as waiting.
        """
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            return last_image

        try:
            base = self._backdrop(last_image)
        except Exception:  # noqa: BLE001 - a corrupt saved frame must not break the view
            base = Image.new("RGB", (OVERLAY_WIDTH, OVERLAY_WIDTH * 9 // 16), (18, 18, 18))

        img = base.copy()
        draw = ImageDraw.Draw(img)
        w, h = img.size
        orange = (232, 147, 19)  # Imou brand orange

        text = f"{percent}%"
        try:
            from PIL import ImageFont

            font = ImageFont.load_default(size=int(h * 0.18))
        except Exception:  # noqa: BLE001
            font = None
        bbox = draw.textbbox((0, 0), text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        cx, cy = w / 2, h / 2
        draw.text(
            (cx - tw / 2, cy - th / 2 - bbox[1]), text, fill=(255, 255, 255), font=font
        )

        # Arc turning at one revolution per second, independent of progress.
        radius = h * 0.24  # rings the number without reaching the bar
        start = (time.monotonic() / SPINNER_PERIOD * 360) % 360
        draw.arc(
            [cx - radius, cy - radius, cx + radius, cy + radius],
            start=start,
            end=start + 90,
            fill=orange,
            width=max(3, int(h * 0.012)),
        )

        bar_w = int(w * 0.5)
        bx = int(cx - bar_w / 2)
        by = int(h * 0.88)
        thickness = max(6, int(h * 0.014))
        draw.rounded_rectangle(
            [bx, by, bx + bar_w, by + thickness], radius=thickness // 2,
            fill=(70, 70, 70),
        )
        filled = int(bar_w * max(0, min(100, percent)) / 100)
        if filled > 0:
            draw.rounded_rectangle(
                [bx, by, bx + filled, by + thickness], radius=thickness // 2,
                fill=orange,
            )

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        return buf.getvalue()


class VD1AssistantCamera(VD1Camera):
    """The same peephole, in the shape voice assistants expect.

    Expose *this* entity to Alexa, Google or HomeKit rather than the main
    one: it is 1280×720 H.264 with a silent AAC track, the format their
    hardware insists on. The main camera keeps the full resolution for
    everything else, and only one pipeline ever runs — this entity feeds off
    the same one.

    Kept out of sight: it is plumbing for the assistants, not a second
    camera to put on a dashboard. Hidden in the registry, and deliberately
    *not* attached to the VD1 device — Home Assistant lists every entity of
    a device on its page, hidden ones included, where it would sit forever
    labelled "(Hidden) · Streaming" with nothing for anyone to do about it.

    It still appears under the integration's entities if you go looking, and
    that is where to unhide it should you ever want to watch it.

    WebRTC is left attached on purpose. Home Assistant 2026.11 added
    `Alexa.RTCSessionController`, and that is the interface an Echo Show
    now uses for live view; Home Assistant advertises it only when this
    entity's capabilities carry `StreamType.WEB_RTC`, which it reads once,
    at discovery time. Suppressing the provider to force HLS left Alexa
    holding `Alexa.CameraStreamController` alone: it asked for a playlist,
    was handed a working one, and never once fetched it. The HLS session
    below stays as the fallback for clients that do still read it.
    """

    # has_entity_name would prefix the device name, and there is no device
    # here; the name is spelled out so the entity id stays readable.
    _attr_has_entity_name = False
    _attr_entity_registry_visible_default = False

    def __init__(self, runtime: VD1Runtime, primary: VD1Camera) -> None:
        super().__init__(runtime)
        self._primary = primary
        self._attr_unique_id = f"{runtime.coordinator.device_id}_camera_assistant"
        device = runtime.coordinator.data
        name = device.device_name if device else "Imou VD1"
        self._attr_name = f"{name} assistants"

    @property
    def device_info(self) -> None:
        """No device on purpose — see the class docstring."""
        return None

    def _register_snapshot_timer(self) -> None:
        """No timer here: the main camera already keeps the frame we show."""

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        return await self._primary.async_camera_image(width, height)

    @callback
    def _async_get_webrtc_client_configuration(self) -> WebRTCClientConfiguration:
        """Offer Alexa a relay alongside our own addresses.

        Home Assistant appends the instance-wide ICE servers to whatever
        this returns, so putting the relay here keeps it to this entity
        and leaves every other camera on the instance negotiating exactly
        as it did before.

        Without it, the only candidates on offer are this machine's own
        addresses. An Echo Show on another subnet, reaching Home Assistant
        only by its public name, cannot use a single one of them.
        """
        config = super()._async_get_webrtc_client_configuration()
        if (turn := self._runtime.turn) is not None:
            config.configuration.ice_servers.extend(turn.ice_servers())
        return config

    async def async_create_stream(self):
        """Hand out our own MPEG-TS playlist instead of Home Assistant's.

        Home Assistant's HLS is fragmented MP4 — `init.mp4` and `.m4s` — and
        an Echo Show will not play it, as it showed by fetching the playlist
        and then reporting the view unavailable. The camera helper only asks
        a stream for `add_provider`, `start` and `endpoint_url`, so a small
        stand-in is enough to point Alexa at MPEG-TS instead.
        """
        return _AssistantStream(self._runtime)

    async def stream_source(self) -> str | None:
        # Never make an assistant wait. Its directive has a budget of a few
        # seconds; blocking through a cold start the way the main camera
        # does gets the Echo Show answering "the camera is not responding,
        # a problem occurred with the device's skill". So give the warm-up a
        # brief head start — instant when the peephole is already awake —
        # then hand the URL over and let it finish in the background.
        if not await self._runtime.stream.async_prewarm(
            timeout=PREWARM_ASSISTANT_TIMEOUT
        ):
            _LOGGER.debug("VD1: assistant served a stream that is still warming up")
        return self._runtime.assistant_url


class _AssistantStream:
    """Stand-in for a Home Assistant Stream, serving our own HLS.

    Only the handful of methods `camera.helper.async_stream_endpoint_url`
    touches: it adds a provider, starts the stream, and asks for its URL.
    """

    def __init__(self, runtime: VD1Runtime) -> None:
        self._runtime = runtime
        self._url: str | None = None

    def add_provider(self, fmt: str, timeout: int | None = None) -> None:
        """Nothing to add: this stream only ever speaks HLS."""

    async def start(self) -> None:
        self._url = await self._runtime.hls.async_open()

    async def stop(self) -> None:
        """Sessions retire by themselves once nobody fetches them."""

    def endpoint_url(self, fmt: str) -> str:
        if self._url is None:
            raise HomeAssistantError("VD1 assistant stream was not started")
        return self._url
