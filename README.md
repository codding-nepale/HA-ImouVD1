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

## Video format

The VD1 films in **H.265** at 2880×1620, fixed by the hardware (forcing H.264
through the API is not supported on this model). By default the integration
**transcodes to H.264 and keeps the full 2880×1620**, because HomeKit, Alexa
and most browsers refuse HEVC. Transcoding runs only while someone is
watching, and uses VAAPI when `/dev/dri/renderD128` exists, software
`libx264` otherwise — measured at 3.2× real time on two cores, so a GPU is
not required.

Scaling down buys nothing: the same capture transcodes at 3.4× real time at
1080p, because the bottleneck is decoding the 2880×1620 HEVC, not encoding.
Pick **1080p** only for a player that insists on a standard resolution —
Alexa and the Echo Show do.

Codec and resolution are both in the integration options. If you only ever
watch in a browser with a working HEVC decoder, switch the codec to **copy**:
the H.265 frames are then repackaged as-is, at nearly zero CPU cost.

## Who can read the stream

The video is served over an internal Home Assistant URL carrying an
unguessable token, and the view **only answers callers on the local network**.
Home Assistant writes that URL into its logs, so the token travels wherever
your logs go; the local-only check is what keeps a leaked token useless from
the internet. Restarting Home Assistant issues a new token.

## Installation (HACS custom repository)

1. HACS → menu → *Custom repositories* → add
   `https://github.com/codding-nepale/imou-vd1-local`, category *Integration*.
2. Install "Imou VD1 (local)", restart Home Assistant.
3. *Settings → Devices & Services → Add Integration* → Imou VD1.
4. Enter App ID, App Secret, pick the data center, then the VD1.

## License

MIT. Builds on `pyimouapi` (MIT, Imou team). The local protocol was documented
through reverse engineering, informed by
[neskvern/home-assistant-imou-vd1-local](https://github.com/neskvern/home-assistant-imou-vd1-local)
(protocol facts only, code rewritten from scratch).

"Imou" is a trademark of its owner, used for identification only and implying
no affiliation or endorsement.
