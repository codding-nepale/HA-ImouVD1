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
CONF_TURN_KEY_ID = "turn_key_id"
CONF_TURN_API_TOKEN = "turn_api_token"
DEFAULT_COOLDOWN = 10
DEFAULT_MAX_WAKES_PER_HOUR = 15
# "h264" = transcode (works everywhere: HomeKit, Alexa, all browsers).
# "copy" = raw H.265, zero CPU, but needs an HEVC-capable decoder.
CODEC_H264 = "h264"
CODEC_COPY = "copy"
DEFAULT_VIDEO_CODEC = CODEC_H264
# Resolution de sortie du transcodage H.264. Par defaut : aucune reduction.
# Mesure sur deux coeurs, a partir d'une capture reelle : 3,2x le temps reel
# en pleine resolution contre 3,4x en 1080p -- le cout est le MEME, car le
# goulot est le decodage HEVC du 2880x1620, et se passer du redimensionnement
# compense l'encodage plus gros. Les assistants vocaux, qui exigent une
# resolution standard, ont leur propre entite en 720p : cette option ne sert
# donc qu'a menager un lecteur ou un reseau particulierement limite.
RESOLUTIONS = {
    "full": None,
    "1080p": "1920:1080",
    "720p": "1280:720",
}
DEFAULT_RESOLUTION = "full"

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
API_MESSAGE_CALLBACK_SET = "/openapi/setMessageCallback"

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

# Delai de reveil mesure (a couvrir par l'ecran de chargement). Mesure
# reelle : 6 a 10 s. Vingt secondes laissent de la marge sans pouvoir, a
# elles seules, epuiser le budget du lecteur.
WAKE_TIMEOUT = 20
# Ouverture du flux local une fois le port la : deux connexions TCP et un
# Digest, avec reprises.
CONNECT_TIMEOUT = 12
# Au-dela, personne n'attend plus. Le worker de Home Assistant abandonne a
# 30 s (stream.const.SOURCE_TIMEOUT) sur un silence, en journalisant un
# opaque « Immediate exit requested » puis en reessayant sans fin. Mieux
# vaut rendre la main avant lui, avec un 503 qui se lit.
# Vingt-huit plutot que vingt-cinq : le worker abandonne a 30 s, et un 503
# rendu trois secondes avant lui laisse encore le message lisible tout en
# recuperant les secondes ou le judas se taisait encore. Renoncer coute cher :
# le worker se replie ensuite 10 s, puis 20 s.
FIRST_CHUNK_BUDGET = 28.0
# Le judas envoie 10 images par seconde sans interruption. Dix secondes
# sans un octet en sortie ne sont pas un creux : la source s'est tue, et
# le pipeline doit etre demonte plutot que de figer l'image.
STALL_TIMEOUT = 10.0
# Quand le judas raccroche de lui-meme, il refuse les connexions pendant
# un moment avant de rouvrir. On insiste pendant ce laps plutot que de
# demonter le direct : le spectateur voit une image figee quelques
# secondes au lieu d'un flux mort.
RECONNECT_BUDGET = 90.0
# Pause entre deux tentatives de reprise.
RECONNECT_PAUSE = 2.0
# Le judas emet une image cle toutes les ~4 s. Au-dela de cette attente,
# mieux vaut alimenter ffmpeg avec ce qu'on a que de tout jeter : il se
# remet seul d'une entree en plein groupe d'images, bruyamment mais
# surement, alors qu'un garde qui ne s'ouvre jamais fige le direct.
KEYFRAME_WAIT_MAX = 6.0
# Apres une reprise, ffmpeg doit retrouver une image cle avant de sortir
# quoi que ce soit : lui laisser le temps plutot que de le tuer en plein
# travail, tout en gardant une borne pour le cas ou il ne reviendrait pas.
RECONNECT_GRACE = 25.0
# Le judas ferme sa session a 60 s pile, deux fois le KeepLive-Time qu'il
# annonce, et il refuse ensuite les connexions plusieurs minutes. Plutot
# que de subir la coupure, on ouvre la session suivante avant qu'elle
# tombe et on bascule dessus : l'alimentation de ffmpeg ne s'interrompt
# jamais, donc l'image non plus.
SESSION_RENEW = 45.0
# Le judas emet une image cle toutes les ~3,9 s. En basculant sur une
# session fraiche au hasard du flux, le decodeur n'a rien d'exploitable
# jusqu'a la suivante : c'est le gel de quatre a cinq secondes observe a
# chaque relais. On laisse donc la nouvelle session murir jusqu'a son
# image cle pendant que l'ancienne continue d'alimenter.
PRIME_TIMEOUT = 10.0
# Si la session de releve n'a montre aucune image cle, on la jette et on
# retente vite : il reste quelques secondes avant la coupure, et basculer
# sans image cle rend le gel qu'on vient d'eliminer.
RENEW_RETRY = 4.0

