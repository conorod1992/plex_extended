"""Plex client and query helpers for Plex Extended."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from functools import partial
from time import monotonic
from typing import Any, TypeVar
from urllib.parse import urlencode

from plexapi.base import PlexPartialObject
from plexapi.exceptions import BadRequest, NotFound, Unauthorized
from plexapi.myplex import MyPlexAccount
from plexapi.server import PlexServer
from requests.exceptions import RequestException

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_ACCOUNT_TOKEN,
    CONF_BASE_URL,
    CONF_MACHINE_IDENTIFIER,
    CONF_SERVER_TOKEN,
    DEFAULT_LIMIT,
    DEFAULT_SEARCH_TYPES,
    HISTORY_PAGE_SIZE,
    MAX_LIMIT,
)

_T = TypeVar("_T")
_switched_user: ContextVar[int | None] = ContextVar("plex_extended_user", default=None)


class PlexExtendedError(Exception):
    """Base Plex Extended error."""


class PlexExtendedAuthenticationError(PlexExtendedError):
    """Raised when Plex rejects the configured token."""


class PlexExtendedConnectionError(PlexExtendedError):
    """Raised when Plex cannot be reached."""


def positive_rating_key(value: Any) -> int:
    """Only integer keys select local metadata in PlexAPI. Strings are URLs."""
    text = str(value)
    if text.isascii() and text.isdecimal() and len(text) <= 19 and int(text) > 0:
        return int(text)
    raise PlexExtendedError("rating_key must be a positive local Plex numeric ID")


def list_row(item: _T) -> _T:
    """Keep transient Plex list rows partial. Detail requests are explicit."""
    if isinstance(item, PlexPartialObject):
        item._autoReload = False
    return item


def episode_watch_state(item: Any) -> str | None:
    """Distinguish partial, complete and unknown show/season states without I/O."""
    fields = vars(item)
    total = fields.get("leafCount")
    viewed = fields.get("viewedLeafCount")
    if not isinstance(total, int) or not isinstance(viewed, int):
        return None
    if total <= 0 or not 0 <= viewed <= total:
        return None
    if viewed == total:
        return "watched"
    return "in_progress" if viewed else "unwatched"


def _iso(value: Any) -> str | None:
    """Convert a Plex date/datetime to an ISO string."""
    if value is None:
        return None
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return isoformat()
    return str(value)


def _tag_names(values: Iterable[Any] | None) -> list[str]:
    """Return tag names from Plex tag objects."""
    if not values:
        return []
    result: list[str] = []
    for value in values:
        name = getattr(value, "tag", None) or getattr(value, "title", None)
        if name:
            result.append(str(name))
    return result


class PlexExtendedClient:
    """Thread-safe async wrapper around the synchronous PlexAPI client."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the client."""
        self.hass = hass
        self.entry = entry
        self._server: PlexServer | None = None
        self._lock = asyncio.Lock()
        self._plex_extended_user_servers: dict[int, PlexServer] = {}

    @property
    def server_name(self) -> str:
        """Return the configured server name."""
        return self.entry.title

    async def async_connect(self) -> None:
        """Connect and validate the configured Plex server."""
        try:
            async with self._lock:
                server = await self.hass.async_add_executor_job(
                    PlexServer,
                    self.entry.data[CONF_BASE_URL],
                    self.entry.data[CONF_SERVER_TOKEN],
                )
                expected_id = str(self.entry.data[CONF_MACHINE_IDENTIFIER])
                actual_id = str(server.machineIdentifier or "")
                if actual_id != expected_id:
                    raise PlexExtendedConnectionError(
                        "Connected Plex server identity does not match the configured "
                        "server. Check the server address before retrying."
                    )
                self._server = server
        except PlexExtendedConnectionError:
            raise
        except Unauthorized as err:
            raise PlexExtendedAuthenticationError(
                "Plex rejected the configured token"
            ) from err
        except RequestException as err:
            raise PlexExtendedConnectionError(
                f"Unable to connect to Plex: {err}"
            ) from err
        except Exception as err:
            raise PlexExtendedConnectionError(
                f"Unable to connect to Plex: {err}"
            ) from err

    async def async_close(self) -> None:
        """Release the connected Plex server object."""
        async with self._lock:
            self._server = None
            self._plex_extended_user_servers.clear()
            self.__dict__.pop("_plex_extended_account", None)

    def _run_operation(self, operation: Callable[[], _T]) -> _T:
        """Scope switched credentials to this executor operation, including lazy loads."""
        token = _switched_user.set(None)
        try:
            return operation()
        except Unauthorized as err:
            account_id = _switched_user.get()
            if account_id is None:
                raise
            self._plex_extended_user_servers.pop(account_id, None)
            # systemAccounts() is cached. Only a fresh failure warrants reauth.
            self._require_server().query("/accounts")
            raise PlexExtendedError(
                f"Plex rejected the session for user {account_id}. "
                "The next request will obtain a new session."
            ) from err
        finally:
            _switched_user.reset(token)

    async def _async_run(
        self,
        func: Callable[..., _T],
        *args: Any,
        **kwargs: Any,
    ) -> _T:
        """Run a PlexAPI operation in the executor and serialize access."""
        try:
            async with self._lock:
                return await self.hass.async_add_executor_job(
                    self._run_operation, partial(func, *args, **kwargs)
                )
        except Unauthorized as err:
            self.entry.async_start_reauth(self.hass)
            raise PlexExtendedAuthenticationError(
                "Plex authorization is no longer valid"
            ) from err
        except RequestException as err:
            raise PlexExtendedConnectionError(
                f"Unable to communicate with Plex: {err}"
            ) from err
        except (BadRequest, NotFound) as err:
            raise PlexExtendedError(str(err)) from err
        except PlexExtendedError:
            raise
        except Exception as err:
            raise PlexExtendedError(str(err)) from err

    def _plex_account(self) -> Any:
        """Use the original plex.tv login, not a shared server resource token."""
        token = self.entry.data.get(CONF_ACCOUNT_TOKEN)
        if token:
            account = getattr(self, "_plex_extended_account", None)
            if account is None:
                account = MyPlexAccount(token=token)
                self._plex_extended_account = account
            return account
        # Legacy and manual entries have only the server token.
        return self._require_server().myPlexAccount()

    def _require_server(self) -> PlexServer:
        """Return the connected server."""
        if self._server is None:
            raise PlexExtendedConnectionError("Plex client is not connected")
        return self._server

    @staticmethod
    def _sections(server: PlexServer, *, refresh: bool = False) -> list[Any]:
        """Expire PlexAPI's cached section index per server and household user."""
        library = server.library
        now = monotonic()
        if refresh or now >= getattr(library, "_plex_extended_expiry", 0):
            # PlexAPI exposes no public refresh of just the section directory.
            vars(library).pop("_loadSections", None)
            library._plex_extended_expiry = now + 300
        return library.sections()

    def _section(
        self,
        library: str | None = None,
        library_id: str | int | None = None,
        server: PlexServer | None = None,
    ) -> Any | None:
        """Resolve a library by exact ID or unambiguous case-insensitive name."""
        if not library and library_id is None:
            return None

        target_server = server or self._require_server()
        sections = self._sections(target_server)

        if library_id is not None:
            wanted_id = str(library_id)
            matches = [section for section in sections if str(section.key) == wanted_id]
            if not matches:
                raise PlexExtendedError(f"Plex library ID not found: {library_id}")
            section = matches[0]
            if library and section.title.casefold() != library.casefold():
                raise PlexExtendedError(
                    f"Plex library ID {library_id} is '{section.title}', not '{library}'"
                )
            return section

        assert library is not None
        wanted = library.casefold()
        matches = [
            section for section in sections if section.title.casefold() == wanted
        ]
        if not matches:
            raise PlexExtendedError(f"Plex library not found: {library}")
        if len(matches) > 1:
            ids = ", ".join(str(section.key) for section in matches)
            raise PlexExtendedError(
                f"Multiple Plex libraries are named '{library}'. Use library_id instead "
                f"(matching IDs: {ids})"
            )
        return matches[0]

    @staticmethod
    def _normalize_types(
        search_types: list[str] | tuple[str, ...] | None,
    ) -> list[str]:
        """Normalize requested media types."""
        values = list(search_types or DEFAULT_SEARCH_TYPES)
        return list(dict.fromkeys(values))

    @staticmethod
    def _normalize_limit(limit: int | None) -> int:
        """Clamp result counts to a safe range."""
        return max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))

    def _serialize_technical(
        self, item: Any, *, include_streams: bool = False
    ) -> list[dict[str, Any]]:
        """Serialize non-sensitive media versions and optionally their streams."""
        result: list[dict[str, Any]] = []
        for media in getattr(item, "media", []) or []:
            media_data = {
                key: value
                for key, value in {
                    "container": getattr(media, "container", None),
                    "bitrate": getattr(media, "bitrate", None),
                    "video_resolution": getattr(media, "videoResolution", None),
                    "video_codec": getattr(media, "videoCodec", None),
                    "audio_codec": getattr(media, "audioCodec", None),
                    "width": getattr(media, "width", None),
                    "height": getattr(media, "height", None),
                    "video_frame_rate": getattr(media, "videoFrameRate", None),
                    "audio_channels": getattr(media, "audioChannels", None),
                }.items()
                if value is not None
            }
            if include_streams:
                parts: list[dict[str, Any]] = []
                for part in getattr(media, "parts", []) or []:
                    streams: list[dict[str, Any]] = []
                    for stream in getattr(part, "streams", []) or []:
                        kind = getattr(stream, "streamType", None)
                        try:
                            kind = int(kind)
                        except (TypeError, ValueError):
                            continue
                        if kind not in (1, 2, 3):
                            continue
                        values = {
                            "type": {1: "video", 2: "audio", 3: "subtitle"}[kind],
                            "codec": getattr(stream, "codec", None),
                            "language": getattr(stream, "language", None),
                            "language_code": getattr(stream, "languageCode", None),
                            "title": getattr(stream, "title", None),
                            "display_title": getattr(stream, "displayTitle", None),
                            "selected": getattr(stream, "selected", None),
                            "default": getattr(stream, "default", None),
                            "forced": getattr(stream, "forced", None),
                            "channels": getattr(stream, "channels", None) if kind == 2 else None,
                            "channel_layout": (
                                getattr(stream, "audioChannelLayout", None)
                                if kind == 2 else None
                            ),
                            "bitrate": getattr(stream, "bitrate", None),
                            "bit_depth": getattr(stream, "bitDepth", None),
                            "sampling_rate": (
                                getattr(stream, "samplingRate", None)
                                if kind == 2 else None
                            ),
                        }
                        streams.append({
                            key: value for key, value in values.items()
                            if value is not None
                        })
                    # Deliberately omit Plex part IDs, keys, URLs and filesystem paths.
                    parts.append({"streams": streams})
                media_data["parts"] = parts
            result.append(media_data)
        return result

    def _serialize_item(
        self,
        item: Any,
        *,
        include_summary: bool = True,
        include_technical: bool = False,
        include_streams: bool = False,
        users: dict[int, str] | None = None,
    ) -> dict[str, Any]:
        """Convert a Plex media/history object to compact JSON-safe data."""
        list_row(item)
        duration = getattr(item, "duration", None)
        view_offset = getattr(item, "viewOffset", None)
        progress = None
        if duration and view_offset is not None:
            progress = round((float(view_offset) / float(duration)) * 100, 1)

        kind = getattr(item, "type", None)
        if kind in {"show", "season"}:
            # PlexAPI compares both counts directly, so two absent counts
            # otherwise make a sparse search result look fully watched.
            state = episode_watch_state(item)
            watched = None if state is None else state == "watched"
            view_count = None
        else:
            view_count = getattr(item, "viewCount", None)
            played = getattr(item, "isPlayed", view_count)
            watched = None if played is None else bool(played)

        account_id = getattr(item, "accountID", None)
        rating_key = getattr(item, "ratingKey", None)
        data: dict[str, Any] = {
            "rating_key": str(rating_key) if rating_key is not None else None,
            "type": getattr(item, "type", None),
            "title": getattr(item, "title", None),
            "year": getattr(item, "year", None),
            "library": getattr(item, "librarySectionTitle", None),
            "library_id": getattr(item, "librarySectionID", None),
            "parent_title": getattr(item, "parentTitle", None),
            "grandparent_title": getattr(item, "grandparentTitle", None),
            "season": (
                getattr(item, "index", None) if kind == "season"
                else getattr(item, "parentIndex", None) if kind == "episode" else None
            ),
            "episode": getattr(item, "index", None) if kind == "episode" else None,
            "disc": getattr(item, "parentIndex", None) if kind == "track" else None,
            "track": getattr(item, "index", None) if kind == "track" else None,
            "duration_ms": duration,
            "view_offset_ms": view_offset,
            "progress_percent": progress,
            "view_count": view_count,
            "watched": watched,
            "added_at": _iso(getattr(item, "addedAt", None)),
            "last_viewed_at": _iso(getattr(item, "lastViewedAt", None)),
            "viewed_at": _iso(getattr(item, "viewedAt", None)),
            "content_rating": getattr(item, "contentRating", None),
            "rating": getattr(item, "rating", None),
            "audience_rating": getattr(item, "audienceRating", None),
            "studio": getattr(item, "studio", None),
            "guid": getattr(item, "guid", None),
            "genres": _tag_names(getattr(item, "genres", None)),
            "directors": _tag_names(getattr(item, "directors", None)),
            "thumb": getattr(item, "thumb", None),
            "account_id": account_id,
            "user": (
                users.get(int(account_id))
                if users and account_id is not None
                else None
            ),
        }
        data.update({
            "user_rating": getattr(item, "userRating", None),
            "release_date": _iso(getattr(item, "originallyAvailableAt", None)),
        })
        if kind in {"show", "season"}:
            data["episode_count"] = getattr(item, "leafCount", None)
            data["watched_episode_count"] = getattr(item, "viewedLeafCount", None)
        for guid in getattr(item, "guids", None) or []:
            provider, _, identifier = str(getattr(guid, "id", "")).partition("://")
            if provider in {"imdb", "tmdb"} and identifier:
                data[f"{provider}_id"] = identifier
        if include_summary:
            data["summary"] = getattr(item, "summary", None)
        if include_technical or include_streams:
            data["media"] = self._serialize_technical(item, include_streams=include_streams)
        if include_streams:
            edition = getattr(item, "editionTitle", None)
            if edition:
                data["edition"] = str(edition)
        return {
            key: value
            for key, value in data.items()
            if value not in (None, [], "")
        }

    def _search(
        self,
        query: str,
        search_types: list[str] | None,
        limit: int,
        library: str | None,
        include_summary: bool,
        include_technical: bool,
        library_id: str | int | None = None,
        server: PlexServer | None = None,
    ) -> dict[str, Any]:
        """Search Plex while preserving Plex's cross-category relevance ordering."""
        target_server = server or self._require_server()
        section = self._section(library, library_id, target_server)
        section_id = section.key if section else None
        media_types = self._normalize_types(search_types)
        requested_types = set(media_types)
        max_results = self._normalize_limit(limit)

        mediatype = media_types[0] if len(media_types) == 1 else None
        matches = target_server.search(
            query,
            mediatype=mediatype,
            limit=max_results + 1,
            sectionId=section_id,
        )

        results: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for match in matches:
            list_row(match)
            match_type = str(getattr(match, "type", ""))
            if match_type not in requested_types:
                continue

            match_library_id = getattr(match, "librarySectionID", None)
            rating_key = getattr(match, "ratingKey", None)
            if match_library_id is None or rating_key is None:
                continue
            if section_id is not None and str(match_library_id) != str(section_id):
                continue

            identity = (match_type, str(rating_key))
            if identity in seen:
                continue
            seen.add(identity)
            if len(results) == max_results:
                break

            if include_technical:
                try:
                    match = target_server.fetchItem(rating_key)
                except (Unauthorized, RequestException):
                    raise
                except (BadRequest, NotFound):
                    # Technical enrichment is optional when Plex cannot retrieve
                    # an individual item's details.
                    pass

            results.append(
                self._serialize_item(
                    match,
                    include_summary=include_summary,
                    include_technical=include_technical,
                )
            )

        return {
            "success": True,
            "query": query,
            "results_truncated": len(seen) > max_results,
            "count": len(results),
            "results": results,
        }

    async def async_search(
        self,
        query: str,
        search_types: list[str] | None = None,
        limit: int = DEFAULT_LIMIT,
        library: str | None = None,
        include_summary: bool = True,
        include_technical: bool = False,
        library_id: str | int | None = None,
    ) -> dict[str, Any]:
        """Search Plex."""
        return await self._async_run(
            self._search,
            query,
            search_types,
            limit,
            library,
            include_summary,
            include_technical,
            library_id,
        )

    def _recently_added(
        self,
        limit: int,
        library: str | None,
        media_types: list[str] | None,
        include_summary: bool,
        library_id: str | int | None = None,
        server: PlexServer | None = None,
    ) -> dict[str, Any]:
        """Return recently added media."""
        target_server = server or self._require_server()
        max_results = self._normalize_limit(limit)
        types = set(media_types or [])
        section = self._section(library, library_id, target_server)
        if section:
            items = section.recentlyAdded(maxresults=MAX_LIMIT)
        else:
            items = target_server.library.recentlyAdded()
        if types:
            items = [item for item in items if getattr(item, "type", None) in types]
        items = list(items)
        truncated = len(items) > max_results
        items = items[:max_results]
        return {
            "success": True,
            "results_truncated": truncated,
            "count": len(items),
            "results": [
                self._serialize_item(item, include_summary=include_summary)
                for item in items
            ],
        }

    async def async_recently_added(
        self,
        limit: int = DEFAULT_LIMIT,
        library: str | None = None,
        media_types: list[str] | None = None,
        include_summary: bool = True,
        library_id: str | int | None = None,
    ) -> dict[str, Any]:
        """Return recently added media."""
        return await self._async_run(
            self._recently_added,
            limit,
            library,
            media_types,
            include_summary,
            library_id,
        )

    def _user_map(self) -> dict[int, str]:
        """Return Plex system account names keyed by account ID."""
        return {
            int(account.id): str(account.name)
            for account in self._require_server().systemAccounts()
        }

    @staticmethod
    def _resolve_user_id(
        users: dict[int, str],
        user: str | None,
        user_id: str | int | None,
    ) -> int | None:
        """Resolve a Plex account by exact ID or unambiguous case-insensitive name."""
        if user is not None and not user.strip():
            raise PlexExtendedError("Plex user cannot be blank. Omit it to use the default.")
        if user_id is not None:
            try:
                account_id = int(user_id)
            except (TypeError, ValueError) as err:
                raise PlexExtendedError(f"Invalid Plex user ID: {user_id}") from err
            if account_id not in users:
                raise PlexExtendedError(f"Plex user ID not found: {user_id}")
            if user and users[account_id].casefold() != user.casefold():
                raise PlexExtendedError(
                    f"Plex user ID {user_id} is '{users[account_id]}', not '{user}'"
                )
            return account_id

        if not user:
            return None

        wanted = user.casefold()
        matches = [
            account_id
            for account_id, name in users.items()
            if name.casefold() == wanted
        ]
        if not matches:
            raise PlexExtendedError(f"Plex user not found: {user}")
        if len(matches) > 1:
            ids = ", ".join(str(account_id) for account_id in matches)
            raise PlexExtendedError(
                f"Multiple Plex users are named '{user}'. Use user_id instead "
                f"(matching IDs: {ids})"
            )
        return matches[0]

    @staticmethod
    def _history_key(account_id: int | None, section_id: Any | None) -> str:
        """Build the same watched-history endpoint used by PlexAPI.history()."""
        args: list[tuple[str, str]] = [("sort", "viewedAt:desc")]
        if account_id is not None:
            args.append(("accountID", str(account_id)))
        if section_id is not None:
            args.append(("librarySectionID", str(section_id)))
        return f"/status/sessions/history/all?{urlencode(args)}"

    @staticmethod
    def _history_rows(server: PlexServer, key: str) -> Iterable[Any]:
        """Stop an ignored page offset from blocking the shared executor lock."""
        previous = None
        offset = 0
        while True:
            page = list(
                server.fetchItems(
                    key,
                    container_start=offset,
                    container_size=HISTORY_PAGE_SIZE,
                    maxresults=HISTORY_PAGE_SIZE,
                )
            )
            if not page:
                return
            # Repeated plays can share a media key. Compare history events.
            signature = tuple(
                getattr(row, "historyKey", None) or (
                    getattr(row, "accountID", None), getattr(row, "viewedAt", None),
                    getattr(row, "ratingKey", None),
                )
                for row in page
            )
            if signature == previous:
                raise PlexExtendedError("Plex repeated a viewing history page")
            previous = signature
            yield from page
            if len(page) < HISTORY_PAGE_SIZE:
                return
            offset += len(page)

    def _serialize_history(self, item: Any, **kwargs: Any) -> dict[str, Any]:
        """A play event does not establish current state or lifetime play count."""
        data = self._serialize_item(item, **kwargs)
        for field in ("watched", "view_count", "progress_percent", "view_offset_ms"):
            data.pop(field, None)
        data["event"] = "viewed"
        return data

    def _recently_watched(
        self,
        limit: int,
        library: str | None,
        user: str | None,
        media_types: list[str] | None,
        include_summary: bool,
        library_id: str | int | None = None,
        user_id: str | int | None = None,
        *,
        all_users: bool = False,
    ) -> dict[str, Any]:
        """Return Plex watch history, paging until requested filtered results are filled."""
        server = self._require_server()
        max_results = self._normalize_limit(limit)
        section = self._section(library, library_id)
        users = self._user_map()
        account_id = self._resolve_user_id(users, user, user_id)
        if account_id is None and not all_users:
            raise PlexExtendedError("Select a Plex history user or configure a default user")
        types = set(media_types or [])

        history_key = self._history_key(
            account_id,
            section.key if section else None,
        )
        matched: list[Any] = []
        for item in self._history_rows(server, history_key):
            if account_id is not None and getattr(item, "accountID", None) != account_id:
                continue
            if types and getattr(item, "type", None) not in types:
                continue
            matched.append(item)
            if len(matched) > max_results:
                break

        return {
            "success": True,
            "results_truncated": len(matched) > max_results,
            "count": min(len(matched), max_results),
            "results": [
                self._serialize_history(
                    item,
                    include_summary=include_summary,
                    users=users,
                )
                for item in matched[:max_results]
            ],
        }

    async def async_recently_watched(
        self,
        limit: int = DEFAULT_LIMIT,
        library: str | None = None,
        user: str | None = None,
        media_types: list[str] | None = None,
        include_summary: bool = True,
        library_id: str | int | None = None,
        user_id: str | int | None = None,
    ) -> dict[str, Any]:
        """Return watch history."""
        return await self._async_run(
            self._recently_watched,
            limit,
            library,
            user,
            media_types,
            include_summary,
            library_id,
            user_id,
        )

    def _continue_watching(
        self,
        limit: int,
        library: str | None,
        include_summary: bool,
        library_id: str | int | None = None,
        server: PlexServer | None = None,
    ) -> dict[str, Any]:
        """Return Continue Watching items."""
        target_server = server or self._require_server()
        max_results = self._normalize_limit(limit)
        section = self._section(library, library_id, target_server)
        items = (
            section.continueWatching()
            if section
            else target_server.continueWatching()
        )
        items = list(items)
        truncated = len(items) > max_results
        items = items[:max_results]
        return {
            "success": True,
            "results_truncated": truncated,
            "count": len(items),
            "results": [
                self._serialize_item(item, include_summary=include_summary)
                for item in items
            ],
        }

    async def async_continue_watching(
        self,
        limit: int = DEFAULT_LIMIT,
        library: str | None = None,
        include_summary: bool = True,
        library_id: str | int | None = None,
    ) -> dict[str, Any]:
        """Return Continue Watching items."""
        return await self._async_run(
            self._continue_watching,
            limit,
            library,
            include_summary,
            library_id,
        )

    def _on_deck(
        self,
        limit: int,
        library: str | None,
        include_summary: bool,
        library_id: str | int | None = None,
        server: PlexServer | None = None,
    ) -> dict[str, Any]:
        """Return On Deck items."""
        target_server = server or self._require_server()
        max_results = self._normalize_limit(limit)
        section = self._section(library, library_id, target_server)
        items = section.onDeck() if section else target_server.library.onDeck()
        items = list(items)
        truncated = len(items) > max_results
        items = items[:max_results]
        return {
            "success": True,
            "results_truncated": truncated,
            "count": len(items),
            "results": [
                self._serialize_item(item, include_summary=include_summary)
                for item in items
            ],
        }

    async def async_on_deck(
        self,
        limit: int = DEFAULT_LIMIT,
        library: str | None = None,
        include_summary: bool = True,
        library_id: str | int | None = None,
    ) -> dict[str, Any]:
        """Return On Deck items."""
        return await self._async_run(
            self._on_deck,
            limit,
            library,
            include_summary,
            library_id,
        )

    def _media_details(
        self,
        rating_key: str,
        include_technical: bool,
        server: PlexServer | None = None,
        include_streams: bool = False,
    ) -> dict[str, Any]:
        """Return details for a Plex rating key."""
        target_server = server or self._require_server()
        item = target_server.fetchItem(positive_rating_key(rating_key))
        result = self._serialize_item(
            item,
            include_summary=True,
            include_technical=include_technical,
            include_streams=include_streams,
        )
        actors = _tag_names(getattr(item, "roles", None))
        if actors:
            result["actors"] = actors
        return {"success": True, "result": result}

    async def async_media_details(
        self, rating_key: str, include_technical: bool = True,
        include_streams: bool = False,
    ) -> dict[str, Any]:
        """Return details for a Plex item."""
        return await self._async_run(
            self._media_details,
            rating_key,
            include_technical,
            None,
            include_streams,
        )

    def _list_libraries(self) -> dict[str, Any]:
        """Return available Plex libraries."""
        sections = self._sections(self._require_server(), refresh=True)
        return {
            "success": True,
            "count": len(sections),
            "libraries": [
                {
                    "id": str(section.key),
                    "title": section.title,
                    "type": getattr(section, "type", None),
                    "uuid": getattr(section, "uuid", None),
                }
                for section in sections
            ],
        }

    async def async_list_libraries(self) -> dict[str, Any]:
        """Return available Plex libraries."""
        return await self._async_run(self._list_libraries)

    def _list_users(self) -> dict[str, Any]:
        """Return users known to this Plex server."""
        accounts = self._require_server().systemAccounts()
        return {
            "success": True,
            "count": len(accounts),
            "users": [
                {"id": int(account.id), "name": str(account.name)}
                for account in accounts
            ],
        }

    async def async_list_users(self) -> dict[str, Any]:
        """Return Plex users."""
        return await self._async_run(self._list_users)

    def _test_connection(self) -> dict[str, Any]:
        """Test server connectivity."""
        server = self._require_server()
        identity = server.identity()
        return {
            "success": True,
            "server": server.friendlyName,
            "machine_identifier": server.machineIdentifier,
            "version": getattr(identity, "version", None) or server.version,
            "platform": server.platform,
        }

    async def async_test_connection(self) -> dict[str, Any]:
        """Test server connectivity."""
        return await self._async_run(self._test_connection)
