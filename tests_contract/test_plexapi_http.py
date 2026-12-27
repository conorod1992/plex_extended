"""Real PlexAPI + local HTTP server contract tests (no Plex account or secrets).

The tests deliberately instantiate the installed PlexAPI classes rather than
substituting fake Collection/Playlist objects. They exercise HTTP transport,
XML parsing, container pagination and failure handling together.
"""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
from plexapi.server import PlexServer
from plexapi.exceptions import BadRequest, Unauthorized


class FixtureHandler(BaseHTTPRequestHandler):
    requests_seen = []
    ignore_offset = False
    fail_requests = False
    reject_next_items_request = False
    items_request_count = 0
    mixed_items = False
    duplicate_media = False
    radio = False
    played = False

    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urlsplit(self.path)
        self.requests_seen.append((url.path, parse_qs(url.query), dict(self.headers)))
        if self.fail_requests:
            self.send_response(503)
            self.end_headers()
            return
        if url.path == "/playlists/9/items":
            type(self).items_request_count += 1
            if self.reject_next_items_request:
                type(self).reject_next_items_request = False
                self.send_response(401)
                self.end_headers()
                return
        if url.path == "/":
            payload = (
                '<MediaContainer size="0" friendlyName="Fixture PMS" '
                'machineIdentifier="fixture-machine" version="1.41.0" />'
            )
        elif url.path in {"/playlists", "/playlists/9"}:
            payload = (
                '<MediaContainer size="1">'
                '<Playlist ratingKey="9" key="/playlists/9" title="Test" '
                f'playlistType="video" type="playlist" leafCount="60" radio="{int(self.radio)}" />'
                '</MediaContainer>'
            )
        elif url.path in {"/:/scrobble", "/:/unscrobble"}:
            type(self).played = url.path == "/:/scrobble"
            payload = '<MediaContainer size="0"/>'
        elif url.path == "/library/metadata/101/related":
            payload = (
                '<MediaContainer size="2">'
                '<Hub title="Similar" size="1" type="movie" more="1" key="/unbounded">'
                '<Video type="movie" ratingKey="102" title="Local" '
                'key="/library/metadata/102" librarySectionID="1"/></Hub>'
                '<Hub title="Also" size="1" type="movie" more="0">'
                '<Video type="movie" ratingKey="103" title="Other" '
                'key="/library/metadata/103" librarySectionID="1"/></Hub></MediaContainer>'
            )
        elif url.path == "/library/metadata/7":
            payload = (
                '<MediaContainer size="1"><Directory type="show" title="Test show" '
                'ratingKey="7" key="/library/metadata/7/children" leafCount="1" '
                'viewedLeafCount="1"/></MediaContainer>'
            )
        elif url.path in {"/library/metadata/7/allLeaves", "/library/metadata/71"}:
            payload = (
                '<MediaContainer size="1"><Video type="episode" ratingKey="71" '
                'key="/library/metadata/71" parentIndex="7" index="1" viewCount="1" '
                'title="Premiere"/></MediaContainer>'
            )
        elif url.path == "/library/metadata/8":
            payload = (
                '<MediaContainer size="1"><Directory type="collection" '
                'ratingKey="8" key="/library/metadata/8" title="Test" '
                'subtype="movie" childCount="60" /></MediaContainer>'
            )
        elif url.path.startswith("/library/metadata/") and url.path.rsplit("/", 1)[1].isdigit():
            rating_key = int(url.path.rsplit("/", 1)[1])
            payload = (
                '<MediaContainer size="1">'
                f'<Video type="movie" title="Movie {rating_key - 100}" '
                f'ratingKey="{rating_key}" viewCount="{int(self.played)}" key="{url.path}">'
                + "".join(f'<Role tag="Actor {n}" />' for n in range(8))
                + '</Video></MediaContainer>'
            )
        elif url.path in {"/playlists/9/items", "/library/metadata/8/children"}:
            start = int(self.headers.get("X-Plex-Container-Start", "0"))
            size = int(self.headers.get("X-Plex-Container-Size", "25"))
            if self.ignore_offset:
                start = 0
            items = [
                f'<Video type="{"episode" if self.mixed_items and n < 50 else "movie"}" '
                f'title="Movie {0 if self.duplicate_media and n < 50 else n}" '
                f'ratingKey="{100 if self.duplicate_media and n < 50 else 100+n}" '
                + (f'playlistItemID="{n+1}" ' if url.path == "/playlists/9/items" else "")
                + f'key="/library/metadata/{100 if self.duplicate_media and n < 50 else 100+n}" />'
                for n in range(start, min(start + size, 60))
            ]
            payload = (
                f'<MediaContainer size="{len(items)}" totalSize="60">'
                + "".join(items) + "</MediaContainer>"
            )
        else:
            self.send_response(404)
            self.end_headers()
            return
        raw = payload.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@contextmanager
