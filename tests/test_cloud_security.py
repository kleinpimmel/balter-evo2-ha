"""Cloud TLS pinning, the entry's own HTTP session and the config-flow hardening."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant import config_entries
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import selector
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.balter_evo2 import config_flow as cf
from custom_components.balter_evo2.api import (
    BalterEvo2ApiError,
    BalterEvo2AuthError,
    BalterEvo2CertificateError,
    BalterEvo2CloudClient,
)
from custom_components.balter_evo2.const import (
    CLOUD_CERT_FINGERPRINT,
    CONF_CLIENT_ID,
    CONF_DOOR_PIN,
    DEFAULT_TITLE,
    DOMAIN,
)
from custom_components.balter_evo2.diagnostics import (
    async_get_config_entry_diagnostics,
)

EMAIL = "someone@example.com"

LOGIN_OK = (
    "<envelope><header><result>0</result><session><id>sid</id></session>"
    "</header></envelope>"
)
DISCOVERY = (
    "<envelope><content><server><server-type>userapp</server-type>"
    "<url>https://userapp.example.invalid</url><uri>/auth/user</uri></server>"
    "</content></envelope>"
)


class _Resp:
    def __init__(self, text: str, status: int = 200) -> None:
        self._text = text
        self.status = status
        self.headers: dict[str, str] = {}
        self.cookies: dict[str, Any] = {}

    async def __aenter__(self) -> _Resp:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def text(self) -> str:
        return self._text

    async def read(self) -> bytes:
        return self._text.encode()


def _mismatch() -> aiohttp.ServerFingerprintMismatch:
    return aiohttp.ServerFingerprintMismatch(b"a" * 32, b"b" * 32, "host.test", 443)


def _client(session: MagicMock) -> BalterEvo2CloudClient:
    client = BalterEvo2CloudClient(session, EMAIL, "secret", client_id="0" * 16)

    def remember(resp: Any) -> None:
        client._jsessionid = "cookie"

    client._remember_cookie = remember  # type: ignore[method-assign]
    return client


def test_fingerprint_constant_is_a_sha256() -> None:
    assert len(CLOUD_CERT_FINGERPRINT) == 32


def test_verification_cannot_be_turned_off() -> None:
    with pytest.raises(TypeError):
        BalterEvo2CloudClient(MagicMock(), EMAIL, "x", ssl=False)  # type: ignore[call-arg]


async def test_every_cloud_request_carries_the_pin() -> None:
    session = MagicMock()
    seen: list[Any] = []

    def get(url: Any, **kw: Any) -> _Resp:
        seen.append(kw["ssl"])
        return _Resp(DISCOVERY if "mst/query" in str(url) else "")

    def post(url: Any, **kw: Any) -> _Resp:
        seen.append(kw["ssl"])
        return _Resp(LOGIN_OK)

    session.get, session.post = get, post
    client = _client(session)
    await client.login()  # discovery GET, bootstrap GET, login POST
    await client._post(lambda: b"x", "application/xml", "test")  # authenticated POST
    assert len(seen) == 4
    for ssl in seen:
        assert isinstance(ssl, aiohttp.Fingerprint)
        assert ssl.fingerprint == CLOUD_CERT_FINGERPRINT


@pytest.mark.parametrize("stage", ["discovery", "bootstrap", "login", "post"])
async def test_mismatch_is_a_connection_error_logged_once(
    stage: str, caplog: pytest.LogCaptureFixture
) -> None:
    session = MagicMock()

    def get(url: Any, **kw: Any) -> _Resp:
        if stage == "discovery" and "mst/query" in str(url):
            raise _mismatch()
        if stage == "bootstrap" and "mst/query" not in str(url):
            raise _mismatch()
        return _Resp(DISCOVERY if "mst/query" in str(url) else "")

    calls = {"n": 0}

    def post(url: Any, **kw: Any) -> _Resp:
        calls["n"] += 1
        if stage == "login" or (stage == "post" and calls["n"] > 1):
            raise _mismatch()
        return _Resp(LOGIN_OK)

    session.get, session.post = get, post
    client = _client(session)
    caplog.set_level(logging.ERROR)
    with pytest.raises(BalterEvo2CertificateError) as err:
        await client.login()
        await client._post(lambda: b"x", "application/xml", "test")
    assert isinstance(err.value, BalterEvo2ApiError)
    assert not isinstance(err.value, BalterEvo2AuthError)
    # A second failure does not repeat the log line.
    with pytest.raises(BalterEvo2CertificateError):
        client._certificate_changed(_mismatch())
    assert sum("certificate changed" in r.getMessage() for r in caplog.records) == 1


LOGIN_REFUSED = "<envelope><header><result>7</result></header></envelope>"


async def test_a_refused_login_is_not_repeated_before_the_retry_time() -> None:
    session = MagicMock()
    calls = {"get": 0, "post": 0}
    answer = {"login": LOGIN_REFUSED}

    def get(url: Any, **kw: Any) -> _Resp:
        calls["get"] += 1
        return _Resp(DISCOVERY if "mst/query" in str(url) else "")

    def post(url: Any, **kw: Any) -> _Resp:
        calls["post"] += 1
        return _Resp(answer["login"])

    session.get, session.post = get, post
    client = _client(session)
    with pytest.raises(BalterEvo2AuthError, match="result=7"):
        await client.login()
    assert calls["post"] == 1

    # Within the retry time the cloud is not asked again, whoever asks.
    before = dict(calls)
    with pytest.raises(BalterEvo2AuthError, match="not retried yet"):
        await client.login()
    with pytest.raises(BalterEvo2AuthError, match="not retried yet"):
        await client._post(lambda: b"x", "application/xml", "test")
    assert calls == before

    # Once it has passed, the next login goes out, and a success clears the block.
    refused_at, reason = client._login_refused
    client._login_refused = (refused_at - client.login_retry_after, reason)
    answer["login"] = LOGIN_OK
    await client.login()
    assert calls["post"] == before["post"] + 1
    assert client._login_refused is None


async def test_forget_cookie_only_touches_own_jar() -> None:
    session = MagicMock()
    client = BalterEvo2CloudClient(session, EMAIL, "x")
    client._forget_session_cookie()
    session.cookie_jar.clear_domain.assert_called_once()


# --- config flow ---------------------------------------------------------------------


@pytest.fixture
def session_factory() -> Any:
    sessions: list[MagicMock] = []

    def create(hass: HomeAssistant, **kwargs: Any) -> MagicMock:
        s = MagicMock()
        s.close = AsyncMock()
        s.created_with = kwargs
        sessions.append(s)
        return s

    with patch.object(cf.aiohttp_client, "async_create_clientsession", create):
        yield sessions


@pytest.mark.parametrize(
    "error", [BalterEvo2CertificateError("pin"), BalterEvo2AuthError("no"), None]
)
async def test_flow_login_uses_own_session_and_detaches_it(
    hass: HomeAssistant, session_factory: list[MagicMock], error: Exception | None
) -> None:
    flow = cf.BalterEvo2ConfigFlow()
    flow.hass = hass
    with patch.object(cf, "BalterEvo2CloudClient") as cls:
        client = cls.return_value
        client.login = AsyncMock(side_effect=error)
        client.get_device_list = AsyncMock(return_value=[])
        client.async_close = AsyncMock()
        result, _ = await flow._async_try_login(EMAIL, "pw", "0" * 16)
    expected = {
        BalterEvo2CertificateError: "cannot_connect",
        BalterEvo2AuthError: "invalid_auth",
        type(None): None,
    }[type(error)]
    assert result == expected
    assert len(session_factory) == 1
    assert cls.call_args.args[0] is session_factory[0]
    # No entry to clean it up: the flow detaches it itself. close() on a session
    # from Home Assistant's helper only logs a warning.
    assert session_factory[0].created_with == {"auto_cleanup": False}
    session_factory[0].detach.assert_called_once_with()
    session_factory[0].close.assert_not_awaited()


async def test_flow_login_leaves_no_session_behind(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """With Home Assistant's real helper: the session is gone, nothing warns."""
    flow = cf.BalterEvo2ConfigFlow()
    flow.hass = hass
    with patch.object(cf, "BalterEvo2CloudClient") as cls:
        client = cls.return_value
        client.login = AsyncMock(side_effect=BalterEvo2AuthError("no"))
        client.async_close = AsyncMock()
        result, _ = await flow._async_try_login(EMAIL, "pw", "0" * 16)
    assert result == "invalid_auth"
    session = cls.call_args.args[0]
    assert isinstance(session, aiohttp.ClientSession)
    assert session.closed
    assert "closes the Home Assistant aiohttp session" not in caplog.text


