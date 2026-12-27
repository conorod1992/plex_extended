"""Focused unit tests for Plex Extended query hardening."""

from __future__ import annotations

import importlib.util
import asyncio
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from plexapi.exceptions import Unauthorized, NotFound
from requests.exceptions import ConnectionError


ROOT = Path(__file__).parents[1]
COMPONENT = ROOT / "custom_components" / "plex_extended"


def _install_homeassistant_stubs() -> None:
    """Install the tiny subset of Home Assistant modules client.py imports."""
    homeassistant = ModuleType("homeassistant")
    config_entries = ModuleType("homeassistant.config_entries")
    core = ModuleType("homeassistant.core")

    class ConfigEntry:
        pass

    class HomeAssistant:
        pass

    config_entries.ConfigEntry = ConfigEntry
    core.HomeAssistant = HomeAssistant
    sys.modules.setdefault("homeassistant", homeassistant)
    sys.modules.setdefault("homeassistant.config_entries", config_entries)
    sys.modules.setdefault("homeassistant.core", core)


def _load_component_module(name: str, filename: str) -> ModuleType:
    """Load a component module without executing the integration __init__.py."""
    full_name = f"custom_components.plex_extended.{name}"
    spec = importlib.util.spec_from_file_location(full_name, COMPONENT / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    spec.loader.exec_module(module)
    return module


_install_homeassistant_stubs()

custom_components = ModuleType("custom_components")
custom_components.__path__ = [str(ROOT / "custom_components")]
sys.modules.setdefault("custom_components", custom_components)

package = ModuleType("custom_components.plex_extended")
package.__path__ = [str(COMPONENT)]
sys.modules.setdefault("custom_components.plex_extended", package)

const = _load_component_module("const", "const.py")
client_module = _load_component_module("client", "client.py")

PlexExtendedClient = client_module.PlexExtendedClient
PlexExtendedError = client_module.PlexExtendedError


class FakeSection:
    """Minimal Plex library section."""

    def __init__(self, key: str, title: str, section_type: str = "movie") -> None:
        self.key = key
        self.title = title
        self.type = section_type


class FakeLibrary:
    """Minimal Plex library container."""

    def __init__(self, sections: list[FakeSection] | None = None) -> None:
        self._sections = sections or []

    def sections(self) -> list[FakeSection]:
        return self._sections


class FakeServer:
    """Minimal Plex server supporting the query methods under test."""

    def __init__(
        self,
        *,
        search_results: list[SimpleNamespace] | None = None,
        history: list[SimpleNamespace] | None = None,
        sections: list[FakeSection] | None = None,
        accounts: list[SimpleNamespace] | None = None,
    ) -> None:
        self.library = FakeLibrary(sections)
        self.search_results = search_results or []
        self.history = history or []
        self.accounts = accounts or []
        self.search_calls: list[dict[str, object]] = []
        self.fetch_calls: list[dict[str, object]] = []

    def search(self, query, mediatype=None, limit=None, sectionId=None):
        self.search_calls.append(
            {
                "query": query,
                "mediatype": mediatype,
                "limit": limit,
                "sectionId": sectionId,
            }
        )
        return self.search_results

    def fetchItems(
        self,
        key,
        container_start=None,
        container_size=None,
        maxresults=None,
    ):
        start = int(container_start or 0)
        size = int(container_size or maxresults or len(self.history))
        self.fetch_calls.append(
            {
                "key": key,
                "container_start": start,
                "container_size": size,
                "maxresults": maxresults,
            }
        )
        return self.history[start : start + size]

    def systemAccounts(self):
        return self.accounts


def _item(
    title: str,
    media_type: str,
    rating_key: str,
    *,
    library_id: int = 1,
    account_id: int | None = None,
) -> SimpleNamespace:
    """Create a compact fake Plex media item."""
    return SimpleNamespace(
        title=title,
        type=media_type,
        ratingKey=rating_key,
        librarySectionID=library_id,
        viewCount=0,
        accountID=account_id,
    )


def _client(server: FakeServer) -> PlexExtendedClient:
    """Create a client instance for synchronous private-method testing."""
    client = object.__new__(PlexExtendedClient)
    client._server = server
    return client


def test_mixed_search_uses_one_hub_query_and_preserves_plex_order() -> None:
    """Mixed search must not privilege the first requested media type."""
    server = FakeServer(
        search_results=[
            _item("Resident Alien", "show", "10"),
            SimpleNamespace(type="actor", title="Alien Actor"),
            _item("Alien", "movie", "11"),
        ]
    )

    result = _client(server)._search(
        "Alien",
        ["movie", "show"],
        10,
        None,
        False,
        False,
    )

    assert [item["title"] for item in result["results"]] == [
        "Resident Alien",
        "Alien",
    ]
    assert len(server.search_calls) == 1
    assert server.search_calls[0]["mediatype"] is None


def test_single_type_search_keeps_native_plex_type_filter() -> None:
    """Single-type search should remain efficient."""
    server = FakeServer(search_results=[_item("Alien", "movie", "11")])

    _client(server)._search(
        "Alien",
        ["movie"],
        10,
        None,
        False,
        False,
    )

    assert server.search_calls[0]["mediatype"] == "movie"


def test_duplicate_library_names_require_library_id() -> None:
    """Name lookup must fail rather than silently picking the wrong library."""
    sections = [
        FakeSection("1", "Movies"),
        FakeSection("2", "Movies"),
    ]
    client = _client(FakeServer(sections=sections))

    with pytest.raises(PlexExtendedError, match="Use library_id instead"):
        client._section("Movies")

    assert client._section(library_id="2") is sections[1]


def test_filtered_history_pages_until_requested_results_are_filled() -> None:
    """Media-type filtering must continue past a TV-heavy first history page."""
    history = [
        _item(f"Episode {index}", "episode", str(index)) for index in range(120)
    ] + [
        _item("Alien", "movie", "200"),
        _item("Aliens", "movie", "201"),
        _item("Alien 3", "movie", "202"),
    ]
    server = FakeServer(history=history)

    result = _client(server)._recently_watched(
        2,
        None,
        None,
        ["movie"],
        False,
        all_users=True,
    )

    assert [item["title"] for item in result["results"]] == ["Alien", "Aliens"]
    assert [call["container_start"] for call in server.fetch_calls] == [0, 100]


def test_history_accepts_stable_library_and_user_ids() -> None:
    """Stable IDs should flow into the Plex history request exactly."""
    section = FakeSection("2", "TV Shows", "show")
    server = FakeServer(
        history=[_item("Pilot", "episode", "300", library_id=2, account_id=7)],
        sections=[section],
        accounts=[SimpleNamespace(id=7, name="Conor")],
    )

    result = _client(server)._recently_watched(
        1,
        None,
        None,
        ["episode"],
        False,
        "2",
        "7",
    )

    query = parse_qs(urlsplit(server.fetch_calls[0]["key"]).query)
    assert query["librarySectionID"] == ["2"]
    assert query["accountID"] == ["7"]
    assert result["results"][0]["user"] == "Conor"


def test_llm_summaries_default_off() -> None:
    """LLM list/search responses should default to compact payloads."""
    assert const.DEFAULT_LLM_INCLUDE_SUMMARY is False


def test_connection_rejects_wrong_server_identity(monkeypatch) -> None:
    """A valid token must never silently connect this entry to another server."""
    class Server:
        machineIdentifier = "different-machine"

    monkeypatch.setattr(client_module, "PlexServer", lambda *args: Server())

    class Hass:
        async def async_add_executor_job(self, func, *args):
            return func(*args)

    entry = SimpleNamespace(data={
        const.CONF_BASE_URL: "http://plex.example:32400",
        const.CONF_SERVER_TOKEN: "token",
        const.CONF_MACHINE_IDENTIFIER: "expected-machine",
    })
    client = PlexExtendedClient(Hass(), entry)
    with pytest.raises(client_module.PlexExtendedConnectionError, match="identity"):
        asyncio.run(client.async_connect())
    assert client._server is None


def test_connection_accepts_matching_server_identity(monkeypatch) -> None:
    """A matching machine identifier must keep normal connection behaviour."""
    class Server:
        machineIdentifier = "expected-machine"

    monkeypatch.setattr(client_module, "PlexServer", lambda *args: Server())

    class Hass:
        async def async_add_executor_job(self, func, *args):
            return func(*args)

    entry = SimpleNamespace(data={
        const.CONF_BASE_URL: "http://plex.example:32400",
        const.CONF_SERVER_TOKEN: "token",
        const.CONF_MACHINE_IDENTIFIER: "expected-machine",
    })
    client = PlexExtendedClient(Hass(), entry)
    asyncio.run(client.async_connect())
    assert isinstance(client._server, Server)


def test_plex_tv_account_uses_original_login_token_not_server_token(monkeypatch) -> None:
    """Shared-server resource tokens must not replace the user's plex.tv login."""
    created = []
    class Account:
        def __init__(self, token):
            created.append(token)

    monkeypatch.setattr(client_module, "MyPlexAccount", Account)
    client = object.__new__(PlexExtendedClient)
    client._server = SimpleNamespace(myPlexAccount=lambda: pytest.fail("used server token"))
    client.entry = SimpleNamespace(data={
        const.CONF_ACCOUNT_TOKEN: "my-plex-account-token",
        const.CONF_SERVER_TOKEN: "shared-server-token",
    })
    first = client._plex_account()
    assert first is client._plex_account()
    assert created == ["my-plex-account-token"]


def test_legacy_manual_plex_account_falls_back_to_server_token() -> None:
    """Existing config entries without account_token retain legacy behaviour."""
    account = object()
    client = object.__new__(PlexExtendedClient)
    client._server = SimpleNamespace(myPlexAccount=lambda: account)
    client.entry = SimpleNamespace(data={const.CONF_SERVER_TOKEN: "legacy-token"})
    assert client._plex_account() is account


@pytest.mark.parametrize("failure", [Unauthorized("expired"), ConnectionError("offline")])
def test_search_technical_enrichment_preserves_auth_and_network_errors(failure) -> None:
    server = FakeServer(search_results=[_item("Alien", "movie", "11")])
    def fail(*args):
        raise failure
    server.fetchItem = fail
    with pytest.raises(type(failure)):
        _client(server)._search("Alien", ["movie"], 10, None, False, True)


def test_search_technical_enrichment_allows_missing_optional_item() -> None:
    server = FakeServer(search_results=[_item("Alien", "movie", "11")])
    def not_found(*args):
        raise NotFound("missing details")
    server.fetchItem = not_found
    result = _client(server)._search("Alien", ["movie"], 10, None, False, True)
    assert result["count"] == 1
    assert result["results"][0]["title"] == "Alien"



def test_opt_in_stream_details_include_flags_without_private_part_metadata() -> None:
    """Detailed media stream results must never expose paths, keys or stream IDs."""
    stream = SimpleNamespace(
        streamType=3, codec="srt", language="English", languageCode="eng",
        selected=False, default=False, forced=True, title="English Forced",
        id=999, key="/private/subtitle/key", file="/private/alien.srt",
    )
    audio = SimpleNamespace(
        streamType=2, codec="truehd", languageCode="eng", channels=8,
        audioChannelLayout="7.1", default=True, forced=False,
        file="/private/audio.mka",
    )
    part = SimpleNamespace(
        streams=[stream, audio], file="/private/alien.mkv", key="/private/part",
        id=555,
    )
    media = SimpleNamespace(parts=[part], container="mkv", videoResolution="4k")
    item = SimpleNamespace(
        ratingKey="1", type="movie", title="Alien", viewCount=0, duration=1000,
        viewOffset=0, media=[media], editionTitle="Director's Cut",
    )
    client = _client(FakeServer())
    basic = client._serialize_item(item, include_summary=False, include_technical=True)
    detailed = client._serialize_item(item, include_summary=False, include_streams=True)

    assert "parts" not in basic["media"][0]
    assert "edition" not in basic
    assert detailed["edition"] == "Director's Cut"
    assert detailed["media"][0]["parts"][0]["streams"][0]["forced"] is True
    assert detailed["media"][0]["parts"][0]["streams"][0]["selected"] is False
    assert detailed["media"][0]["parts"][0]["streams"][1]["channel_layout"] == "7.1"
    serialized = repr(detailed)
    for private in ("/private", "999", "555", "/subtitle/key"):
        assert private not in serialized


def test_browse_truncation_and_available_metadata():
    rows = [_item("A", "movie", "1"), _item("B", "movie", "2")]
    rows[0].guids = [SimpleNamespace(id="imdb://tt101"), SimpleNamespace(id="tmdb://123")]
    rows[0].userRating = 8.5
    rows[0].originallyAvailableAt = "2024-01-02"
    server = FakeServer(search_results=rows, history=rows)
    server.continueWatching = server.library.onDeck = lambda: rows
    client = _client(server)
    for limit in (1, 2):
        for result in (
            client._search("query", ["movie"], limit, None, False, False),
            client._on_deck(limit, None, False),
            client._continue_watching(limit, None, False),
            client._recently_watched(limit, None, None, None, False, all_users=True),
        ):
            assert result["count"] == limit
            assert result["results_truncated"] is (limit == 1)
            first = result["results"][0]
            assert first["imdb_id"] == "tt101" and first["tmdb_id"] == "123"
            assert first["user_rating"] == 8.5 and first["release_date"] == "2024-01-02"