def fixture_server():
    class Handler(FixtureHandler):
        requests_seen = []
        ignore_offset = False
        fail_requests = False
        reject_next_items_request = False
        items_request_count = 0

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield Handler, PlexServer(f"http://127.0.0.1:{server.server_port}", "fixture-token")
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_real_plexapi_playlist_fetch_uses_container_headers():
    with fixture_server() as (handler, server):
        playlist = server.playlists()[0]
        items = playlist.fetchItems(
            "/playlists/9/items",
            container_start=25,
            container_size=10,
            maxresults=10,
        )
        assert [item.title for item in items] == [f"Movie {n}" for n in range(25, 35)]
        calls = [entry for entry in handler.requests_seen if entry[0] == "/playlists/9/items"]
        assert calls
        headers = calls[-1][2]
        assert headers["X-Plex-Container-Start"] == "25"
        assert headers["X-Plex-Container-Size"] == "10"


def test_real_plexapi_rejects_http_server_failure():
    with fixture_server() as (handler, server):
        handler.fail_requests = True
        with pytest.raises(BadRequest, match="503"):
            server.playlists()


def test_real_plexapi_playlist_items_match_fixture_pagination():
    with fixture_server() as (_, server):
        playlist = server.playlists()[0]
        results = playlist.items()
        assert len(results) == 60
        assert results[0].title == "Movie 0"
        assert results[-1].title == "Movie 59"


def test_real_plexapi_recovers_after_transient_unauthorized():
    """A rejected request must not permanently poison a PlexAPI session."""
    with fixture_server() as (handler, server):
        playlist = server.playlists()[0]
        handler.reject_next_items_request = True
        with pytest.raises(Unauthorized):
            playlist.fetchItems("/playlists/9/items", container_start=0, container_size=2, maxresults=2)
        recovered = playlist.fetchItems(
            "/playlists/9/items", container_start=2, container_size=2, maxresults=2
        )
        assert [item.title for item in recovered] == ["Movie 2", "Movie 3"]
        assert handler.items_request_count == 2


def test_real_plexapi_repeated_pages_expose_ignored_offsets():
    """Exercise a broken server via real PlexAPI rather than a fake fetchItems."""
    with fixture_server() as (handler, server):
        playlist = server.playlists()[0]
        handler.ignore_offset = True
        first = playlist.fetchItems(
            "/playlists/9/items", container_start=0, container_size=3, maxresults=3
        )
        second = playlist.fetchItems(
            "/playlists/9/items", container_start=3, container_size=3, maxresults=3
        )
        assert [x.ratingKey for x in first] == [x.ratingKey for x in second]
        requests = [x for x in handler.requests_seen if x[0] == "/playlists/9/items"]
        assert requests[-2][2]["X-Plex-Container-Start"] == "0"
        assert requests[-1][2]["X-Plex-Container-Start"] == "3"


@pytest.fixture
def integration_client(monkeypatch):
    """Load the real integration helpers without requiring HA in this CI job."""
    import sys
    from pathlib import Path
    from types import ModuleType, SimpleNamespace

    component = Path(__file__).parents[1] / "custom_components" / "plex_extended"
    package = ModuleType("plex_contract")
    package.__path__ = [str(component)]
    monkeypatch.setitem(sys.modules, "plex_contract", package)
    monkeypatch.setitem(sys.modules, "homeassistant.config_entries", SimpleNamespace(ConfigEntry=object))
    monkeypatch.setitem(sys.modules, "homeassistant.core", SimpleNamespace(HomeAssistant=object))
    from plex_contract.client import PlexExtendedClient

    with fixture_server() as (handler, server):
        client = PlexExtendedClient(None, SimpleNamespace(options={}))
        client._server = server
        yield handler, client


def test_local_keys_use_metadata_and_verify_both_changes(integration_client):
    from plex_contract.user_context import _media_details_for_context
    from plex_contract.watch_state import _set_watch_state

    handler, client = integration_client
    criteria = {"rating_key": "101", "include_technical": False}
    details = _media_details_for_context(client, criteria)["result"]
    assert details["rating_key"] == "101"
    assert details["actors"] == [f"Actor {n}" for n in range(8)]
    for watched in (True, False):
        result = _set_watch_state(client, criteria, watched=watched)
        assert result["changed"] and result["watched"] is watched
        assert result["rating_key"] == "101"
    writes = [(p, q["key"]) for p, q, _ in handler.requests_seen if p.startswith("/:/")]
    assert writes == [("/:/scrobble", ["101"]), ("/:/unscrobble", ["101"])]
    assert handler.requests_seen[-1][0] == "/library/metadata/101"