def test_password_fields_are_masked() -> None:
    for schema, key in ((cf.STEP_USER_SCHEMA, CONF_PASSWORD),):
        sel = next(v for k, v in schema.schema.items() if k == key)
        assert isinstance(sel, selector.TextSelector)
        assert sel.config["type"] == selector.TextSelectorType.PASSWORD
    sel = cf.STEP_REAUTH_SCHEMA.schema[next(iter(cf.STEP_REAUTH_SCHEMA.schema))]
    assert sel.config["type"] == selector.TextSelectorType.PASSWORD


async def test_options_pin_is_masked_prefilled_and_can_be_cleared(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={CONF_DOOR_PIN: "1234"}, version=1
    )
    entry.add_to_hass(hass)
    flow = cf.BalterEvo2OptionsFlow()
    flow.hass = hass
    with patch.object(cf.BalterEvo2OptionsFlow, "config_entry", entry, create=True):
        result = await flow.async_step_init()
    schema = result["data_schema"]
    marker = next(k for k in schema.schema if k == CONF_DOOR_PIN)
    assert marker.description == {"suggested_value": "1234"}
    assert schema.schema[marker].config["type"] == selector.TextSelectorType.PASSWORD
    # An emptied field is left out of the submission: it must not bring the
    # stored PIN back.
    assert CONF_DOOR_PIN not in schema({})
    with patch.object(cf.BalterEvo2OptionsFlow, "config_entry", entry, create=True):
        result = await flow.async_step_init(schema({}))
    assert result["data"][CONF_DOOR_PIN] == ""


