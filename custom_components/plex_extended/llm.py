"""Native Home Assistant LLM tool provider for Plex Extended."""

from __future__ import annotations

from typing import Any, override

import voluptuous as vol

from homeassistant.components.llm import LLMTools
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.llm import LLMContext

from .active_streams_llm import ActiveStreamsPlexTool
from .client import PlexExtendedClient
from .const import (
    CONF_ALLOW_LLM_MUTATIONS,
    CONF_ALLOW_LLM_PLAYLIST_MUTATIONS,
    CONF_ALLOW_LLM_WATCHLIST_MUTATIONS,
)
from .discover_watchlist_llm import (
    AddToWatchlistPlexTool,
    DiscoverSearchPlexTool,
    RemoveFromWatchlistPlexTool,
)
from .library_summary_llm import LibrarySummaryPlexTool
from .llm_policy import enabled_llm_clients
from .playlist_mutations_llm import (
    AddToPlaylistPlexTool,
    CreatePlaylistPlexTool,
    RemoveFromPlaylistPlexTool,
)
from .llm_tools import (
    MarkUnwatchedPlexTool,
    MarkWatchedPlexTool,
    _loaded_clients,
    async_get_tools as _async_get_tools,
)
from .related_media_llm import RelatedMediaPlexTool
from .tv_catch_up_llm import TvCatchUpPlexTool

# Shared by every schema that exposes a selector. Keep repeated text brief.
_PARAMETER_HELP = {
    "server": "Configured server",
    "library": "Exact library name",
    "library_id": "From list_libraries",
    "user": "Plex user name",
    "user_id": "From list_users",
    "limit": "Maximum results",
    "title": "Media or list title",
    "query": "Title or name",
    "search_types": "Title categories",
    "media_type": "Item type",
    "media_types": "Allowed item types",
    "playlist_type": "Playlist category",
    "rating_key": "Exact local ID from Plex",
    "rating_keys": "Ordered local IDs",
    "playlist_rating_key": "From list_playlists",
    "guid": "Exact Discover GUID",
    "genres": "Any listed genre",
    "genres_all": "All listed genres",
    "actors": "Cast names",
    "directors": "Director names",
    "collections": "Collection names",
    "content_ratings": "Classifications e.g. PG",
    "studios": "Studio names",
    "audio_languages": "Audio languages",
    "subtitle_languages": "Subtitle languages",
    "labels": "Plex labels",
    "countries": "Production countries",
    "duplicates": "Multiple copies",
    "unmatched": "Missing metadata match",
    "video_codecs": "E.g. hevc",
    "audio_codecs": "E.g. aac",
    "containers": "E.g. mkv",
    "audio_channels": "Channel counts e.g. 6",
    "year": "Release year",
    "year_min": "Earliest year",
    "year_max": "Latest year",
    "decade": "First year e.g. 1990",
    "watched_state": "Playback filter",
    "resolutions": "E.g. 1080 or 4k",
    "hdr": "Dynamic range",
    "duration_min_minutes": "Minimum minutes",
    "duration_max_minutes": "Maximum minutes",
    "added_after": "ISO date/time or 30d",
    "added_before": "ISO date/time or 30d",
    "last_viewed_after": "ISO date/time or 30d",
    "last_viewed_before": "ISO date/time or 30d",
    "sort_by": "Ordering field",
    "sort_order": "Sort direction",
    "since": "Inclusive ISO date/time",
    "before": "Exclusive ISO date/time",
    "within_days": "Last N days",
    "group_tv_by": "Group episode additions",
    "include_new_episodes": "Also include episodes",
    "include_summary": "Include synopsis",
    "include_technical": "Include media formats",
    "include_streams": "Include stream details",
    "include_specials": "Include season zero",
    "include_seasons": "Per-season progress",
    "include_in_progress": "Include partial plays",
    "started_only": "Previously started shows",
    "episode_limit": "Episodes per show",
    "hub_limit": "Maximum groups",
    "item_limit": "Items per group",
    "filter": "Watchlist availability",
    "match_local": "Find local copies",
    "facets": "Group counts by field",
    "facet_limit": "Values per field",
    "include_total_duration": "Sum runtime",
    "states": "Playback states",
    "locality": "Player network",
    **{
        f"{source}_rating_{bound}": "Scale 0–10"
        for source in ("user", "critic", "audience") for bound in ("min", "max")
    },
}

_MUTATION_TOOL_NAMES = {
    "plex_extended__mark_watched",
    "plex_extended__mark_unwatched",
}
_MUTATION_PROMPT = (
    " mark_watched and mark_unwatched change Plex data: use them only when the user "
    "explicitly asks to change watch state, first resolve an exact local rating_key with "
    "a read tool, and never invent a rating_key. A show/season mutation also affects its "
    "child episodes."
)
_ACTIVE_STREAMS_PROMPT = " Use active_streams for live playback."
_TV_CATCH_UP_PROMPT = (
    " Use tv_catch_up across shows. For one show's progress use watch_status instead."
)
_RELATED_MEDIA_PROMPT = (
    " For related_media resolve the local key first and do not invent a ranking across different hubs."
)
_DISCOVER_PROMPT = " Discover and Watchlist use the configured plex.tv account."
_WATCHLIST_MUTATION_PROMPT = (
    " add_to_watchlist and remove_from_watchlist change the configured plex.tv account: "
    "use them only for an explicit user request and only with the exact guid and title "
    "returned by discover_search or other Plex Extended Watchlist data. Never invent or "
    "modify a Discover guid."
)
_PLAYLIST_MUTATION_PROMPT = (
    " create_playlist, add_to_playlist, and remove_from_playlist change regular Plex "
    "playlists for the selected/default Plex user. Use them only for an explicit user "
    "request. Resolve exact local media rating_key values with read tools, and resolve "
    "an existing playlist_rating_key with list_playlists before add/remove. Never invent "
    "identifiers. Smart and radio playlists are read-only for these tools."
)
_LIBRARY_SUMMARY_PROMPT = " Use library_summary for counts, breakdowns and total runtime."


