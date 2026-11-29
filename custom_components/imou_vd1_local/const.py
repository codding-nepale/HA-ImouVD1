"""Constantes de l'intégration Imou VD1 (local)."""

from __future__ import annotations

DOMAIN = "imou_vd1_local"

# Config entry
CONF_APP_ID = "app_id"
CONF_APP_SECRET = "app_secret"
CONF_DEVICE_ID = "device_id"
CONF_HOST = "host"
CONF_PASSWORD = "password"

# Options
CONF_COOLDOWN = "cooldown_seconds"
CONF_MAX_WAKES_PER_HOUR = "max_wakes_per_hour"
CONF_VIDEO_CODEC = "video_codec"
CONF_RESOLUTION = "resolution"
DEFAULT_COOLDOWN = 10
DEFAULT_MAX_WAKES_PER_HOUR = 15
# "h264" = transcode (works everywhere: HomeKit, Alexa, all browsers).
# "copy" = raw H.265, zero CPU, but needs an HEVC-capable decoder.
CODEC_H264 = "h264"
CODEC_COPY = "copy"
DEFAULT_VIDEO_CODEC = CODEC_H264
# Output resolution for the H.264 transcode. Alexa/Echo Show need a standard
# resolution; 1080p is the compatible default and plenty for a door viewer.
RESOLUTIONS = {
    "full": None,
    "1080p": "1920:1080",
    "720p": "1280:720",
}
DEFAULT_RESOLUTION = "1080p"

# Cloud
CLOUD_HOST_DEFAULT = "openapi.easy4ip.com"
CLOUD_HOSTS = {
    "Imou Life (défaut)": "openapi.easy4ip.com",
    "Europe (Francfort)": "openapi-fk.easy4ip.com",
    "Singapour": "openapi-sg.easy4ip.com",
    "Amérique du Nord (Oregon)": "openapi-or.easy4ip.com",
    "Chine": "openapi.lechange.cn",
}

# Endpoints cloud (appeles via async_request_api)
API_DEVICES = "/openapi/v2/device.detail.page"
API_WAKE = "/openapi/wakeUpDevice"
API_PROPERTY_SET = "/openapi/v2/device.property.set"

# Etat appareil
STATUS_ONLINE = "online"
STATUS_SLEEP = "sleep"
STATUS_OFFLINE = "offline"

# Reseau local du VD1 (mesure 2026-11-28)
VIDEO_PORT = 8086
LOCAL_USER = "admin"
# Reglage a desactiver imperativement : avec TLS, le 8086 refuse le flux clair.
PROP_TLS = "network.service.tls"

# Intervalle de rafraichissement cloud (frugal : voir budget quota du design)
CLOUD_POLL_MINUTES = 30

# Delai de reveil mesure (a couvrir par l'ecran de chargement)
WAKE_TIMEOUT = 30

# --- Budget de demarrage a froid -------------------------------------------
# Le worker de Home Assistant n'accorde que 30 s a av.open() au total
# (stream.const.SOURCE_TIMEOUT), go2rtc est encore plus strict. Or le demarrage
# a froid (reveil cloud + connexion Digest locale + sonde d'entree de ffmpeg)
# consomme l'essentiel de ce budget : le consommateur abandonne avant le
# premier octet, avec « Immediate exit requested ». D'ou le prechauffage.
PREWARM_TIMEOUT = 45.0  # attente max dans stream_source() avant de rendre l'URL
PREWARM_GRACE = 30.0  # duree pendant laquelle le flux reste chaud ensuite

# Bornes de la sonde d'entree ffmpeg. Mesure sur une capture reelle du judas
# (2880x1620, HEVC, 10 i/s) : 6,6 s -> 1,9 s avant le premier octet. Des
# valeurs plus serrees font demarrer avant l'image cle et abiment les
# premieres trames (« Could not find ref with POC 0 »).
PROBE_ANALYZEDURATION = "1000000"  # microsecondes
PROBE_SIZE = "500000"  # octets
