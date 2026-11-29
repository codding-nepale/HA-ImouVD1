# Imou VD1 (local) — Home Assistant integration

**Local** live view for the **Imou VD1** door viewer, with **automatic
wake-up and sleep**: the peephole sleeps, wakes when you open the camera, and
goes back to sleep when nobody is watching — just like the app, without
draining the battery.

> At install time you only enter your **App ID** and **App Secret** from the
> Imou Open Platform. The integration discovers the VD1, retrieves and
> decrypts its local password, and configures everything automatically.

## What is local, what is not

| Function | Path |
|---|---|
| **Live video** | 100% local (port 8086, H.265 from the device, never through the cloud) |
| **Wake-up** | Imou cloud (one API call per viewing — the only possible path on this hardware) |
| **Events** (doorbell, motion) | Cloud push to a Home Assistant webhook |
| **Status, battery** | Cloud read, every 30 min |

The VD1 exposes **no RTSP and no ONVIF**, and **cannot** be woken locally
(verified: Wake-on-LAN, Dahua discovery, etc. — nothing works). Cloud wake-up
is therefore structural, not a design choice. It costs one API call per
viewing, negligible against the monthly free tier.

## Requirements

- Home Assistant 2024.11 or newer (bundled go2rtc).
- `ffmpeg` available (shipped with Home Assistant OS).
- An **Imou Open Platform** account (open.imoulife.com) with an app, for the
  App ID and App Secret.
- For **push events**: Home Assistant reachable from the internet (Nabu Casa,
  reverse proxy, Cloudflare Tunnel…). Local live view works without it.

## Entities

- **Camera** — the local live view (H.264, full 2880×1620 by default; see
  *Video format* below).
- **Camera "… assistants"** — the same view at 1280×720 with a silent AAC
  track, for Alexa, Google and HomeKit. Hidden, and kept off the device
  page; see *Voice assistants* below.
- **Sensors** — status (`online`/`sleep`/`offline`), battery, wake-ups over
  the rolling hour (diagnostic).
- **Buttons** — Wake now, Reboot.
- **Event** — Doorbell. **Binary sensor** — Motion. *(Via cloud push; the
  exact doorbell event type is confirmed under real conditions.)*

## Turn "Preload stream" OFF

In *Settings → Devices & Services → Entities → the camera → cog → Advanced*,
leave **Preload stream** disabled.

The VD1 is a battery peephole that sleeps. Preloading tells Home Assistant and
go2rtc to hold the stream open permanently: the peephole never sleeps, the
battery drains, and every failed reconnection wakes it again. It also makes
go2rtc's `preload.enable` call time out, because this stream only comes up
once something asks for it.

## Going back to sleep

The peephole sleeps a few seconds after the **last viewer** disconnects. Only
real viewers count — Home Assistant's stream worker and go2rtc. The thumbnail
refresher reads the stream as a *tap*: it takes whatever is already flowing,
never starts the pipeline and never defers the sleep. Otherwise a dashboard
left open, refreshing its thumbnail every few seconds, would reset the
shutdown timer forever and the peephole would never sleep.

The delay is the **cool-down** in the integration options (10 s by default).
Expect up to half a minute on top, which is go2rtc and Home Assistant letting
go of their own ends.

## Video format

The VD1 films in **H.265** at 2880×1620, fixed by the hardware (forcing H.264
through the API is not supported on this model). By default the integration
**transcodes to H.264 and keeps the full 2880×1620**, because voice
assistants and most browsers refuse HEVC. Transcoding runs only while someone
is watching, and uses VAAPI when `/dev/dri/renderD128` exists, software
`libx264` otherwise — measured at 3.2× real time on two cores, so a GPU is
not required.

Scaling down buys nothing: the same capture transcodes at 3.4× real time at
1080p, because the bottleneck is decoding the 2880×1620 HEVC, not encoding.
Voice assistants, which do insist on a standard resolution, have their own
720p entity (see below), so lower this only for a player or a network that
genuinely cannot take the full stream.

Codec and resolution are both in the integration options. If you only ever
watch in a browser with a working HEVC decoder, switch the codec to **copy**:
the H.265 frames are then repackaged as-is, at nearly zero CPU cost.

## Voice assistants (Alexa, Google, HomeKit)

The integration creates **two** camera entities:

| Entity | Format | For |
|---|---|---|
| `camera.<name>` | H.264, full 2880×1620, no audio | Home Assistant, browsers |
| `camera.<name>_assistants` | H.264 Main, 1280×720, silent AAC | voice assistants |

**Expose the `_assistants` one**, never the main camera. It is plumbing
rather than a second camera, so it is hidden and deliberately not attached
to the VD1 device: Home Assistant lists every entity of a device on its
page, hidden ones included, and this one has no business sitting there. Find
it under the integration's entities if you ever want to unhide it.

```yaml
alexa:
  smart_home:
    filter:
      include_entities:
        - camera.front_door_assistants
```

### Why a separate entity

Home Assistant advertises exactly one camera configuration to an assistant —
for Alexa, `alexa/capabilities.py` declares HLS 1280×720 H.264 with AAC — and
then serves whatever the camera produces, unchanged. Phone apps play anything
they can decode, so a mismatch goes unnoticed there; the dedicated hardware
holds you to the promise. An **Echo Show** answers *"a problem occurred
connecting to the device"* when it meets a 2880×1620 stream with no audio
track at all. Google's displays and HomeKit want the same H.264 baseline.

Only one pipeline ever runs: the `_assistants` entity re-encodes the main
stream, and only while an assistant is watching — measured at 9.6× real time
on two cores, since decoding H.264 costs far less than the HEVC decode
already paid upstream.

### What the assistant needs from your instance

Home Assistant must be reachable at a public **HTTPS URL on port 443 with a
trusted certificate** — no IP address, no custom port. A tunnel or reverse
proxy satisfies this; a self-signed certificate does not.

One caveat on the Alexa YAML: `select` entities have **no Alexa adapter** in
Home Assistant, so listing one exposes nothing. The registered domains are
`switch`, `light`, `climate`, `cover`, `fan`, `lock`, `number`, `sensor`
(temperature only), `binary_sensor`, `camera` and a few more.

## Who can read the stream

The video is served over an internal Home Assistant URL carrying an
unguessable token, and the view **only answers callers on the local network**.
Home Assistant writes that URL into its logs, so the token travels wherever
your logs go; the local-only check is what keeps a leaked token useless from
the internet. Restarting Home Assistant issues a new token.

## Installation

[![Open your Home Assistant instance and open this repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=codding-nepale&repository=HA-ImouVD1&category=integration)

The button opens this repository straight in HACS on your own instance — click
it, then **Download**.

<details>
<summary>By hand, if the button does not work</summary>

1. HACS → menu → *Custom repositories* → add
   `https://github.com/codding-nepale/HA-ImouVD1`, category *Integration*.
2. Download "Imou VD1 (local)".

</details>

Then, in both cases:

1. Restart Home Assistant.
2. *Settings → Devices & Services → Add Integration* → Imou VD1.
3. Enter App ID, App Secret, pick the data center, then the VD1.

## License

MIT. Builds on `pyimouapi` (MIT, Imou team). The local protocol was documented
through reverse engineering, informed by
[neskvern/home-assistant-imou-vd1-local](https://github.com/neskvern/home-assistant-imou-vd1-local)
(protocol facts only, code rewritten from scratch).

"Imou" is a trademark of its owner, used for identification only and implying
no affiliation or endorsement.
