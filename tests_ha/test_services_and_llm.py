"""Real Home Assistant service and native-LLM contract tests."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.components.llm import async_get_tools
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.llm import LLM_API_ASSIST, LLMContext
from homeassistant.setup import async_setup_component

from custom_components.plex_extended.const import (
    CONF_CONFIG_ENTRY_ID,
    DOMAIN,
    SERVICE_MARK_WATCHED,
    SERVICE_SEARCH,
)


async def _setup_entry(hass: HomeAssistant, entry) -> None:
    if entry.state is ConfigEntryState.NOT_LOADED:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_services_require_server_selection_with_multiple_entries(
    hass: HomeAssistant,
    entry_factory,
    mock_connect,
) -> None:
    """HA service dispatch should be unambiguous and respect config_entry_id."""
    first = entry_factory(title="Plex A", machine_identifier="machine-a")
    second = entry_factory(title="Plex B", machine_identifier="machine-b")
    await _setup_entry(hass, first)
    await _setup_entry(hass, second)

    with patch(
        "custom_components.plex_extended.services.async_search_for_context",
        new=AsyncMock(
            side_effect=lambda client, criteria: {
                "success": True,
                "server": client.server_name,
                "query": criteria["query"],
            }
        ),
    ):
        with pytest.raises(HomeAssistantError, match="Multiple Plex Extended servers"):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SEARCH,
                {"query": "Alien"},
                blocking=True,
                return_response=True,
            )

        result = await hass.services.async_call(
            DOMAIN,
            SERVICE_SEARCH,
            {
                CONF_CONFIG_ENTRY_ID: second.entry_id,
                "query": "Alien",
            },
            blocking=True,
            return_response=True,
        )

    assert result["server"] == "Plex B"
    assert result["query"] == "Alien"


async def test_optional_mutation_response_contract(
    hass: HomeAssistant,
    entry_factory,
    mock_connect,
) -> None:
    """Mutation actions should work both fire-and-forget and with response data."""
    entry = entry_factory()
    await _setup_entry(hass, entry)

    backend = AsyncMock(
        return_value={
            "success": True,
            "rating_key": "10",
            "watched": True,
        }
    )
    with patch(
        "custom_components.plex_extended.services.async_mark_watched",
        new=backend,
    ):
        no_response = await hass.services.async_call(
            DOMAIN,
            SERVICE_MARK_WATCHED,
            {"rating_key": "10"},
            blocking=True,
        )
        response = await hass.services.async_call(
            DOMAIN,
            SERVICE_MARK_WATCHED,
            {"rating_key": "10"},
            blocking=True,
            return_response=True,
        )

    assert no_response is None
    assert response == {"success": True, "rating_key": "10", "watched": True}
    assert backend.await_count == 2


async def test_native_llm_platform_is_discovered_by_home_assistant(
    hass: HomeAssistant,
    entry_factory,
    mock_connect,
) -> None:
    """HA's real LazyIntegrationPlatforms path should discover Plex Extended tools."""
    assert await async_setup_component(hass, "llm", {})

    entry = entry_factory()
    await _setup_entry(hass, entry)

    result = await async_get_tools(
        hass,
        LLMContext(
            platform="test",
            context=None,
            language="en",
            assistant="conversation",
            device_id=None,
        ),
        LLM_API_ASSIST,
    )

    names = {tool.name for tool in result.tools}
    assert "plex_extended__search" in names
    assert "plex_extended__library_summary" in names
    assert "plex_extended__related_media" in names
    assert "plex_extended__mark_watched" not in names

    tools = {tool.name: tool for tool in result.tools}
    history = tools["plex_extended__recently_watched"]
    assert "all_users" not in history.parameters.schema
    from homeassistant.helpers.llm import ToolInput

    details = tools["plex_extended__media_details"]
    with pytest.raises(HomeAssistantError, match="rating_key"):
        await details.async_call(
            hass,
            ToolInput(tool_name=details.name, tool_args={"rating_key": "/audit-marker"}),
            LLMContext(platform="test", context=None, language="en",
                       assistant="conversation", device_id=None),
        )


async def test_assist_descriptions_and_compact_responses(hass, entry_factory, mock_connect):
    from homeassistant.helpers.llm import ToolInput, selector_serializer
    try:
        from probatio import to_openapi as convert
    except ImportError:  # Home Assistant 2026.8
        from voluptuous_openapi import convert
    from custom_components.plex_extended import llm

    entry = entry_factory()
    await _setup_entry(hass, entry)
    ctx = LLMContext(platform="test", context=None, language="en",
                     assistant="conversation", device_id=None)
    provider = llm.async_get_tools(hass, ctx, LLM_API_ASSIST)
    tools = {tool.name.split("__")[-1]: tool for tool in provider.tools}
    for tool in tools.values():
        schema = convert(tool.parameters, custom_serializer=selector_serializer)
        assert all(field.get("description") for field in schema.get("properties", {}).values())
    recent = convert(tools["recently_added"].parameters, custom_serializer=selector_serializer)
    assert "ISO" in recent["properties"]["since"]["description"]
    row = {"rating_key": "123", "title": "Movie", "guid": "plex://movie/123",
           "thumb": "/art", "actors": [str(i) for i in range(10)]}
    payload = {"results": [row], "results_truncated": True}
    query = tools["query_library"]
    with patch("custom_components.plex_extended.llm_tools.async_query_library",
               new=AsyncMock(return_value=payload)):
        response = await query.async_call(
            hass, ToolInput(tool_name=query.name, tool_args={"media_type": "movie"}), ctx
        )
    compact = response["results"][0]
    assert compact["actors"] == row["actors"][:5] and compact["actors_truncated"]
    assert compact["rating_key"] == "123" and response["results_truncated"]
    assert "guid" not in compact and "thumb" not in compact
    assert len(row["actors"]) == 10 and "thumb" in row
    for name in ("media_details", "discover_search", "watchlist"):
        assert await tools[name]._call(AsyncMock(return_value=payload)()) == payload
