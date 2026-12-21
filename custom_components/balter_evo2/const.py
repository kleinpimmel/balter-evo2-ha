"""Constants for the Balter EVO 2 Door Station integration.

Supports door stations built on the Qualvision / Quvii platform and sold under
several OEM brands (Balter EVO, Homaxi, ...). The cloud REST protocol and the
application-layer frame formats were reverse-engineered by the community
integration balter-evo-ha (MIT licensed, https://github.com/LucaHerrero/balter-evo-ha);
the constants below are adapted from its ``const.py``. The local transport of
this integration is a plain TCP connection to the station (port 34567).

This integration is unofficial and not affiliated with Qualvision, Quvii,
Balter or Homaxi.
"""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "balter_evo2"

PLATFORMS: list[Platform] = [Platform.CAMERA, Platform.LOCK]

# --- Local station transport -------------------------------------------------

# The station serves its video + control channel on this TCP port.
STATION_PORT = 34567

# --- Config entry data / options keys ----------------------------------------

# Account e-mail and password use homeassistant.const.CONF_EMAIL / CONF_PASSWORD.
# Entry data additionally holds the self-generated 16-hex installation id.
CONF_CLIENT_ID = "client_id"
# LAN address of the station (per device; also an options override).
CONF_HOST = "host"
CONF_DOOR_PIN = "door_pin"
CONF_WARM_IDLE = "warm_idle"
CONF_STREAM_DURATION = "stream_duration"
CONF_SNAPSHOT_TTL = "snapshot_ttl"

# --- Timeouts (seconds) -------------------------------------------------------

# Waiting for the station's setup echo / first valid control frame after connect.
LOGIN_TIMEOUT = 8.0
# Generic timeout for one cloud REST request.
REQUEST_TIMEOUT = 15
# Application keepalive interval, both directions, on every open connection.
KEEPALIVE_INTERVAL = 10.0

# --- Lock ----------------------------------------------------------------------

# A door-release relay is momentary: after unlocking it buzzes open and re-locks on
# its own. We surface it as a lock and optimistically flip back to "locked" after
# this delay. Kept comfortably long so the "unlocked" state stays visible in the UI
# -- important for remote users who cannot hear the relay.
RELOCK_DELAY = 8

# Lock created when the cloud reports no sub-devices for a station.
# door=1 / lock=1 is the door opener of every EVO 2 station (verified live).
DEFAULT_LOCK = {
    "code": "door1-lock1",
    "name": "Door opener",
    "door": 1,
    "locknumber": 1,
}

# Where unknown station variants are to be reported.
ISSUE_URL = "https://github.com/kleinpimmel/balter-evo2-ha/issues"

# --- Camera --------------------------------------------------------------------

# Entity service of the camera: record a short MP4 clip and write it to disk.
SERVICE_RECORD_CLIP = "record_clip"
ATTR_FILENAME = "filename"
ATTR_SECONDS = "seconds"
RECORD_CLIP_MIN_SECONDS = 1
RECORD_CLIP_MAX_SECONDS = 30

# Maximum duration of one live stream. The station cannot tolerate a permanently
# open session (it would block the doorbell and other residents), so every live
# stream is bounded and the station slot is released afterwards.
STREAM_DURATION = 90.0
DEFAULT_STREAM_DURATION = STREAM_DURATION

# How long to wait for a live stream to end cleanly on entity removal before it
# is aborted.
STREAM_STOP_TIMEOUT = 5.0

# The camera shows a stored still (the last frame of the latest live view) and
# never opens a station session just because a dashboard is on screen. This
# optional age makes it fetch a fresh still by itself once the stored one is
# older; 0 (the default) turns that off, so the station is only ever contacted
# for a live view, an explicit snapshot refresh or a door command.
SNAPSHOT_TTL_NEVER = 0.0
DEFAULT_SNAPSHOT_TTL = SNAPSHOT_TTL_NEVER
SNAPSHOT_TTL_MAX = 3600.0

# Entity services of the camera for automations (e.g. "doorbell rang").
SERVICE_START_LIVE_VIEW = "start_live_view"
SERVICE_STOP_LIVE_VIEW = "stop_live_view"
SERVICE_REFRESH_SNAPSHOT = "refresh_snapshot"
ATTR_DURATION = "duration"
ATTR_END_WHEN_UNWATCHED = "end_when_unwatched"
STREAM_DURATION_MIN = 10.0
STREAM_DURATION_MAX = 300.0

# --- Call screen (Lovelace card + websocket API) -------------------------------

# A call is the live view the call card holds while it is on screen. It exists
# only while the card sends a heartbeat: none for this long ends it, which is
# what releases the station when the phone app goes to the background (its open
# MJPEG connection is no sign that anybody watches).
CALL_HEARTBEAT_TIMEOUT = 3.0
# Longest call; the card may extend it this many times by the same length.
CALL_MAX_DURATION = 180.0
CALL_MAX_EXTENSIONS = 2
# The live view of a call ends this long after the last call left, whoever
# started it (an automation's view that somebody answered included); the second
# lets "Call again" or a second card take it over without a new station session.
# Hard cap: a call that joins a view late gets only what is left of it (the
# countdown on the card says so).
CALL_RELEASE_GRACE = 1.0
# Hard cap of one live view: the longest call (with its extensions) plus the
# time to connect. The view's own length or the call's limit end it earlier.
LIVE_VIEW_HARD_CAP = max(
    STREAM_DURATION_MAX, CALL_MAX_DURATION * (1 + CALL_MAX_EXTENSIONS) + 30.0
)

