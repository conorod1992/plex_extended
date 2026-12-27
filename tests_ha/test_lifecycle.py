"""Home Assistant config-entry lifecycle tests for Plex Extended."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from custom_components.plex_extended.client import PlexExtendedClient
from custom_components.plex_extended.const import (
    DOMAIN,
    SERVICE_RELATED_MEDIA,
    SERVICE_SEARCH,
)


async def test_setup_and_unload_release_runtime_state(
    hass: HomeAssistant,
    entry_factory,
    mock_connect,
) -> None:
    """A real HA config entry should load, expose actions, and cleanly unload."""
    entry = entry_factory()

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert isinstance(entry.runtime_data, PlexExtendedClient)
    assert hass.services.has_service(DOMAIN, SERVICE_SEARCH)
    assert hass.services.has_service(DOMAIN, SERVICE_RELATED_MEDIA)

    client = entry.runtime_data
    client._server = object()
    client._plex_extended_user_servers = {7: object(), 8: object()}

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    assert client._server is None
    assert client._plex_extended_user_servers == {}


async def test_unavailable_runtime_options_and_diagnostics(hass, entry_factory, mock_connect):
    from homeassistant.data_entry_flow import FlowResultType
    from custom_components.plex_extended.client import PlexExtendedConnectionError
    from custom_components.plex_extended.diagnostics import async_get_config_entry_diagnostics

    entry = entry_factory()
    mock_connect.side_effect = PlexExtendedConnectionError("offline")
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["runtime"] == {"loaded": False}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_cached_user_expiry_isolated_without_replaying_write(hass):
    from types import SimpleNamespace
    from unittest.mock import Mock

    import pytest
    from plexapi.exceptions import Unauthorized
    from custom_components.plex_extended.client import (
        PlexExtendedAuthenticationError, PlexExtendedError,
    )
    from custom_components.plex_extended.watch_state import async_mark_watched

    entry = SimpleNamespace(options={}, async_start_reauth=Mock())
    client = PlexExtendedClient(hass, entry)
    owner = client._server = Mock()
    owner.systemAccounts.return_value = [SimpleNamespace(id=7, name="User")]
    expired, other = Mock(), Mock()
    client._plex_extended_user_servers = {7: expired, 8: other}
    item = expired.fetchItem.return_value
    item.isWatched = False
    item.markWatched.side_effect = Unauthorized("expired")
    criteria = {"rating_key": "101", "user_id": 7}
    with pytest.raises(PlexExtendedError, match="session for user 7"):
        await async_mark_watched(client, criteria)
    item.markWatched.assert_called_once_with()
    owner.query.assert_called_once_with("/accounts")
    owner.switchUser.assert_not_called()
    entry.async_start_reauth.assert_not_called()
    assert client._plex_extended_user_servers == {8: other}

    fresh = owner.switchUser.return_value
    fresh.fetchItem.return_value = SimpleNamespace(type="movie", isWatched=True, markWatched=Mock())
    assert not (await async_mark_watched(client, criteria))["changed"]
    owner.switchUser.assert_called_once_with("User")
    assert client._plex_extended_user_servers[7] is fresh

    fresh.fetchItem.side_effect = Unauthorized("expired")
    owner.query.side_effect = Unauthorized("owner expired")
    with pytest.raises(PlexExtendedAuthenticationError):
        await async_mark_watched(client, criteria)
    entry.async_start_reauth.assert_called_once_with(hass)