# --- Budget de demarrage a froid -------------------------------------------
# Le worker de Home Assistant n'accorde que 30 s a av.open() au total
# (stream.const.SOURCE_TIMEOUT), go2rtc est encore plus strict. Or le demarrage
# a froid (reveil cloud + connexion Digest locale + sonde d'entree de ffmpeg)
# consomme l'essentiel de ce budget : le consommateur abandonne avant le
# premier octet, avec « Immediate exit requested ». D'ou le prechauffage.
PREWARM_TIMEOUT = 45.0  # attente max dans stream_source() avant de rendre l'URL
PREWARM_GRACE = 30.0  # duree pendant laquelle le flux reste chaud ensuite
# Un assistant vocal, lui, n'attend pas du tout. Mesure sur l'installation
# reelle : repondre a InitializeCameraStreams prenait 3,1 s, entierement
# passees a attendre le prechauffage, et l'Echo Show n'allait jamais chercher
# le flux ensuite. On ne bloque donc plus : le prechauffage demarre, l'URL
# part aussitot, et le flux monte pendant que l'assistant s'y connecte --
# le lecteur HLS, lui, dispose de 30 s.
PREWARM_ASSISTANT_TIMEOUT = 0.0
# Ce que stream_source() a le droit de faire attendre l'interface. Home
# Assistant n'accorde que 10 s a cet appel -- CAMERA_STREAM_SOURCE_TIMEOUT,
# applique dans camera/entity.py autour de « await self.stream_source() » --
# et au-dela la commande websocket echoue sur « Timeout getting stream
# source ». Mesure du 11/12 : le prechauffage, borne a 45 s, depassait
# systematiquement ; l'interface reessayait, et les 30 a 40 s observees
# etaient une suite d'echecs, pas un chargement lent. Deux secondes suffisent
# a rendre la main instantanement quand le judas est deja reveille ; le reste
# de l'attente appartient au worker de Home Assistant, qui dispose de ses
# propres 30 s (stream.const.SOURCE_TIMEOUT) pendant que la vue retient la
# connexion jusqu'au premier octet.
#
# Huit secondes, et non deux : les deux budgets s'additionnent, puisque le
# prechauffage demarre des cet appel et que l'horloge du worker ne part
# qu'ensuite. A deux secondes, la tolerance totale retombait a 30 s -- or la
# mesure du 11/12 a montre le judas restant muet 19 s apres avoir accepte le
# PLAY, la video arrivant 2 s apres que la vue eut renonce, ce qui declenchait
# une reprise a 10 puis 20 s et portait l'attente a 51 s. A huit, la tolerance
# atteint 36 s sans jamais approcher le plafond de 10 s.
PREWARM_VIEW_TIMEOUT = 8.0
# Sonde du port local. Un judas endormi ne refuse pas la connexion, il ne
# repond pas du tout : on paie donc le delai en entier, a chaque demarrage a
# froid. Or sur un reseau local une connexion qui aboutit prend quelques
# millisecondes. Une sonde trop courte ne peut pas faire depenser un reveil a
# tort : c'est l'etat renvoye par le cloud qui l'autorise, pas cette sonde.
PORT_PROBE_TIMEOUT = 0.6
# Pas de scrutation pendant le reveil. Avec l'ancienne sonde de 2 s suivie
# d'une pause de 0,5 s, on pouvait constater l'ouverture du port jusqu'a
# 2,5 s apres qu'elle a eu lieu.
PORT_POLL_INTERVAL = 0.3

# Bornes de la sonde d'entree ffmpeg. Mesure sur une capture reelle du judas
# (2880x1620, HEVC, 10 i/s) : 6,6 s -> 1,9 s avant le premier octet. Des
# valeurs plus serrees font demarrer avant l'image cle et abiment les
# premieres trames (« Could not find ref with POC 0 »).
PROBE_ANALYZEDURATION = "1000000"  # microsecondes
PROBE_SIZE = "500000"  # octets

# --- Relais TURN (Cloudflare Realtime) --------------------------------------
# L'Echo Show ne va plus chercher le HLS : mesure sur de nombreuses sessions,
# il reclame une playlist, en recoit une valide -- une sonde lancee depuis le
# reseau d'Amazon a Dublin a lu la playlist ET un segment MPEG-TS de 180 ko a
# travers Cloudflare -- et ne la telecharge jamais. La vue en direct passe par
# Alexa.RTCSessionController, donc par WebRTC. Or le media WebRTC est du
# DTLS-SRTP vers une IP et un port : il ne traverse pas le tunnel HTTP, et
# quand l'Echo est sur un autre sous-reseau, les candidats locaux sont
# injoignables. Il faut un relais que les deux bouts atteignent.
TURN_CREDENTIAL_URL = (
    "https://rtc.live.cloudflare.com/v1/turn/keys/{key}"
    "/credentials/generate-ice-servers"
)
# Cloudflare ne delivre que des identifiants courts : la cle, elle, est
# durable. Un jour de validite depasse de loin la plus longue visualisation.
TURN_TTL = 86400
# Renouveler deux heures avant l'echeance : il faut deux echecs consecutifs
# pour se retrouver sans relais.
TURN_RENEW_BEFORE = 7200
TURN_RETRY = 300
TURN_TIMEOUT = 15