def test_related_hubs_keep_original_more_without_following_links(integration_client):
    from plex_contract.related_media import _related_media

    handler, client = integration_client
    result = _related_media(client, {"rating_key": "101"})
    assert [hub["results"][0]["rating_key"] for hub in result["hubs"]] == ["102", "103"]
    assert [hub["results_truncated"] for hub in result["hubs"]] == [True, False]
    assert "/unbounded" not in [path for path, _, _ in handler.requests_seen]


def test_show_and_collection_by_key(integration_client):
    from plex_contract.library_lists import _collection_items
    from plex_contract.viewing_progress import _watch_status

    _, client = integration_client
    status = _watch_status(client, {"rating_key": "7"})
    assert status["watched_episodes"] == 1
    assert status["last_watched_episode"]["season"] == 7
    collection = _collection_items(client, {"rating_key": "8", "limit": 1})
    assert collection["results"][0]["rating_key"] == "100"
    assert collection["results_truncated"]


def test_invalid_keys_rejected_before_any_user_or_media_request(integration_client):
    from plex_contract.client import PlexExtendedError
    from plex_contract.library_lists import _collection_items
    from plex_contract.related_media import _related_media
    from plex_contract.user_context import _media_details_for_context
    from plex_contract.viewing_progress import _watch_status
    from plex_contract.watch_state import _set_watch_state

    handler, client = integration_client
    handler.requests_seen.clear()
    for key in ("/audit-marker", "-2", "0", "1.5", "+1", " 12", "１２", "", None, True, "9" * 5000):
        criteria = {"rating_key": key, "user_id": 7}
        for action in (_media_details_for_context, _related_media, _watch_status, _collection_items):
            with pytest.raises(PlexExtendedError, match="rating_key"):
                action(client, criteria)
        for watched in (True, False):
            with pytest.raises(PlexExtendedError, match="rating_key"):
                _set_watch_state(client, criteria, watched=watched)
    assert handler.requests_seen == []


def test_history_and_media_numbering(integration_client):
    from xml.etree.ElementTree import fromstring

    from plexapi.audio import Track
    from plexapi.video import MovieHistory, Season

    _, client = integration_client
    server = client._require_server()
    deleted = MovieHistory(server, fromstring(
        '<Video type="movie" viewedAt="1700000000" historyKey="/status/sessions/history/1"/>'
    ))
    row = client._serialize_history(deleted)
    assert row["event"] == "viewed" and row["viewed_at"]
    assert {"rating_key", "watched", "view_count"}.isdisjoint(row)
    season = Season(server, fromstring('<Directory type="season" index="7" parentIndex="1"/>'))
    track = Track(server, fromstring('<Track type="track" parentIndex="2" index="4"/>'))
    assert client._serialize_item(season)["season"] == 7
    row = client._serialize_item(track)
    assert (row["disc"], row["track"]) == (2, 4)
    assert "season" not in row


def test_partial_results_and_episode_progress_do_not_fetch_details(integration_client):
    from plex_contract.viewing_progress import _watch_status

    handler, client = integration_client
    rows = client._server.playlists()[0].fetchItems("/playlists/9/items", maxresults=10)
    handler.requests_seen.clear()
    assert len([client._serialize_item(row) for row in rows]) == 10
    assert not handler.requests_seen
    status = _watch_status(client, {"rating_key": "7"})
    assert status["show"]["episode_count"] == 1
    assert [path for path, _, _ in handler.requests_seen] == [
        "/library/metadata/7", "/library/metadata/7/allLeaves",
    ]


def test_sparse_xml_filters_use_fixed_pages_and_preserve_order(integration_client, monkeypatch):
    from xml.etree.ElementTree import fromstring
    from plexapi.library import MovieSection
    from plex_contract.library_query import _search_page_matches

    _, client = integration_client
    section = MovieSection(client._server, fromstring('<Directory type="movie" key="1"/>'))
    offsets = []

    def query(key, headers):
        assert key.startswith("/library/sections/1/all?")
        assert headers["X-Plex-Container-Size"] == "100"
        start = int(headers["X-Plex-Container-Start"])
        offsets.append(start)
        rows = "".join(
            f'<Video type="movie" ratingKey="{n}" rating="{9 if n % 250 == 0 else 1}" '
            f'duration="600000"><Media videoCodec="hevc"/></Video>'
            for n in range(start, start + 100)
        )
        return fromstring(f'<MediaContainer offset="{start}" totalSize="2000">{rows}</MediaContainer>')

    monkeypatch.setattr(client._server, "query", query)
    filters = {"rating__gte": 8, "duration__gte": 600000, "media__videoCodec__in": ["hevc"]}
    rows = _search_page_matches(section, 11, filters, libtype="movie")
    assert [row.ratingKey for row in rows] == list(range(0, 2000, 250))
    assert offsets == list(range(0, 2000, 100))
    offsets.clear()
    assert len(_search_page_matches(section, 2, filters, libtype="movie")) == 2
    assert offsets == [0, 100, 200]