class _RestrictedMarkWatchedPlexTool(MarkWatchedPlexTool):
    """Mark-watched tool restricted to entries that explicitly allow LLM writes."""

    def __init__(
        self,
        clients: dict[str, PlexExtendedClient],
        *,
        force_server_selector: bool,
    ) -> None:
        self._force_server_selector = force_server_selector
        super().__init__(clients)

    @override
    def _server_fields(self) -> dict[Any, Any]:
        if self._force_server_selector:
            return {vol.Required("server"): vol.In(list(self._clients))}
        return super()._server_fields()


class _RestrictedMarkUnwatchedPlexTool(MarkUnwatchedPlexTool):
    """Mark-unwatched tool restricted to entries that explicitly allow LLM writes."""

    def __init__(
        self,
        clients: dict[str, PlexExtendedClient],
        *,
        force_server_selector: bool,
    ) -> None:
        self._force_server_selector = force_server_selector
        super().__init__(clients)

    @override
    def _server_fields(self) -> dict[Any, Any]:
        if self._force_server_selector:
            return {vol.Required("server"): vol.In(list(self._clients))}
        return super()._server_fields()


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Return Plex tools, exposing write tools only for explicitly enabled entries."""
    result = _async_get_tools(hass, llm_context, api_id)
    if result is None:
        return None

    clients = enabled_llm_clients(_loaded_clients(hass))
    if not clients:
        return None

    mutation_clients = {
        label: client
        for label, client in clients.items()
        if bool(client.entry.options.get(CONF_ALLOW_LLM_MUTATIONS, False))
    }
    watchlist_mutation_clients = {
        label: client
        for label, client in clients.items()
        if bool(
            client.entry.options.get(CONF_ALLOW_LLM_WATCHLIST_MUTATIONS, False)
        )
    }
    playlist_mutation_clients = {
        label: client
        for label, client in clients.items()
        if bool(
            client.entry.options.get(CONF_ALLOW_LLM_PLAYLIST_MUTATIONS, False)
        )
    }

    tools = [
        type(tool)(clients)
        for tool in result.tools
        if tool.name not in _MUTATION_TOOL_NAMES
    ]
    tools.extend(
        [
            ActiveStreamsPlexTool(clients),
            LibrarySummaryPlexTool(clients),
            TvCatchUpPlexTool(clients),
            RelatedMediaPlexTool(clients),
            DiscoverSearchPlexTool(clients),
        ]
    )
    if mutation_clients:
        force_server_selector = len(clients) > 1
        tools.extend(
            [
                _RestrictedMarkWatchedPlexTool(
                    mutation_clients,
                    force_server_selector=force_server_selector,
                ),
                _RestrictedMarkUnwatchedPlexTool(
                    mutation_clients,
                    force_server_selector=force_server_selector,
                ),
            ]
        )

    if watchlist_mutation_clients:
        force_server_selector = len(clients) > 1
        tools.extend(
            [
                AddToWatchlistPlexTool(
                    watchlist_mutation_clients,
                    force_server_selector=force_server_selector,
                ),
                RemoveFromWatchlistPlexTool(
                    watchlist_mutation_clients,
                    force_server_selector=force_server_selector,
                ),
            ]
        )

    if playlist_mutation_clients:
        force_server_selector = len(clients) > 1
        tools.extend(
            [
                CreatePlaylistPlexTool(
                    playlist_mutation_clients,
                    force_server_selector=force_server_selector,
                ),
                AddToPlaylistPlexTool(
                    playlist_mutation_clients,
                    force_server_selector=force_server_selector,
                ),
                RemoveFromPlaylistPlexTool(
                    playlist_mutation_clients,
                    force_server_selector=force_server_selector,
                ),
            ]
        )

    for tool in tools:
        for field in tool.parameters.schema:
            field.description = _PARAMETER_HELP.get(str(field), field.description)

    prompt = result.prompt
    if mutation_clients:
        prompt = f"{prompt or ''}{_MUTATION_PROMPT}"
    prompt = (
        f"{prompt or ''}{_ACTIVE_STREAMS_PROMPT}{_TV_CATCH_UP_PROMPT}"
        f"{_RELATED_MEDIA_PROMPT}{_LIBRARY_SUMMARY_PROMPT}{_DISCOVER_PROMPT}"
        f"{_WATCHLIST_MUTATION_PROMPT if watchlist_mutation_clients else ''}"
        f"{_PLAYLIST_MUTATION_PROMPT if playlist_mutation_clients else ''}"
    )

    return LLMTools(tools=tools, prompt=prompt)