async def test_nameless_station_does_not_use_the_email_as_title(
    hass: HomeAssistant,
) -> None:
    flow = cf.BalterEvo2ConfigFlow()
    flow.hass = hass
    flow.context = {"source": config_entries.SOURCE_USER}
    flow._login = {CONF_EMAIL: EMAIL, CONF_PASSWORD: "pw", CONF_CLIENT_ID: "0" * 16}
    flow._devices = [{"duid": "d1", "name": "", "model": "M"}]
    with patch.object(cf, "_check_lan_reachable", return_value=True):
        result = await flow.async_step_device({"device": "d1", "host": "192.0.2.1"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == DEFAULT_TITLE
    assert EMAIL not in result["title"]


async def test_diagnostics_redact_the_title() -> None:
    entry = MagicMock()
    entry.title = EMAIL
    entry.version = 1
    entry.data = {CONF_EMAIL: EMAIL}
    entry.options = {}
    entry.runtime_data = MagicMock(devices={}, locks=[])
    entry.runtime_data.manager = MagicMock(spec=[])
    with (
        patch(
            "custom_components.balter_evo2.diagnostics._device_rows", return_value=[]
        ),
        patch(
            "custom_components.balter_evo2.diagnostics._lock_exposed_to_assist",
            return_value=None,
        ),
    ):
        out = await async_get_config_entry_diagnostics(MagicMock(), entry)
    assert out["entry"]["title"] == "**REDACTED**"
    assert EMAIL not in str(out)