def test_section_discovery_refresh_and_expiry(integration_client, monkeypatch):
    from xml.etree.ElementTree import fromstring
    from plex_contract import client as module

    _, client = integration_client
    clock = [0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    rows = ['<Directory type="movie" key="1" title="Movies"/>']

    def query(key):
        if key == "/library/sections":
            return fromstring("<MediaContainer>" + "".join(rows) + "</MediaContainer>")
        return fromstring("<MediaContainer/>")

    monkeypatch.setattr(client._server, "query", query)
    assert client._list_libraries()["count"] == 1
    rows.append('<Directory type="show" key="2" title="TV"/>')
    assert client._list_libraries()["count"] == 2
    rows.pop()
    clock[0] += 301
    assert len(client._sections(client._server)) == 1


def test_unwatched_show_request_count_is_independent_of_episode_count(integration_client, monkeypatch):
    from xml.etree.ElementTree import fromstring
    from plex_contract.viewing_progress import _watch_status

    _, client = integration_client
    paths = []

    def query(key, **kwargs):
        path = urlsplit(key).path
        paths.append(path)
        if path == "/library/metadata/7/allLeaves":
            rows = "".join(
                f'<Video type="episode" ratingKey="{n}" title="Episode {n}" '
                f'key="/library/metadata/{n}" index="{n}" parentIndex="1" />'
                for n in range(101, 201)
            )
            return fromstring(f'<MediaContainer size="100">{rows}</MediaContainer>')
        assert path == "/library/metadata/7"
        return fromstring(
            '<MediaContainer size="1"><Directory type="show" title="Series" ratingKey="7" '
            'key="/library/metadata/7/children" leafCount="100" viewedLeafCount="0"/>'
            '</MediaContainer>'
        )

    monkeypatch.setattr(client._server, "query", query)
    result = _watch_status(client, {"rating_key": "7"})
    assert result["unwatched_episodes"] == 100
    assert paths == ["/library/metadata/7", "/library/metadata/7/allLeaves", "/library/metadata/7"]


@pytest.mark.parametrize("kind", ["show", "season"])
def test_verify_every_child_after_cascading_write(integration_client, monkeypatch, kind):
    from xml.etree.ElementTree import fromstring
    from plex_contract.client import PlexExtendedError
    from plex_contract.watch_state import _set_watch_state

    _, client = integration_client
    counts = ['leafCount="5" viewedLeafCount="2"']
    writes = []

    def query(key, **kwargs):
        if key.startswith("/:/"):
            writes.append(key)
            return fromstring('<MediaContainer size="0"/>')
        assert urlsplit(key).path == "/library/metadata/7"
        return fromstring(
            f'<MediaContainer size="1"><Directory type="{kind}" title="Series" ratingKey="7" '
            f'key="/library/metadata/7/children" {counts[0]}/></MediaContainer>'
        )

    monkeypatch.setattr(client._server, "query", query)
    criteria = {"rating_key": "7"}
    # A server ignoring the unwatch request still reports isPlayed=False.
    with pytest.raises(PlexExtendedError, match="confirm|verifiable"):
        _set_watch_state(client, criteria, watched=False)
    assert writes == ["/:/unscrobble"]
    for raw in ("", 'leafCount="0" viewedLeafCount="0"'):
        counts[0] = raw
        row = client._media_details("7", False)["result"]
        assert "watched" not in row
        with pytest.raises(PlexExtendedError, match="confirm|verifiable"):
            _set_watch_state(client, criteria, watched=True)
    for seen in (0, 5):
        counts[0] = f'leafCount="5" viewedLeafCount="{seen}"'
        result = _set_watch_state(client, criteria, watched=bool(seen))
        assert result["watched"] is bool(seen)


def test_switched_session_must_have_distinct_credentials(integration_client, monkeypatch):
    from types import SimpleNamespace
    from plex_contract.client import PlexExtendedError
    from plex_contract.user_context import resolve_user_context

    _, client = integration_client
    base = client._require_server()
    monkeypatch.setattr(base, "systemAccounts", lambda: [SimpleNamespace(id=7, name="Guest")])
    switched = PlexServer(base._baseurl, "fixture-token")
    monkeypatch.setattr(base, "switchUser", lambda name: switched)
    for token in ("fixture-token", None):
        switched._token = token
        with pytest.raises(PlexExtendedError, match="distinct household session"):
            resolve_user_context(client, user_id="7")
        assert not client._plex_extended_user_servers
    switched._token = "household-token"
    switched.machineIdentifier = "different"
    with pytest.raises(PlexExtendedError, match="distinct household session"):
        resolve_user_context(client, user_id="7")
    assert not client._plex_extended_user_servers
