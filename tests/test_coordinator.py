"""Tests of the cloud coordinator: a refused login must not take the station down.

The cloud can refuse a valid stored login once and take it again later. Raising
``ConfigEntryAuthFailed`` from a poll makes Home Assistant schedule no further
poll, so the camera and the locks would stay unavailable until the entry is
reloaded by hand.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from conftest import bypass_frontend
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import STORAGE_DIR
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.balter_evo2 import coordinator as coordinator_mod
from custom_components.balter_evo2.api import BalterEvo2ApiError, BalterEvo2AuthError
from custom_components.balter_evo2.const import (
    CONF_CLIENT_ID,
    DOMAIN,
    LOGIN_REJECTION_GRACE,
    LOGIN_RETRY_AFTER,
    REAUTH_LOGIN_RETRY_AFTER,
    REAUTH_POLL_INTERVAL,
    UPDATE_INTERVAL,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("enable_custom_integrations"),
]

DEVICE = {
    "duid": "duid-one",
    "name": "Front door",
    "model": "IDS94A6FW",
    "dynamic_password": "p" * 96,
    "data_encode_key": "k" * 32,
}
REFUSED = BalterEvo2AuthError("Login rejected by server (result=7)")


class Clock:
    """A settable ``dt_util`` stand-in for the coordinator module only."""

    def __init__(self) -> None:
        self.now: datetime = dt_util.utcnow()

    def utcnow(self) -> datetime:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(
        coordinator_mod, "dt_util", SimpleNamespace(utcnow=clock.utcnow)
    )
    return clock


@pytest.fixture
def client() -> MagicMock:
    client = MagicMock()
    client.get_device_list = AsyncMock(return_value=[dict(DEVICE)])
    client.get_subdev_list = AsyncMock(return_value=[])
    client.get_device_credentials = AsyncMock(
        return_value={"dynamic_password": "p" * 96, "data_encode_key": "k" * 32}
    )
    client.async_close = AsyncMock(return_value=None)
    client.login_retry_after = LOGIN_RETRY_AFTER
    return client


def client_factory(client: MagicMock) -> Any:
    """Stand in for the client class; remembers the HTTP session it was given."""

    def create(session: Any, *args: Any, **kwargs: Any) -> MagicMock:
        client.session = session
        return client

    return create


@pytest.fixture
async def entry(
    hass: HomeAssistant, tmp_path: Any, client: MagicMock, clock: Clock
) -> MockConfigEntry:
    """Set the integration up against the mocked cloud; the station is never used."""
    hass.config.config_dir = str(tmp_path)
    (tmp_path / STORAGE_DIR).mkdir()
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="entry1",
        minor_version=2,
        unique_id="user@example.com",
        title="user@example.com",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "not-a-real-password",
            CONF_CLIENT_ID: "0123456789abcdef",
        },
        options={"host": "192.0.2.72"},
    )
    entry.add_to_hass(hass)
    hass.config.components.add("ffmpeg")
    bypass_frontend(hass)
    manager = MagicMock()
    manager.async_release_all = AsyncMock(return_value=None)
    with (
        patch(
            "custom_components.balter_evo2.BalterEvo2CloudClient",
            side_effect=client_factory(client),
        ),
        patch("custom_components.balter_evo2.StationManager", return_value=manager),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


def our_states(hass: HomeAssistant) -> dict[str, str]:
    """Return the state of every camera and lock entity of the integration."""
    return {
        state.entity_id: state.state
        for state in hass.states.async_all(("camera", "lock"))
    }


def reauth_flows(hass: HomeAssistant, entry: MockConfigEntry) -> list[Any]:
    return list(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))


async def poll(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()


async def test_a_refused_login_keeps_the_station_available(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    client: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    states = our_states(hass)
    assert states and STATE_UNAVAILABLE not in states.values()

    client.get_device_list.side_effect = REFUSED
    await poll(hass, entry)

    coordinator = entry.runtime_data.coordinator
    assert coordinator.last_update_success
    assert STATE_UNAVAILABLE not in our_states(hass).values()
    assert entry.state is ConfigEntryState.LOADED
    assert reauth_flows(hass, entry) == []
    # The secrets the station needs are still served from the last good poll.
    creds = await coordinator.async_credentials("duid-one")
    assert creds.dynamic_password == "p" * 96
    # The cloud's answer is in the log, so the next refusal can be understood.
    assert "result=7" in caplog.text
    # Polling goes on: the next poll is scheduled (an auth failure schedules none).
    assert coordinator._unsub_refresh is not None


async def test_a_refusal_that_lasts_asks_for_the_password_and_withdraws_it(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    client: MagicMock,
    clock: Clock,
) -> None:
    client.get_device_list.side_effect = REFUSED
    await poll(hass, entry)
    clock.now += timedelta(seconds=LOGIN_REJECTION_GRACE - 61)
    await poll(hass, entry)
    assert reauth_flows(hass, entry) == []

    coordinator = entry.runtime_data.coordinator
    assert coordinator.update_interval == timedelta(seconds=UPDATE_INTERVAL)
    clock.now += timedelta(seconds=1)
    await poll(hass, entry)
    assert len(reauth_flows(hass, entry)) == 1
    assert STATE_UNAVAILABLE not in our_states(hass).values()
    # Until the password is entered, the stored one is tried only hourly.
    assert coordinator.update_interval == timedelta(seconds=REAUTH_POLL_INTERVAL)
    assert client.login_retry_after == REAUTH_LOGIN_RETRY_AFTER

    # Asked once, not on every poll.
    clock.now += timedelta(minutes=15)
    await poll(hass, entry)
    assert len(reauth_flows(hass, entry)) == 1

    client.get_device_list.side_effect = None
    await poll(hass, entry)
    assert reauth_flows(hass, entry) == []
    assert STATE_UNAVAILABLE not in our_states(hass).values()
    assert coordinator.update_interval == timedelta(seconds=UPDATE_INTERVAL)
    assert client.login_retry_after == LOGIN_RETRY_AFTER


async def test_unload_leaves_the_session_to_home_assistant(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    client: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = client.session
    assert not session.closed
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert session.closed
    assert "closes the Home Assistant aiohttp session" not in caplog.text


async def test_the_grace_starts_again_after_the_cloud_took_the_login(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    client: MagicMock,
    clock: Clock,
) -> None:
    client.get_device_list.side_effect = REFUSED
    await poll(hass, entry)
    client.get_device_list.side_effect = None
    clock.now += timedelta(seconds=LOGIN_REJECTION_GRACE / 2)
    await poll(hass, entry)

    client.get_device_list.side_effect = REFUSED
    clock.now += timedelta(seconds=LOGIN_REJECTION_GRACE / 2 + 60)
    await poll(hass, entry)
    assert reauth_flows(hass, entry) == []


async def test_a_refused_login_at_setup_still_asks_for_the_password(
    hass: HomeAssistant, tmp_path: Any, client: MagicMock, clock: Clock
) -> None:
    client.get_device_list.side_effect = REFUSED
    hass.config.config_dir = str(tmp_path)
    (tmp_path / STORAGE_DIR).mkdir()
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="entry1",
        minor_version=2,
        unique_id="user@example.com",
        title="user@example.com",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "not-a-real-password",
            CONF_CLIENT_ID: "0123456789abcdef",
        },
    )
    entry.add_to_hass(hass)
    hass.config.components.add("ffmpeg")
    bypass_frontend(hass)
    with patch(
        "custom_components.balter_evo2.BalterEvo2CloudClient",
        side_effect=client_factory(client),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(reauth_flows(hass, entry)) == 1
    # The entry's own HTTP session does not outlive the failed setup.
    assert client.session.closed


async def test_an_outage_during_a_refusal_keeps_the_cached_secrets(
    hass: HomeAssistant, entry: MockConfigEntry, client: MagicMock
) -> None:
    client.get_device_list.side_effect = REFUSED
    await poll(hass, entry)
    client.get_device_list.side_effect = BalterEvo2ApiError("cloud down")
    await poll(hass, entry)
    assert entry.runtime_data.coordinator.last_update_success
    assert STATE_UNAVAILABLE not in our_states(hass).values()


async def test_a_refused_lock_list_falls_back_to_the_default_opener(
    hass: HomeAssistant, tmp_path: Any, client: MagicMock, clock: Clock
) -> None:
    client.get_subdev_list.side_effect = REFUSED
    hass.config.config_dir = str(tmp_path)
    (tmp_path / STORAGE_DIR).mkdir()
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="entry1",
        minor_version=2,
        unique_id="user@example.com",
        title="user@example.com",
        data={
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "not-a-real-password",
            CONF_CLIENT_ID: "0123456789abcdef",
        },
    )
    entry.add_to_hass(hass)
    hass.config.components.add("ffmpeg")
    bypass_frontend(hass)
    manager = MagicMock()
    manager.async_release_all = AsyncMock(return_value=None)
    with (
        patch(
            "custom_components.balter_evo2.BalterEvo2CloudClient",
            side_effect=client_factory(client),
        ),
        patch("custom_components.balter_evo2.StationManager", return_value=manager),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert reauth_flows(hass, entry) == []
    assert len(entry.runtime_data.coordinator.locks) == 1
