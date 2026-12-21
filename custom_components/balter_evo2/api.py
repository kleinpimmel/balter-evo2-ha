"""Async Quvii / Qualvision cloud REST client.

The cloud holds the per-device secrets (``dynamic_password`` and
``data_encode_key``) that rotate roughly weekly and are required to log in to
the station and decode its stream. This module is adapted from ``api.py`` of
the community integration balter-evo-ha
(https://github.com/LucaHerrero/balter-evo-ha, MIT License). The cloud protocol
is unchanged and proven live; only the class/exception names and the comments
were adapted.

This integration is unofficial and not affiliated with Qualvision, Quvii,
Balter or Homaxi.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import secrets
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import NoReturn
from xml.sax.saxutils import escape as _xml_escape

import aiohttp
from yarl import URL

from .const import (
    APP_ID,
    BASE_PATH,
    CLIENT_TYPE,
    CLIENT_VERSION,
    CLOUD_CERT_FINGERPRINT,
    CREDENTIAL_MAX_AGE,
    CREDENTIAL_REFRESH_WAIT,
    CREDENTIAL_STALE_AGE,
    DISCOVERY_HOST,
    DISCOVERY_PATH,
    HOST,
    IP_REGION_ID,
    ISSUE_URL,
    LOGIN_RETRY_AFTER,
    OEM_ID,
    REQUEST_TIMEOUT,
    USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)


def _sha256(val: str) -> str:
    """Compute the hexadecimal SHA-256 hash of a string."""
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


# The device-list body carries the rotating per-device secrets. When a truncated
# or malformed response is echoed into an exception (which a coordinator then
# logs), scrub those secrets first so they never reach the log.
_SECRET_TAG_RE = re.compile(
    r"(<(dynamic-password|data-encode-key|out-auth-code)>)(.*?)(</\2>)",
    re.IGNORECASE | re.DOTALL,
)


def _scrub(text: str, limit: int) -> str:
    """Redact known secret elements, then truncate for inclusion in an error."""
    return _SECRET_TAG_RE.sub(r"\1***\4", text)[:limit]


def _empty_credentials() -> dict[str, str]:
    """Return the "nothing known" credential dict."""
    return {"dynamic_password": "", "data_encode_key": "", "out_auth_code": ""}


# The cloud writes lock codes as "Channel_1 lock2" (EVO 2 IDS94A6FW, observed
# live), "lock_chn1 1" or "door1-lock1", depending on the firmware. All of them
# mean channel (= door station) and lock number, both 1-based -- the two
# indices the OPENDOOR frame carries (lock number first, see protocol.py).
_LOCK_CODE_RES = (
    re.compile(
        r"^channel[ _-]*(?P<door>\d+)[ _-]+lock[ _-]*(?P<lock>\d+)$", re.IGNORECASE
    ),
    re.compile(r"^lock_chn(?P<door>\d+)[ _-]+(?P<lock>\d+)$", re.IGNORECASE),
    re.compile(r"^door(?P<door>\d+)-lock(?P<lock>\d+)$", re.IGNORECASE),
)

# A lock the owner never renamed is called "<door station> lock<n>" by the cloud.
_DEFAULT_LOCK_NAME_RE = re.compile(r"lock[ _-]*\d+$", re.IGNORECASE)


def _lock_name(name: str, door: int, locknumber: int, doors: int) -> str:
    """Return the entity name of one lock.

    A name the owner gave the lock in the phone app is kept. The factory names
    ("Türstation 1 lock2") are replaced by a plain one that says which opener of
    which door station it is.
    """
    name = (name or "").strip()
    if name and not _DEFAULT_LOCK_NAME_RE.search(name):
        return name
    number = "" if locknumber == 1 else f" {locknumber}"
    return f"Door opener{number}" if doors <= 1 else f"Door {door} opener{number}"


def _parse_lock_code(code: str) -> tuple[int, int] | None:
    """Return ``(door, locknumber)`` for a cloud lock code, or None if unknown."""
    code = (code or "").strip()
    for pattern in _LOCK_CODE_RES:
        match = pattern.match(code)
        if match:
            return int(match.group("door")), int(match.group("lock"))
    return None


class BalterEvo2ApiError(Exception):
    """Generic error raised when a Quvii cloud request fails."""


class BalterEvo2CertificateError(BalterEvo2ApiError):
    """Raised when the cloud presents a certificate other than the pinned one."""


class BalterEvo2AuthError(BalterEvo2ApiError):
    """Raised when the account credentials are rejected."""


class BalterEvo2CloudClient:
    """Async HTTP client for the Quvii cloud REST endpoints."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        email: str,
        password: str,
        client_id: str | None = None,
        base_url: str | None = None,
    ) -> None:
        """Initialise the cloud client for one account."""
        self._session = session
        self._email = email
        self._password = password
        # Without a supplied identity generate our own -- never use one fixed id
        # shared by all installations.
        self._client_id = client_id or secrets.token_hex(8)
        # Fallback base; the real userapp endpoint is resolved via discovery at
        # login time.
        self._base = URL(base_url or f"https://{HOST}{BASE_PATH}")
        self._base_pinned = base_url is not None
        self._discovered = False
        # The vendor cloud has a private-CA certificate without a hostname, so
        # every request pins that exact leaf (see CLOUD_CERT_FINGERPRINT).
        self._ssl = aiohttp.Fingerprint(CLOUD_CERT_FINGERPRINT)
        self._cert_error_logged = False
        # A refused login is not repeated before ``login_retry_after`` seconds:
        # (monotonic time of the refusal, its message).
        self.login_retry_after = LOGIN_RETRY_AFTER
        self._login_refused: tuple[float, str] | None = None
        self._jsessionid: str | None = None
        self._server_session: str | None = None
        # duid -> (fetched_at, {dynamic_password, data_encode_key, out_auth_code})
        self._cred_cache: dict[str, tuple[float, dict[str, str]]] = {}
        # While a background refresh runs, this reference keeps it alive --
        # asyncio may otherwise garbage-collect unreferenced tasks.
        self._refresh_task: asyncio.Task[None] | None = None

    @property
    def client_id(self) -> str:
        """Return the 16-hex identity this client authenticates with."""
        return self._client_id

    # ----------------------------------------------------------------- headers

    def _headers(self, content_type: str | None = None) -> dict[str, str]:
        hdr = {
            # The userapp host is resolved via discovery and is NOT fixed -- a
            # hardcoded Host header would go to the wrong virtual host after a
            # server change.
            "Host": self._base.host or HOST,
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Connection": "keep-alive",
        }
        if content_type:
            hdr["Content-Type"] = content_type
        if self._jsessionid:
            hdr["Cookie"] = f"jsessionid={self._jsessionid}"
        return hdr

    def _remember_cookie(self, resp: aiohttp.ClientResponse) -> None:
        for cookie_header in resp.headers.getall("Set-Cookie", []):
            for part in cookie_header.split(";"):
                part = part.strip()
                if part.lower().startswith("jsessionid="):
                    self._jsessionid = part.split("=", 1)[1]

    def _client_block(self) -> str:
        return (
            "<client>"
            f"<app>{APP_ID}</app>"
            f"<id>{self._client_id}</id>"
            f"<oem>{OEM_ID}</oem>"
            f"<type>{CLIENT_TYPE}</type>"
            "</client>"
        )

    @staticmethod
    def _xml_text(root: ET.Element, path: str, default: str = "") -> str:
        el = root.find(path)
        if el is None or el.text is None:
            return default
        return el.text

    def _safe_parse_xml(self, text: str, context: str) -> ET.Element:
        if not text or not text.strip().startswith("<"):
            raise BalterEvo2ApiError(
                f"{context}: Invalid non-XML response: {_scrub(text, 200)}"
            )
        try:
            return ET.fromstring(text)
        except ET.ParseError as err:
            raise BalterEvo2ApiError(
                f"{context}: XML parse error ({err}): {_scrub(text, 200)}"
            ) from err

    # ------------------------------------------------------- session handling

    # The cloud lets a jsessionid live only a few minutes and answers requests
    # with an expired session with HTTP 404 (not 401!). Without a fresh login
    # get_device_list() would return nothing from then on -- resulting in an empty
    # dynamic_password and a station LOGIN that the door station silently
    # rejects. So on these responses: log in again exactly once and repeat the
    # request.
    _SESSION_ERROR_STATUS = frozenset({401, 403, 404})

    async def _relogin(self, context: str, reason: str) -> None:
        """Discard the current session and authenticate again."""
        _LOGGER.debug(
            "%s: cloud session invalid (%s) -- logging in again", context, reason
        )
        self._server_session = None
        # The userapp endpoint moves per account/time; after losing a session
        # resolve it again instead of reusing a possibly stale host.
        self._discovered = False
        await self.login()

    def _certificate_changed(self, err: aiohttp.ServerFingerprintMismatch) -> NoReturn:
        """Log a certificate mismatch once per client, raise a connection error."""
        if not self._cert_error_logged:
            self._cert_error_logged = True
            _LOGGER.error(
                "The vendor cloud presented a different TLS certificate than the "
                "pinned one (host %s): the vendor certificate changed, so the "
                "integration refuses to talk to it. Please report this at %s",
                err.host,
                ISSUE_URL,
            )
        raise BalterEvo2CertificateError(
            f"Cloud certificate does not match the pinned one ({err.host})"
        ) from err

    def _forget_session_cookie(self) -> None:
        """Drop the session cookie -- ours AND the copy aiohttp keeps.

        The entry's own client session keeps a cookie jar and replays it on every
        request. Forgetting only our copy is not enough: the
        expired jsessionid would still be sent, the server would consider the
        session present and answer without a ``Set-Cookie`` -- the bootstrap then
        failed with "Could not obtain an anonymous session cookie" and the
        integration stayed logged out until Home Assistant restarted (observed
        live after ~30 minutes idle).
        """
        self._jsessionid = None
        host = self._base.host
        if host:
            with contextlib.suppress(AttributeError, TypeError):
                self._session.cookie_jar.clear_domain(host)

    def _cookie_from_jar(self) -> str | None:
        """Return the session cookie aiohttp stored for the current endpoint."""
        with contextlib.suppress(AttributeError, TypeError):
            for name, morsel in self._session.cookie_jar.filter_cookies(
                self._base
            ).items():
                if name.lower() == "jsessionid":
                    return morsel.value
        return None

    async def _post(
        self,
        build_body: Callable[[], bytes],
        content_type: str,
        context: str,
        body_rejected: Callable[[str], bool] | None = None,
    ) -> str:
        """POST an authenticated request, renewing the session once if it expired.

        ``build_body`` is a callable rather than a ready-made body because the
        request carries ``self._server_session``, which changes on re-login.
        ``body_rejected`` inspects a HTTP-200 response and reports whether the
        server refused it -- some session errors arrive that way, not as a status.
        """
        if not self._server_session:
            await self.login()

        for attempt in (1, 2):
            # Re-raise network errors as BalterEvo2ApiError: callers would
            # otherwise not handle an unreachable cloud (the device list would
            # not fall back to the cache, the background refresh would die with
            # a traceback).
            try:
                async with self._session.post(
                    self._base,
                    data=build_body(),
                    headers=self._headers(content_type),
                    ssl=self._ssl,
                    timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                ) as resp:
                    self._remember_cookie(resp)
                    text = await resp.text()
                    status = resp.status
            except aiohttp.ServerFingerprintMismatch as err:
                self._certificate_changed(err)
            except (aiohttp.ClientError, TimeoutError) as err:
                raise BalterEvo2ApiError(f"{context}: {err}") from err

            if status == 200:
                if attempt == 1 and body_rejected is not None and body_rejected(text):
                    await self._relogin(context, "request rejected")
                    continue
                return text
            if attempt == 1 and status in self._SESSION_ERROR_STATUS:
                await self._relogin(context, f"HTTP {status}")
                continue
            raise BalterEvo2ApiError(f"{context} HTTP {status}: {_scrub(text, 300)}")

        raise BalterEvo2ApiError(f"{context}: session could not be renewed")

    # -------------------------------------------------------------- discovery

    async def _discover_userapp(self) -> None:
        """Resolve the per-account userapp REST endpoint via the discovery service.

        The userapp host is announced by ``global.qvcloud.net/mst/query`` and is
        not stable across accounts/time, so we never hardcode it. Falls back
        silently to the configured ``self._base`` if discovery is unavailable.
        """
        if self._discovered or self._base_pinned:
            return
        body = (
            '<?xml version="1.0" encoding="UTF-8"?><envelope><header>'
            "<flag>tdkcloud</flag><command>query-hlrv2</command><seq>1</seq></header>"
            "<content><server-type>userapp</server-type>"
            f"<oem>{OEM_ID}</oem><devid></devid><public-ip></public-ip>"
            f"<client-id>{self._client_id}</client-id><regionid>0</regionid>"
            f"<version>{CLIENT_VERSION}</version></content></envelope>"
        )
        try:
            async with self._session.get(
                f"https://{DISCOVERY_HOST}{DISCOVERY_PATH}",
                data=body.encode("utf-8"),
                headers={
                    "Host": DISCOVERY_HOST,
                    "Content-Type": "application/xml;charset=utf-8",
                },
                ssl=self._ssl,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as resp:
                text = await resp.text()
            root = self._safe_parse_xml(text, "discovery")
            for srv in root.findall(".//server"):
                if (srv.findtext("server-type") or "") != "userapp":
                    continue
                url = (srv.findtext("url") or "").strip()
                uri = (srv.findtext("uri") or "").strip()
                if url:
                    base = URL(url)
                    self._base = base / uri.lstrip("/") if uri else base
                    self._discovered = True
                    _LOGGER.debug("Resolved userapp endpoint: %s", self._base)
                break
        except aiohttp.ServerFingerprintMismatch as err:
            self._certificate_changed(err)
        except (aiohttp.ClientError, BalterEvo2ApiError, TimeoutError) as err:
            _LOGGER.debug(
                "Userapp discovery failed, using fallback %s: %s", self._base, err
            )

    # --------------------------------------------------------------- bootstrap

    async def _bootstrap_session(self) -> None:
        """Obtain a fresh anonymous jsessionid for the resolved endpoint."""
        self._forget_session_cookie()
        try:
            async with self._session.get(
                self._base,
                headers=self._headers(),
                ssl=self._ssl,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as resp:
                self._remember_cookie(resp)
                await resp.read()
        except aiohttp.ServerFingerprintMismatch as err:
            self._certificate_changed(err)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise BalterEvo2ApiError(f"Could not reach {self._base}: {err}") from err
        # Some responses carry the cookie only in the jar (redirect chain); take
        # it from there before giving up.
        if not self._jsessionid:
            self._jsessionid = self._cookie_from_jar()
        if not self._jsessionid:
            raise BalterEvo2ApiError("Could not obtain an anonymous session cookie")

    # ------------------------------------------------------------------ login

    async def login(self) -> None:
        """Authenticate and establish a jsessionid session.

        After the cloud refused the login, the same password is not sent again
        before ``login_retry_after`` has passed: the refusal is raised again
        without contacting the cloud. Every caller that needs fresh secrets (the
        poll, a still, a live view, an unlock) would otherwise log in on its own,
        and repeated failures can get the account locked.
        """
        if self._login_refused is not None:
            refused_at, reason = self._login_refused
            if time.monotonic() - refused_at < self.login_retry_after:
                raise BalterEvo2AuthError(f"{reason} (not retried yet)")
        await self._discover_userapp()
        await self._bootstrap_session()
        body = (
            '<?xml version="1.0" encoding="UTF-8"?><envelope>'
            '<content class="com.quvii.qvweb.userauth.bean.request.LoginReqContent">'
            f"<account>{_xml_escape(self._email)}</account>"
            "<auth-code></auth-code>"
            f"<ip-region-id>{IP_REGION_ID}</ip-region-id>"
            f"<password>{_sha256(self._password)}</password>"
            "<auth-type>0</auth-type>"
            "</content>"
            "<header>"
            f"{self._client_block()}"
            "<command>login</command><flag>tdkcloud</flag><seq>1</seq>"
            "<user-data></user-data>"
            f"<version>{CLIENT_VERSION}</version>"
            "</header>"
            "</envelope>"
        )
        try:
            async with self._session.post(
                self._base,
                data=body.encode("utf-8"),
                headers=self._headers("application/xml"),
                ssl=self._ssl,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as resp:
                self._remember_cookie(resp)
                text = await resp.text()
                if resp.status != 200:
                    raise BalterEvo2ApiError(
                        f"Login HTTP {resp.status}: {_scrub(text, 300)}"
                    )
        except aiohttp.ServerFingerprintMismatch as err:
            self._certificate_changed(err)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise BalterEvo2ApiError(
                f"Login could not reach {self._base}: {err}"
            ) from err

        root = self._safe_parse_xml(text, "login")
        result = self._xml_text(root, "./header/result", "-1")
        if result != "0":
            reason = f"Login rejected by server (result={result})"
            self._login_refused = (time.monotonic(), reason)
            raise BalterEvo2AuthError(reason)
        self._login_refused = None
        self._server_session = self._xml_text(root, "./header/session/id", "")
        if not self._jsessionid:
            raise BalterEvo2ApiError(
                "Login succeeded but no session cookie was returned"
            )

    # ------------------------------------------------------------- device list

    def _device_list_body(self) -> bytes:
        return (
            '<?xml version="1.0" encoding="UTF-8"?><envelope>'
            '<content class="com.quvii.qvweb.userauth.bean.request.DevListReqContent">'
            "<count>128</count><filter></filter>"
            "<manual-accept-device-share>1</manual-accept-device-share>"
            "<order>0</order><owner></owner><page>0</page>"
            "</content>"
            "<header>"
            f"{self._client_block()}"
            "<command>get-device-list</command><flag>tdkcloud</flag><seq>4</seq>"
            f"<session>{_xml_escape(self._server_session or '')}</session>"
            "</header>"
            "</envelope>"
        ).encode()

    # Both endpoints report an expired session as HTTP 200 with an error
    # ``result`` in the body (JSON: 100100001) -- without this check the response
    # could not be told apart from an empty but valid result.
    @staticmethod
    def _xml_result_rejected(text: str) -> bool:
        """Report whether an XML envelope carries a non-zero ``header/result``."""
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            return False
        el = root.find("./header/result")
        return el is not None and (el.text or "0") != "0"

    @staticmethod
    def _json_result_rejected(text: str) -> bool:
        """Report whether a JSON envelope carries a non-zero ``header.result``."""
        try:
            data = json.loads(text)
        except ValueError:
            return False
        if not isinstance(data, dict):
            return False
        return (data.get("header") or {}).get("result", 0) not in (0, "0")

    async def get_device_list(self) -> list[dict]:
        """Return all devices bound to the account."""
        text = await self._post(
            self._device_list_body,
            "application/xml",
            "get-device-list",
            body_rejected=self._xml_result_rejected,
        )

        root = self._safe_parse_xml(text, "get-device-list")
        result = self._xml_text(root, "./header/result", "0")
        if result != "0":
            raise BalterEvo2ApiError(
                f"get-device-list rejected by server (result={result})"
            )

        devices = []
        for dev in root.findall("./content/device"):
            devices.append(
                {
                    "duid": self._xml_text(dev, "id"),
                    "name": self._xml_text(dev, "name"),
                    "model": self._xml_text(dev, "model"),
                    "dynamic_password": self._xml_text(dev, "dynamic-password"),
                    "out_auth_code": self._xml_text(dev, "out-auth-code"),
                    "data_encode_key": self._xml_text(dev, "data-encode-key"),
                }
            )

        # Every device list already carries the rotating secrets -- fill the
        # cache here so the setup call warms it and a later cloud outage falls
        # back to real (if older) values instead of empty strings.
        now = time.time()
        for device in devices:
            if not device["duid"]:
                continue
            self._cred_cache[device["duid"]] = (
                now,
                {
                    "dynamic_password": device.get("dynamic_password") or "",
                    "data_encode_key": device.get("data_encode_key") or "",
                    "out_auth_code": device.get("out_auth_code") or "",
                },
            )
        return devices

    # ------------------------------------------------------------ sub-devices

    async def get_subdev_list(self, duid: str) -> list[dict]:
        """Return the lock sub-devices for one device."""

        def build_body() -> bytes:
            return json.dumps(
                {
                    "content": {"duids": [duid]},
                    "header": {
                        "client": {
                            "app": APP_ID,
                            "id": self._client_id,
                            "oem": OEM_ID,
                            "type": int(CLIENT_TYPE),
                        },
                        "command": "get-subdev-list",
                        "flag": "tdkcloud",
                        "seq": 5,
                        "session": self._server_session,
                        "user-data": "",
                        "version": CLIENT_VERSION,
                    },
                }
            ).encode("utf-8")

        text = await self._post(
            build_body,
            "application/json;charset=utf-8",
            "get-subdev-list",
            body_rejected=self._json_result_rejected,
        )
        try:
            data = json.loads(text)
        except ValueError as err:
            raise BalterEvo2ApiError(
                f"get-subdev-list: invalid JSON response ({err}): {_scrub(text, 200)}"
            ) from err

        result = (data.get("header") or {}).get("result", 0)
        if result not in (0, "0"):
            raise BalterEvo2ApiError(
                f"get-subdev-list rejected by server (result={result})"
            )

        locks = []
        for entry in data.get("content", []):
            sub_devlist = entry.get("sub-devlist", [])
            enabled_doors = {
                sub.get("id")
                for sub in sub_devlist
                if sub.get("type") == "chn" and sub.get("enable")
            }
            doors = sum(1 for sub in sub_devlist if sub.get("type") == "chn")
            for sub in sub_devlist:
                if sub.get("type") != "lock":
                    continue
                if "enable" in sub and not sub.get("enable"):
                    continue
                code = sub.get("code", "")
                parsed = _parse_lock_code(code)
                if parsed is None:
                    # Never guess silently: a lock that is skipped here has no
                    # entity, and the default opener may be the wrong relay.
                    _LOGGER.warning(
                        "The lock code %r of %s is not understood; this lock gets "
                        "no entity. Please report it: %s",
                        code,
                        duid,
                        ISSUE_URL,
                    )
                    continue
                door, locknumber = parsed
                if enabled_doors and door not in enabled_doors:
                    continue
                locks.append(
                    {
                        # Canonical code: the entities' unique_id depends on it,
                        # so normalise independently of the device's spelling.
                        "code": f"door{door}-lock{locknumber}",
                        "name": _lock_name(
                            sub.get("name", ""), door, locknumber, doors
                        ),
                        "door": door,
                        "locknumber": locknumber,
                    }
                )
        locks.sort(key=lambda lock: (lock["door"], lock["locknumber"]))
        return locks

    # --------------------------------------------------------------- helpers

    async def get_device_credentials(
        self,
        duid: str,
        max_age: float = CREDENTIAL_MAX_AGE,
        *,
        allow_stale: bool = False,
    ) -> dict[str, str]:
        """Return the rotating per-device secrets, refreshed from the cloud.

        ``dynamic_password`` and ``data_encode_key`` both rotate roughly weekly;
        a stale pair makes the station login fail and the video stream
        undecodable. Reading them once at setup is therefore not enough. Results
        are cached for ``max_age`` seconds so a burst of snapshots does not
        hammer the API.

        ``allow_stale`` hands back a cached pair up to ``CREDENTIAL_STALE_AGE``
        old (after a short wait for a background refresh) instead of blocking on
        the cloud. Callers on a latency-critical path -- opening a door -- want
        that: the secrets rotate weekly, so a few hours are irrelevant, while a
        slow or unreachable cloud would otherwise delay the unlock for nothing.

        Returns ``{"dynamic_password", "data_encode_key", "out_auth_code"}``;
        values may be empty strings if the cloud is unreachable and nothing was
        cached earlier. Callers must treat an empty ``dynamic_password`` as a
        hard error -- the station rejects such a login without any reply.
        """
        cached = self._cred_cache.get(duid)
        if cached and (time.time() - cached[0]) < max_age:
            return cached[1]
        if allow_stale and cached and (time.time() - cached[0]) < CREDENTIAL_STALE_AGE:
            # Wait briefly for the refresh but do not depend on it. Without that,
            # in the week the secrets rotate an unlock would be sent with a dead
            # password -- the station acks such a LOGIN and then lets the session
            # lapse silently.
            await self._refresh_credentials_briefly()
            return self._cred_cache.get(duid, cached)[1]

        try:
            await self.get_device_list()  # fills _cred_cache for all devices
        except BalterEvo2ApiError as err:
            if cached:
                # Better old than nothing: the secrets rotate only weekly, a few
                # hours of cache are usually still valid.
                _LOGGER.warning(
                    "Could not refresh device credentials for %s (%s) -- using the "
                    "cached pair from %.0f min ago",
                    duid,
                    err,
                    (time.time() - cached[0]) / 60,
                )
                return cached[1]
            _LOGGER.warning(
                "Could not refresh device credentials for %s: %s", duid, err
            )
            return _empty_credentials()

        refreshed = self._cred_cache.get(duid)
        if refreshed is None:
            _LOGGER.warning("Device %s is no longer listed on the cloud account", duid)
            return _empty_credentials()
        return refreshed[1]

    def _refresh_credentials_soon(self) -> asyncio.Task[None] | None:
        """Refresh the cached device secrets in the background, one run at a time."""
        if self._refresh_task is not None and not self._refresh_task.done():
            return self._refresh_task
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        self._refresh_task = loop.create_task(self._refresh_credentials())
        return self._refresh_task

    async def _refresh_credentials_briefly(self) -> None:
        """Give a background refresh a short head start, then carry on regardless."""
        task = self._refresh_credentials_soon()
        if task is None:
            return
        # shield: if the task keeps running for another caller, our timeout must
        # not cancel it.
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), CREDENTIAL_REFRESH_WAIT)

    async def _refresh_credentials(self) -> None:
        """Pull a fresh device list; a temporarily unreachable cloud is not fatal."""
        try:
            await self.get_device_list()
        except (BalterEvo2ApiError, aiohttp.ClientError, TimeoutError) as err:
            # The caller already carries on with the cached pair -- nothing to
            # rescue and nothing to report. It must still be caught: an
            # unattended task would otherwise dump the error as a traceback.
            _LOGGER.debug("Background credential refresh failed: %s", err)
        except Exception:  # noqa: BLE001 -- detached task, see below
            # This task runs unattended AND is briefly awaited by the door
            # opener. An unexpected error must neither end up as a traceback in
            # the log nor make the unlock fail, which can proceed with the
            # cached values anyway.
            _LOGGER.exception("Unexpected error while refreshing device credentials")

    async def async_close(self) -> None:
        """Cancel a running background refresh (called when the entry unloads).

        The HTTP session is not ours to close: Home Assistant detaches the
        entry's session on unload, and the config flow detaches its own.
        """
        task = self._refresh_task
        self._refresh_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def get_dynamic_password(self, duid: str) -> str:
        """Return the current rotating device password, or "" if unavailable.

        There is deliberately no offline fallback: a made-up password is
        indistinguishable from a correct one at the transport layer -- the
        station acks the login and then silently drops the session, which looks
        like a busy door station instead of an auth failure.
        """
        creds = await self.get_device_credentials(duid)
        return creds.get("dynamic_password") or ""