# The call card: served from the integration and loaded on every frontend page.
CARD_URL = f"/{DOMAIN}/balter-evo2-call-card.js"
CARD_FILE = "frontend/balter-evo2-call-card.js"

# --- Session slot management ----------------------------------------------------

# The station serves only ONE app session at a time. Snapshot, live stream and
# door opening therefore share one slot. After a session closes the station needs
# a moment before it serves video again: a reconnect within ~0.5 s is accepted
# but gets a session WITHOUT video, from 1 s on it works (measured live on a
# Balter EVO 2). Applies only after a session that actually reached the station.
SESSION_MIN_GAP = 2.0

# How long to wait for the first video packet after the login. It normally
# arrives within half a second; none at all means the station opened the session
# without video (reconnected too soon, or somebody else is watching).
MEDIA_START_TIMEOUT = 3.0

# How long a session is kept open after a command, so that a following command
# skips the handshake. Off by default: while a session stands, the station turns
# every other client away -- the phone app included -- so the integration lets go
# of it the moment a command is done. Configurable in the options.
DEFAULT_WARM_IDLE = 0.0
WARM_IDLE_MAX = 60.0

# --- Cloud credentials cache ------------------------------------------------------

# The per-device secrets (dynamic password, data-encode key) rotate weekly; polling
# more often only loads the cloud without benefit.
CREDENTIAL_MAX_AGE = 900.0

# Age up to which a cached pair is used without asking the cloud. On the way to
# opening the door a slow or disturbed cloud connection must not hold up the
# command: the secrets rotate weekly, a pair from this morning is practically
# always still valid. It is refreshed in the background.
CREDENTIAL_STALE_AGE = 12 * 3600.0

# How long an unlock waits at most for fresh secrets before proceeding with the
# cached pair. The cloud normally answers in ~300 ms.
CREDENTIAL_REFRESH_WAIT = 1.5

# Coordinator poll interval for the cloud device list (seconds).
UPDATE_INTERVAL = 15 * 60

# How long the cloud may refuse the stored login before Home Assistant asks for the
# password (seconds). One refusal does not prove the password wrong: the cloud has
# been seen to refuse a valid login once and take it again hours later. Until then
# the station keeps working with the cached secrets (they rotate weekly).
LOGIN_REJECTION_GRACE = 3600.0

# After a refused login the client does not try again before this many seconds,
# however often the camera or a lock asks for fresh secrets: a login is attempted
# at most once per poll. Slightly shorter than the poll interval so every poll
# still tries.
LOGIN_RETRY_AFTER = UPDATE_INTERVAL - 60.0

# Once the password has been asked for, the stored one is tried only hourly, so a
# changed password does not hammer the account with logins until it is entered.
REAUTH_POLL_INTERVAL = 3600
REAUTH_LOGIN_RETRY_AFTER = REAUTH_POLL_INTERVAL - 60.0

# --- Cloud client identity ----------------------------------------------------------

# Fixed client identity constants captured from the real app's login request. They
# identify the app/OEM to the backend, not the individual user.
APP_ID = "4028"
OEM_ID = "G0028,G0126"
# The station LOGIN carries the same OEM id without the comma (byte-exact against
# captures) -- derive it in exactly one place.
OEM_ID_COMPACT = OEM_ID.replace(",", "")
CLIENT_TYPE = "3"
CLIENT_VERSION = "v1.13"
IP_REGION_ID = "1"

# The userapp REST host is not fixed: it is announced per account by the discovery
# service (mst/query -> server-type "userapp") and resolved at login time by the
# cloud client. HOST / BASE_PATH are only a fallback if discovery fails.
DISCOVERY_HOST = "global.qvcloud.net"
DISCOVERY_PATH = "/mst/query"
HOST = "r1-2.qvcloud.net"
BASE_PATH = "/auth/user"

# The real app presents an OkHttp User-Agent; sent for parity.
USER_AGENT = "okhttp/4.9.0"

# SHA-256 of the DER leaf certificate every vendor cloud host serves (global, r1-1,
# r1-2). It comes from a private CA (O=QUALVISION) and has no common name or
# subjectAltName, so CA and hostname verification cannot succeed. Pinning the exact
# leaf is stricter than CA verification: only this one certificate is accepted.
# The certificate is valid from 2017-12-11 to 2037-12-06; the CA certificate is not
# served, so there is nothing else to pin.
CLOUD_CERT_FINGERPRINT = bytes.fromhex(
    "E7167BE07FC554614CE611B1BE054C29CFC39926695D6A6717C9E631DC83276A"
)

# Entry title when the station has no name of its own.
DEFAULT_TITLE = "Balter EVO 2"

# Manufacturer string shown in the device registry.
MANUFACTURER = "Qualvision (Balter/Quvii/Homaxi)"
