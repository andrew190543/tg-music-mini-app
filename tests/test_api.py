import asyncio
import hashlib
import hmac
import io
import itertools
import json
import re
import threading
import time
import zipfile
from urllib.parse import quote

import httpx
import pytest
from aiogram.exceptions import TelegramRetryAfter
from fastapi.testclient import TestClient

import backend.api as api_module
from backend.api import create_app
from backend.audio_service import AudioServiceError

AUTH_BOT_TOKEN = "7000000000:AAExampleTokenForTests"


def _enable_telegram_auth(monkeypatch):
    monkeypatch.setattr(api_module, "get_bot_token", lambda: AUTH_BOT_TOKEN)
    monkeypatch.setattr(api_module, "get_auth_mode", lambda: "auto")


@pytest.fixture(autouse=True)
def isolate_chart_warmup(monkeypatch):
    """Keep startup chart workers out of other tests' mocked YT Music calls."""
    async def empty_chart(limit: int):
        return []

    monkeypatch.setattr(api_module, "get_trending_tracks", empty_chart)


def _signed_init_data(user_id: int, bot_token: str = AUTH_BOT_TOKEN) -> str:
    """Build a valid signed initData string for the given user."""
    pairs = [
        ("auth_date", str(int(time.time()))),
        ("user", json.dumps({"id": user_id}, separators=(", ", ": "))),
    ]
    check_string = "\n".join(sorted(f"{k}={v}" for k, v in pairs))
    secret = hmac.new(
        b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256
    ).digest()
    computed = hmac.new(
        secret, check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    encoded = "&".join(
        f"{key}={quote(value, safe='')}" for key, value in pairs
    )
    return f"{encoded}&hash={computed}"


def test_health_frontend_cors_and_root_redirect(tmp_path):
    database_path = tmp_path / "api.db"
    app = create_app(db_path=database_path)

    with TestClient(app) as client:
        response = client.get("/api/health")
        assert response.status_code == 200
        assert response.json() == {
            "status": "ok",
            "service": "tg-music",
            "version": "0.1.0",
            "database": "ok",
        }

        root_health = client.get("/health")
        assert root_health.status_code == 200
        assert root_health.json() == {"status": "ok"}

        index = client.get("/app/")
        assert index.status_code == 200
        assert "<title>Музыка</title>" in index.text
        assert re.search(r'\./assets/[0-9a-f]{16}/app\.js"', index.text)
        assert 'id="library-list"' in index.text
        assert 'id="player-bar" hidden' in index.text
        assert "Neon Skyline" not in index.text
        assert "Aurora Wave" not in index.text

        script = client.get("/app/app.js")
        assert script.status_code == 200
        assert "/api/stream?track_id=" in script.text
        assert "/api/search" in script.text
        assert "/api/trending" in script.text
        assert "/api/favorites" in script.text
        assert "initDataUnsafe" in script.text
        assert "123456" in script.text
        assert "demo-" not in script.text
        assert "FALLBACK_TRACKS" not in script.text
        assert "jfKfPfyJRdk" not in script.text
        assert "showCatalogSpinner" in script.text

        styles = client.get("/app/style.css")
        assert styles.status_code == 200
        assert "--tg-bg" in styles.text

        root = client.get("/", follow_redirects=False)
        assert root.status_code in (302, 307, 308)
        assert root.headers["location"] == "/app/"

        favicon = client.get("/favicon.ico")
        assert favicon.status_code == 200
        assert "svg" in favicon.headers["content-type"]

        cors = client.get(
            "/api/health", headers={"Origin": "https://example.com"}
        )
        assert "access-control-allow-origin" not in cors.headers
        preflight = client.options(
            "/api/favorites",
            headers={
                "Origin": "https://example.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
        assert "access-control-allow-origin" not in preflight.headers
        same_origin = client.get(
            "/api/health", headers={"Origin": str(client.base_url).rstrip("/")}
        )
        assert same_origin.status_code == 200

    assert database_path.is_file()


def test_trending_endpoint_returns_cached_tracks(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    calls = {}

    async def fake_trending(limit=20):
        calls["limit"] = limit
        return [
            {
                "track_id": "trend1",
                "title": "Trending Song",
                "artist": "Trend Artist",
                "duration": 210,
                "thumbnail": "https://img/trend.jpg",
            }
        ]

    monkeypatch.setattr(api_module, "get_trending_tracks", fake_trending)

    with TestClient(app) as client:
        response = client.get("/api/trending")
        assert response.status_code == 200
        assert response.json() == [
            {
                "track_id": "trend1",
                "title": "Trending Song",
                "artist": "Trend Artist",
                "duration": 210,
                "thumbnail": "https://img/trend.jpg",
            }
        ]
        assert calls["limit"] == 20

        limited = client.get("/api/trending", params={"limit": 5})
        assert limited.status_code == 200
        assert calls["limit"] == 5

        assert client.get("/api/trending", params={"limit": 0}).status_code == 422
        assert (
            client.get("/api/trending", params={"limit": 51}).status_code
            == 422
        )


def test_trending_endpoint_propagates_service_results(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")

    async def empty_trending(limit=20):
        return []

    monkeypatch.setattr(api_module, "get_trending_tracks", empty_trending)

    with TestClient(app) as client:
        response = client.get("/api/trending")
        assert response.status_code == 200
        assert response.json() == []


@pytest.mark.parametrize("mode,host,url", [
    ("auto", "127.0.0.1", ""),
    ("off", "0.0.0.0", ""),
    ("off", "127.0.0.1", "https://music.example.org"),
])
def test_missing_token_preserves_guest_search_only(tmp_path, monkeypatch, mode, host, url):
    monkeypatch.setattr(api_module, "get_auth_mode", lambda: mode)
    monkeypatch.setattr(api_module, "get_host", lambda: host)
    monkeypatch.setattr(api_module, "get_webapp_url", lambda: url)

    async def fake_search(query, limit):
        return [{"track_id": "abc", "title": query}]

    monkeypatch.setattr(api_module, "search_tracks", fake_search)
    headers = {"Authorization": f"tma {_signed_init_data(42)}"}
    with TestClient(create_app(db_path=tmp_path / "test.db")) as client:
        monkeypatch.setattr(api_module, "get_bot_token", lambda: AUTH_BOT_TOKEN)
        assert client.get("/api/favorites", headers=headers).status_code == 200
        monkeypatch.setattr(api_module, "get_bot_token", lambda: "")
        # A partial config reload must not turn a public process into a local one.
        monkeypatch.setattr(api_module, "get_host", lambda: "127.0.0.1")
        monkeypatch.setattr(api_module, "get_webapp_url", lambda: "")
        assert 'name="telegram-auth-required"' in client.get("/app/").text
        assert client.get("/api/favorites?user_id=42").status_code == 503
        song = {"user_id": 42, "track_id": "abc123", "title": "Song"}
        assert client.post("/api/favorites", json=song).status_code == 503
        assert client.get("/api/search?q=Song&user_id=42").json()[0]["title"] == "Song"
        monkeypatch.setattr(api_module, "get_bot_token", lambda: AUTH_BOT_TOKEN)
        assert client.get("/api/search-history", headers=headers).json() == []
        assert client.get("/api/favorites", headers=headers).json() == []


def test_public_entrypoint_does_not_expose_files_or_fallback_favorites(tmp_path, monkeypatch):
    _enable_telegram_auth(monkeypatch)
    with TestClient(create_app(db_path=tmp_path / "test.db")) as client:
        for path in ("/.env", "/.git/config", "/app/.env", "/config.json"):
            assert client.get(path).status_code == 404
        assert client.post("/api/graphql").status_code == 404
        assert client.options("/").status_code == 405
        assert "Disallow: /" in client.get("/robots.txt").text
        index = client.get("/")
        assert index.status_code == 200 and index.url.path == "/app/"
        assert 'name="telegram-auth-required"' in index.text
        assert AUTH_BOT_TOKEN not in index.text
        assert client.get("/api/favorites?user_id=123456").status_code == 401
        headers = {"Authorization": f"tma {_signed_init_data(12)}"}
        assert client.get("/api/favorites", headers=headers).status_code == 200
        monkeypatch.setattr(api_module, "get_auth_mode", lambda: "off")
        assert 'name="telegram-auth-required"' not in client.get("/app/").text
        assert client.get("/api/favorites?user_id=123456").status_code == 200


def test_import_matches_versions_without_writing_history_or_favorites(tmp_path, monkeypatch):
    from backend import audio_service

    original = dict(track_id="abcdefghi12", title="Song", artist="Band", duration=210)
    remix = dict(original, track_id="abcdefghi34", title="Song (Remix)")
    other = dict(original, track_id="abcdefghi56", artist="Other")
    queries = []

    async def lookup(query, limit):
        queries.append(query)
        if query == "Failed lookup":
            raise AudioServiceError("offline")
        if query == "Solo Song":
            return [other]
        if query == "Band Song":
            return [remix, other, original]
        return []

    monkeypatch.setattr(audio_service, "search_tracks", lookup)
    songs = [
        {"artist": "Band", "title": "Song"},
        {"artist": "Band", "title": "Song", "duration": 120},
        {"artist": "Solo", "title": "Song"},
        {"artist": "Failed", "title": "lookup"},
        {"artist": "Missing", "title": "song"},
        {"title": "https://example.test/"},
        {"video_id": "Wxyz1234567", "artist": "Band", "title": "Song"},
    ]
    with TestClient(create_app(db_path=tmp_path / "import.db")) as client:
        result = client.post("/api/favorites/import/preview", json={"user_id": 8, "songs": songs})
        assert result.status_code == 200
        rows = result.json()
        assert [r["status"] for r in rows] == [
            "match", "review", "review", "error", "missing", "missing", "match",
        ]
        assert rows[0]["track"]["track_id"] == original["track_id"]
        assert rows[-1]["track"]["track_id"] == songs[-1]["video_id"]
        assert len(queries) == 5 and not any("://" in q for q in queries)
        assert client.get("/api/search-history?user_id=8").json() == []
        assert client.get("/api/favorites?user_id=8").json() == []


def test_import_matches_takeout_by_video_id_and_leaves_remixes_unchecked(tmp_path, monkeypatch):
    from backend import audio_service

    calls = []

    def metadata(method, video_id):
        calls.append((method, video_id))
        return {"videoDetails": {
            "videoId": video_id, "author": "Singer - Topic", "title": "Original",
            "lengthSeconds": "215",
        }}

    async def lookup(query, limit):
        return [dict(track_id="abcdefghi12", title="Original (Remix)", artist="Singer")]

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", metadata)
    monkeypatch.setattr(audio_service, "search_tracks", lookup)
    with TestClient(create_app(db_path=tmp_path / "import.db")) as client:
        url = "/api/favorites/import/preview"
        full = [{"title": f"Song {i}", "artist": "Band", "video_id": f"id{i:09d}"} for i in range(100)]
        result = client.post(url, json={"user_id": 1, "songs": full})
        assert [row["track"]["track_id"] for row in result.json()] == [s["video_id"] for s in full]
        assert calls == []
        rows = client.post(url, json={"user_id": 1, "songs": [
            {"video_id": "abc12345_-Z"}, {"artist": "Singer", "title": "Original"},
        ]}).json()
        assert calls == [("get_song", "abc12345_-Z")]
        assert rows[0]["track"]["artist"] == "Singer"
        assert rows[0]["track"]["duration"] == 215
        assert rows[1]["status"] == "review"


def test_import_requires_signed_user_and_never_overwrites_existing_favorites(tmp_path, monkeypatch):
    _enable_telegram_auth(monkeypatch)
    headers = {"Authorization": f"tma {_signed_init_data(12)}"}
    other = {"Authorization": f"tma {_signed_init_data(42)}"}
    tracks = [{"track_id": f"abcdefghij{i}", "title": f"Song {i}"} for i in range(3)]
    with TestClient(create_app(db_path=tmp_path / "import.db")) as client:
        save = "/api/favorites/import"
        payload = {"user_id": 42, "tracks": tracks}
        assert client.post(save, json=payload).status_code == 401
        assert client.post(save + "/preview", json={"user_id": 42, "songs": tracks}).status_code == 401
        assert client.post(save, json=payload, headers=headers).json() == {"added": 3, "existing": 0}
        tracks[0]["title"] = "Should not replace"
        assert client.post(save, json=payload, headers=headers).json() == {"added": 0, "existing": 3}
        assert client.get("/api/favorites", headers=other).json() == []
        saved = client.get("/api/favorites", headers=headers).json()
        assert [t["title"] for t in saved] == ["Song 0", "Song 1", "Song 2"]
        payload["tracks"] = [dict(tracks[0], track_id="https://example.test/")]
        assert client.post(save, json=payload, headers=headers).status_code == 422
        assert client.post(save + "/preview", headers=headers, json={"songs": tracks * 3}).status_code == 422


def test_frontend_revisions_follow_live_edits(tmp_path):
    index = tmp_path / "index.html"
    index.write_text(
        '<link href="./style.css"><script src="./listening.js"></script><script src="./import.js"></script><script src="./app.js"></script>', encoding="utf-8"
    )
    (tmp_path / "style.css").write_text("body {}", encoding="utf-8")
    (tmp_path / "listening.js").write_text("track()", encoding="utf-8")
    (tmp_path / "import.js").write_text("importSongs()", encoding="utf-8")
    (tmp_path / "app.js").write_text("start()", encoding="utf-8")
    app = create_app(db_path=tmp_path / "api.db", frontend_dir=tmp_path)
    with TestClient(app) as client:
        previous = None
        for edit in (None, "style.css", "listening.js", "import.js", "app.js", "index.html"):
            if edit:
                with (tmp_path / edit).open("a", encoding="utf-8") as file:
                    file.write(" ")
            page = client.get("/app/?v=old")
            assert page.headers["cache-control"] == "no-store"
            assert page.text == client.get("/app/index.html").text
            paths = re.findall(r'\./assets/([0-9a-f]{16})/(style\.css|listening\.js|import\.js|app\.js)', page.text)
            assert [name for _, name in paths] == ["style.css", "listening.js", "import.js", "app.js"]
            revision = paths[0][0]
            assert all(key == revision for key, _ in paths) and revision != previous
            previous = revision
            for _, name in paths:
                asset = client.get(f"/app/assets/{revision}/{name}")
                assert asset.content == (tmp_path / name).read_bytes()
                assert asset.headers["cache-control"] == "no-cache"
                assert client.get(f"/app/{name}?v=11").content == asset.content


def test_missing_frontend_is_reported(tmp_path):
    with pytest.raises(RuntimeError, match="index.html"):
        create_app(db_path=tmp_path / "api.db", frontend_dir=tmp_path)


def test_search_endpoint_validates_and_normalizes(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    calls = {}

    async def fake_search(query, limit=15):
        calls["query"] = query
        calls["limit"] = limit
        return [
            {
                "track_id": "abc",
                "title": "Song",
                "artist": "Artist",
                "duration": 100,
                "thumbnail": "https://img/cover.jpg",
            }
        ]

    monkeypatch.setattr(api_module, "search_tracks", fake_search)

    with TestClient(app) as client:
        response = client.get(
            "/api/search", params={"q": "  Daft   Punk  ", "limit": 5}
        )
        assert response.status_code == 200
        assert response.json() == [
            {
                "track_id": "abc",
                "title": "Song",
                "artist": "Artist",
                "duration": 100,
                "thumbnail": "https://img/cover.jpg",
            }
        ]
        assert calls == {"query": "Daft Punk", "limit": 5}

        assert client.get("/api/search").status_code == 422
        assert client.get("/api/search", params={"q": ""}).status_code == 422
        assert (
            client.get("/api/search", params={"q": "   "}).status_code == 422
        )
        assert (
            client.get("/api/search", params={"q": "x", "limit": 0}).status_code
            == 422
        )
        assert (
            client.get("/api/search", params={"q": "x", "limit": 51}).status_code
            == 422
        )


def test_search_endpoint_maps_service_errors_to_502(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")

    async def failing_search(query, limit=15):
        raise AudioServiceError("search failed")

    monkeypatch.setattr(api_module, "search_tracks", failing_search)

    with TestClient(app) as client:
        response = client.get("/api/search", params={"q": "x"})
        assert response.status_code == 502
        assert "search failed" in response.json()["detail"]


def test_stream_endpoint_serves_cached_file_with_range(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    captured = {}
    audio_file = tmp_path / "cached.m4a"
    audio_file.write_bytes(b"0123456789" * 10)

    async def fake_cached(track_id):
        captured["track_id"] = track_id
        return audio_file

    monkeypatch.setattr(api_module, "get_cached_audio_file", fake_cached)

    with TestClient(app) as client:
        ranged = client.get(
            "/api/stream/abc123", headers={"Range": "bytes=0-9"}
        )

        assert ranged.status_code == 206
        assert ranged.content == b"0123456789"
        assert ranged.headers["content-range"] == "bytes 0-9/100"
        assert ranged.headers["content-length"] == "10"
        assert ranged.headers["accept-ranges"] == "bytes"
        assert ranged.headers["content-type"] == "audio/mp4"
        assert captured == {"track_id": "abc123"}

        full = client.get("/api/stream/abc123")
        assert full.status_code == 200
        assert full.content == b"0123456789" * 10
        assert full.headers["content-length"] == "100"

        suffix = client.get("/api/stream/abc123", headers={"Range": "bytes=-10"})
        assert suffix.status_code == 206
        assert suffix.content == b"0123456789"
        assert suffix.headers["content-range"] == "bytes 90-99/100"


def test_stream_and_download_report_youtube_age_restriction(tmp_path, monkeypatch):
    from backend import audio_service

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    calls = []

    def restricted(url, params):
        calls.append(url)
        return {"availability": "needs_auth", "age_limit": 18, "formats": []}

    monkeypatch.setattr(audio_service, "_audio_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(audio_service, "_ydl_extract_info", restricted)
    monkeypatch.setattr(audio_service, "_effective_ytdlp_proxy_sync", lambda: "")
    monkeypatch.setattr(audio_service, "_stream_access_cache", audio_service._TTLLRUCache(8, 60))
    with TestClient(create_app(db_path=tmp_path / "api.db")) as client:
        for path in (
            "/api/stream?track_id=riNM2-vEPGU",
            "/api/stream?track_id=riNM2-vEPGU&compat=mp3",
            "/api/stream/riNM2-vEPGU",
            "/api/download?track_id=riNM2-vEPGU",
        ):
            response = client.get(path)
            assert response.status_code == 403
            assert response.headers["x-track-restriction"] == "age"
            assert response.headers["cache-control"] == "no-store"
            assert "подтверждения возраста" in response.json()["detail"]
    assert len(calls) == 1
    assert not list(cache_dir.iterdir())


def test_stream_endpoint_maps_errors_and_unsatisfiable_range(
    tmp_path, monkeypatch
):
    app = create_app(db_path=tmp_path / "api.db")

    async def failing_cache(track_id):
        raise AudioServiceError("no stream")

    monkeypatch.setattr(api_module, "get_cached_audio_file", failing_cache)

    with TestClient(app) as client:
        assert client.get("/api/stream/abc").status_code == 502

    audio_file = tmp_path / "cached.m4a"
    audio_file.write_bytes(b"0123456789" * 10)

    async def cached(track_id):
        return audio_file

    monkeypatch.setattr(api_module, "get_cached_audio_file", cached)

    with TestClient(app) as client:
        response = client.get(
            "/api/stream/abc", headers={"Range": "bytes=999-"}
        )
        assert response.status_code == 416


def test_favorites_crud_and_user_isolation(tmp_path):
    app = create_app(db_path=tmp_path / "api.db")
    payload = {
        "user_id": 42,
        "track_id": "abc123",
        "title": "Song A",
        "artist": "Artist A",
        "duration": 180,
        "thumbnail": "https://img/a.jpg",
    }

    with TestClient(app) as client:
        created = client.post("/api/favorites", json=payload)
        assert created.status_code == 200
        body = created.json()
        assert body["added"] is True
        assert (
            body["track"]["url"]
            == "https://www.youtube.com/watch?v=abc123"
        )

        duplicate = client.post("/api/favorites", json=payload)
        assert duplicate.status_code == 200
        assert duplicate.json()["added"] is False

        favorites = client.get("/api/favorites", params={"user_id": 42})
        assert favorites.status_code == 200
        tracks = favorites.json()
        assert len(tracks) == 1
        assert tracks[0]["track_id"] == "abc123"
        assert tracks[0]["title"] == "Song A"
        assert tracks[0]["duration"] == 180

        assert (
            client.get("/api/favorites", params={"user_id": 99}).json() == []
        )

        removed = client.delete(
            "/api/favorites", params={"track_id": "abc123", "user_id": 42}
        )
        assert removed.status_code == 200
        assert removed.json() == {"removed": True}

        again = client.delete(
            "/api/favorites", params={"track_id": "abc123", "user_id": 42}
        )
        assert again.json() == {"removed": False}
        assert (
            client.get("/api/favorites", params={"user_id": 42}).json() == []
        )


def test_favorites_validation_and_custom_url(tmp_path):
    app = create_app(db_path=tmp_path / "api.db")

    with TestClient(app) as client:
        assert client.get("/api/favorites").status_code == 422
        assert (
            client.get("/api/favorites", params={"user_id": 0}).status_code
            == 422
        )

        bad_user = client.post(
            "/api/favorites",
            json={"user_id": 0, "track_id": "x", "title": "T"},
        )
        assert bad_user.status_code == 422

        bad_title = client.post(
            "/api/favorites",
            json={"user_id": 1, "track_id": "x", "title": ""},
        )
        assert bad_title.status_code == 422

        custom_url = client.post(
            "/api/favorites",
            json={
                "user_id": 1,
                "track_id": "x",
                "title": "T",
                "url": "https://example.com/track",
            },
        )
        assert custom_url.status_code == 200
        assert (
            custom_url.json()["track"]["url"]
            == "https://example.com/track"
        )

        assert (
            client.delete(
                "/api/favorites", params={"track_id": "x", "user_id": 0}
            ).status_code
            == 422
        )


def test_favorites_require_signed_init_data_when_token_configured(tmp_path, monkeypatch):
    """With BOT_TOKEN set, the explicit user_id must never be trusted."""
    app = create_app(db_path=tmp_path / "api.db")
    _enable_telegram_auth(monkeypatch)

    with TestClient(app) as client:
        # A request without initData is rejected even with a valid user_id.
        assert (
            client.get("/api/favorites", params={"user_id": 42}).status_code
            == 401
        )
        # A tampered payload is rejected too.
        tampered = _signed_init_data(42).replace(
            quote('{"id": 42}', safe=""), quote('{"id": 99}', safe="")
        )
        assert tampered != _signed_init_data(42)
        assert (
            client.get(
                "/api/favorites",
                headers={"Authorization": f"tma {tampered}"},
            ).status_code
            == 401
        )

        # A valid signature authorizes the request; the user comes from the
        # signed payload (no explicit user_id needed anywhere).
        auth = {"Authorization": f"tma {_signed_init_data(42)}"}
        added = client.post(
            "/api/favorites",
            headers=auth,
            json={"track_id": "abc123", "title": "Song", "duration": 180},
        )
        assert added.status_code == 200

        favorites = client.get("/api/favorites", headers=auth)
        assert favorites.status_code == 200
        assert [track["track_id"] for track in favorites.json()] == ["abc123"]

        # Another signed user must not see user 42's tracks.
        other = client.get(
            "/api/favorites",
            headers={"Authorization": f"tma {_signed_init_data(99)}"},
        )
        assert other.status_code == 200
        assert other.json() == []

        removed = client.delete(
            "/api/favorites", params={"track_id": "abc123"}, headers=auth
        )
        assert removed.status_code == 200
        assert removed.json() == {"removed": True}


def test_favorites_auth_mode_off_accepts_explicit_user_id(tmp_path, monkeypatch):
    """AUTH_MODE=off keeps the fallback even with a configured token."""
    app = create_app(db_path=tmp_path / "api.db")
    monkeypatch.setattr(api_module, "get_bot_token", lambda: AUTH_BOT_TOKEN)
    monkeypatch.setattr(api_module, "get_auth_mode", lambda: "off")

    with TestClient(app) as client:
        added = client.post(
            "/api/favorites",
            json={"user_id": 42, "track_id": "abc123", "title": "Song"},
        )
        assert added.status_code == 200

        favorites = client.get("/api/favorites", params={"user_id": 42})
        assert favorites.status_code == 200
        assert [track["track_id"] for track in favorites.json()] == ["abc123"]


def test_search_history_recorded_on_search(tmp_path, monkeypatch):
    """Successful searches with an identified user end up in the history."""
    app = create_app(db_path=tmp_path / "api.db")

    async def fake_search(query, limit=15):
        return [
            {
                "track_id": "abc",
                "title": "Song",
                "artist": "Artist",
                "duration": 100,
                "thumbnail": "https://img/cover.jpg",
            }
        ]

    monkeypatch.setattr(api_module, "search_tracks", fake_search)

    with TestClient(app) as client:
        # Without an identified user nothing is stored...
        assert (
            client.get("/api/search", params={"q": "anonymous"}).status_code
            == 200
        )
        assert client.get("/api/search-history").status_code == 422

        history = client.get(
            "/api/search-history", params={"user_id": 42}
        )
        assert history.status_code == 200
        assert history.json() == []

        # ...but an identified search is remembered.
        assert (
            client.get(
                "/api/search", params={"q": "  Daft    Punk  ", "user_id": 42}
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/search", params={"q": "Daft Punk", "user_id": 42}
            ).status_code
            == 200
        )

        history = client.get(
            "/api/search-history", params={"user_id": 42, "limit": 10}
        )
        assert history.status_code == 200
        queries = [item["query"] for item in history.json()]
        # The immediately repeated identical query is deduplicated.
        assert queries == ["Daft Punk"]
        assert all(item["searched_at"] for item in history.json())

        # Failed searches (service error) are not recorded.
        async def failing_search(query, limit=15):
            raise AudioServiceError("boom")

        monkeypatch.setattr(api_module, "search_tracks", failing_search)
        client.get("/api/search", params={"q": "failing", "user_id": 42})

        history = client.get(
            "/api/search-history", params={"user_id": 42, "limit": 10}
        )
        assert [item["query"] for item in history.json()] == ["Daft Punk"]


def test_search_history_user_scoped_and_deletion(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")

    async def fake_search(query, limit=15):
        return [{"track_id": f"id-{query}", "title": query, "artist": "A", "duration": 180}]

    monkeypatch.setattr(api_module, "search_tracks", fake_search)

    with TestClient(app) as client:
        for user in (42, 99):
            for query in ("alpha", "beta"):
                client.get(
                    "/api/search",
                    params={"q": query, "user_id": user},
                )

        first = client.get("/api/search-history", params={"user_id": 42})
        assert first.status_code == 200
        assert [item["query"] for item in first.json()] == ["beta", "alpha"]

        for query in ("a", "b", "c", "d", "e"):
            client.get("/api/search", params={"q": query, "user_id": 7})
        for params in ({"user_id": 7}, {"user_id": 7, "limit": 10}):
            recent = client.get("/api/search-history", params=params)
            assert [item["query"] for item in recent.json()] == ["e", "d", "c", "b"]

        # History is strictly per user.
        second = client.get("/api/search-history", params={"user_id": 99})
        assert [item["query"] for item in second.json()] == ["beta", "alpha"]

        # Delete one query only.
        one = client.delete(
            "/api/search-history", params={"user_id": 42, "query": "alpha"}
        )
        assert one.status_code == 200
        assert one.json() == {"deleted": 1}
        assert [
            item["query"]
            for item in client.get(
                "/api/search-history", params={"user_id": 42}
            ).json()
        ] == ["beta"]
        # The other user's history is untouched.
        assert len(
            client.get("/api/search-history", params={"user_id": 99}).json()
        ) == 2

        # Without a query the whole history goes away.
        everything = client.delete("/api/search-history", params={"user_id": 42})
        assert everything.status_code == 200
        assert everything.json() == {"deleted": 1}
        assert (
            client.get("/api/search-history", params={"user_id": 42}).json()
            == []
        )


def test_playlists_crud_and_user_isolation(tmp_path):
    app = create_app(db_path=tmp_path / "api.db")
    track_a = {
        "user_id": 42, "track_id": "yt:a", "title": "Song A", "artist": "A",
        "thumbnail": "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg",
    }
    track_b = {"user_id": 42, "track_id": "yt:b", "title": "Song B"}

    with TestClient(app) as client:
        created = client.post(
            "/api/playlists", json={"user_id": 42, "title": "  My   Mix  "}
        )
        assert created.status_code == 200
        playlist = created.json()
        assert playlist["title"] == "My Mix"
        assert playlist["user_id"] == 42
        assert playlist["track_count"] == 0
        playlist_id = playlist["id"]

        # Empty title is rejected.
        assert (
            client.post(
                "/api/playlists", json={"user_id": 42, "title": "   "}
            ).status_code
            == 422
        )

        added = client.post(
            f"/api/playlists/{playlist_id}/tracks", json=track_a
        )
        assert added.status_code == 200
        assert added.json()["added"] is True

        duplicate = client.post(
            f"/api/playlists/{playlist_id}/tracks", json=track_a
        )
        assert duplicate.status_code == 200
        assert duplicate.json()["added"] is False

        client.post(f"/api/playlists/{playlist_id}/tracks", json=track_b)

        listing = client.get("/api/playlists", params={"user_id": 42})
        assert listing.status_code == 200
        assert len(listing.json()) == 1
        assert listing.json()[0]["track_count"] == 2
        assert listing.json()[0]["covers"] == [track_a["thumbnail"], ""]

        tracks = client.get(
            f"/api/playlists/{playlist_id}/tracks", params={"user_id": 42}
        )
        assert tracks.status_code == 200
        assert [track["track_id"] for track in tracks.json()] == ["yt:a", "yt:b"]

        # Another user sees nothing and cannot touch user 42's playlist.
        assert (
            client.get("/api/playlists", params={"user_id": 99}).json() == []
        )
        assert (
            client.get(
                f"/api/playlists/{playlist_id}/tracks",
                params={"user_id": 99},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/playlists/{playlist_id}/tracks",
                json={**track_a, "user_id": 99},
            ).status_code
            == 404
        )
        assert (
            client.delete(
                f"/api/playlists/{playlist_id}/tracks",
                params={"track_id": "yt:a", "user_id": 99},
            ).status_code
            == 404
        )
        assert (
            client.delete(
                f"/api/playlists/{playlist_id}", params={"user_id": 99}
            ).status_code
            == 404
        )

        removed = client.delete(
            f"/api/playlists/{playlist_id}/tracks",
            params={"track_id": "yt:a", "user_id": 42},
        )
        assert removed.status_code == 200
        assert removed.json() == {"removed": True}
        assert (
            client.delete(
                f"/api/playlists/{playlist_id}/tracks",
                params={"track_id": "yt:a", "user_id": 42},
            ).json()["removed"]
            is False
        )

        after = client.get(
            f"/api/playlists/{playlist_id}/tracks", params={"user_id": 42}
        )
        assert [track["track_id"] for track in after.json()] == ["yt:b"]

        deleted = client.delete(
            f"/api/playlists/{playlist_id}", params={"user_id": 42}
        )
        assert deleted.status_code == 200
        assert deleted.json() == {"removed": True}
        assert client.get("/api/playlists", params={"user_id": 42}).json() == []
        assert (
            client.get(
                f"/api/playlists/{playlist_id}/tracks", params={"user_id": 42}
            ).status_code
            == 404
        )


def test_playlists_validation_and_404s(tmp_path):
    app = create_app(db_path=tmp_path / "api.db")

    with TestClient(app) as client:
        # Missing/invalid user_id and title.
        assert client.get("/api/playlists").status_code == 422
        assert (
            client.get("/api/playlists", params={"user_id": 0}).status_code
            == 422
        )
        assert client.post("/api/playlists", json={"title": "X"}).status_code == 422
        assert (
            client.post(
                "/api/playlists", json={"user_id": 1, "title": "X" * 101}
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/playlists/1/tracks", json={"user_id": 1, "title": "T"}
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/playlists/1/tracks",
                json={"user_id": 1, "track_id": "a", "title": ""},
            ).status_code
            == 422
        )

        assert (
            client.get(
                "/api/playlists/999/tracks", params={"user_id": 42}
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/playlists/999/tracks",
                json={"user_id": 42, "track_id": "a", "title": "T"},
            ).status_code
            == 404
        )
        assert (
            client.delete(
                "/api/playlists/999", params={"user_id": 42}
            ).status_code
            == 404
        )
        assert (
            client.delete(
                "/api/playlists/1/tracks/", params={"user_id": 42}
            ).status_code
            in (404, 405, 422)
        )


def test_playlists_and_history_strict_init_data_mode(tmp_path, monkeypatch):
    """With BOT_TOKEN configured, playlists/history follow initData only."""
    app = create_app(db_path=tmp_path / "api.db")
    _enable_telegram_auth(monkeypatch)

    auth = {"Authorization": f"tma {_signed_init_data(42)}"}
    other = {"Authorization": f"tma {_signed_init_data(99)}"}

    async def fake_search(query, limit=15):
        return [{"track_id": "abc", "title": "Song"}]

    monkeypatch.setattr(api_module, "search_tracks", fake_search)

    with TestClient(app) as client:
        # No initData -> 401 for both features.
        assert (
            client.get("/api/search-history", params={"user_id": 42}).status_code
            == 401
        )
        assert client.get("/api/playlists", params={"user_id": 42}).status_code == 401
        assert (
            client.post(
                "/api/playlists", json={"user_id": 42, "title": "X"}
            ).status_code
            == 401
        )

        # A signed search records the query for the signed user...
        client.get("/api/search", params={"q": "signed query"}, headers=auth)
        history = client.get("/api/search-history", headers=auth)
        assert history.status_code == 200
        assert [item["query"] for item in history.json()] == ["signed query"]
        # ...and never leaks into the anonymous fallback space.
        assert client.get("/api/search-history", params={"user_id": 42}) \
            .status_code == 401

        created = client.post(
            "/api/playlists", headers=auth, json={"title": "Mix"}
        )
        assert created.status_code == 200
        playlist_id = created.json()["id"]

        assert (
            client.post(
                f"/api/playlists/{playlist_id}/tracks",
                headers=auth,
                json={"track_id": "abc", "title": "Song"},
            ).status_code
            == 200
        )

        # Another signed user cannot see or delete user 42's playlist.
        assert client.get("/api/playlists", headers=other).json() == []
        assert (
            client.get(
                f"/api/playlists/{playlist_id}/tracks", headers=other
            ).status_code
            == 404
        )
        assert (
            client.delete(
                f"/api/playlists/{playlist_id}", headers=other
            ).status_code
            == 404
        )

        assert (
            client.delete(
                f"/api/playlists/{playlist_id}", headers=auth
            ).status_code
            == 200
        )


def test_frontend_surfaces_playlists_and_search_history(tmp_path):
    app = create_app(db_path=tmp_path / "api.db")

    with TestClient(app) as client:
        index = client.get("/app/").text
        script = client.get("/app/app.js").text
        styles = client.get("/app/style.css").text

        # The old placeholder is gone; playlists and history chips are in.
        assert "Плейлисты и история поиска появятся" not in index
        assert 'id="playlists-list"' in index
        assert 'id="search-history-chips"' in index
        assert 'id="playlist-menu"' in index
        assert 'id="full-add-playlist"' in index

        assert "/api/playlists" in script
        assert "/api/search-history" in script
        assert "search-history__chip" in script or "searchHistoryChips" in script
        assert "apiHeaders()" in script

        assert ".search-history__chip" in styles
        assert ".playlist-card" in styles
        assert ".playlist-menu" in styles
        assert ".library-hint" not in styles


def _wave_favorites(client, user_id: int, track_ids: list[str]) -> None:
    for track_id in track_ids:
        response = client.post(
            "/api/favorites",
            json={
                "user_id": user_id,
                "track_id": track_id,
                "title": f"Song {track_id}",
                "artist": "Favorite Artist",
                "duration": 210,
            },
        )
        assert response.status_code == 200


def test_wave_mood_endpoint_uses_service(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    captured: dict = {}

    async def fake_mood(vibe: str, limit: int):
        captured["vibe"] = vibe
        captured["limit"] = limit
        return [
            {
                "track_id": f"{vibe}-{index}",
                "title": f"Track {index}",
                "artist": "Wave Artist",
                "duration": 180 + index,
                "thumbnail": "",
            }
            for index in range(limit)
        ]

    async def fake_trending(limit: int):
        # The app warms the chart on startup. A nonempty chart must not
        # turn a failed mood request into a successful response.
        return [{"track_id": "chart", "title": "Chart hit"}]

    async def failing_mood(vibe: str, limit: int):
        raise AudioServiceError("Сборка волны заняла слишком много времени")

    monkeypatch.setattr(api_module, "get_trending_tracks", fake_trending)
    monkeypatch.setattr(api_module, "get_wave_by_mood", fake_mood)

    with TestClient(app) as client:
        ok = client.get("/api/wave/mood", params={"vibe": "calm", "limit": 18})
        assert ok.status_code == 200, ok.text
        assert captured == {"vibe": "calm", "limit": 18}
        payload = ok.json()
        assert len(payload) == 18
        assert payload[0]["track_id"] == "calm-0"

        bad_vibe = client.get(
            "/api/wave/mood", params={"vibe": "euphoric", "limit": 18}
        )
        assert bad_vibe.status_code == 422

        monkeypatch.setattr(api_module, "get_wave_by_mood", failing_mood)
        broken = client.get("/api/wave/mood", params={"vibe": "sad"})
        assert broken.status_code == 502


def test_listening_progress_is_verified_bounded_and_counted_once(tmp_path, monkeypatch):
    profiles = []

    async def personal(favorites, limit):
        profiles.append(favorites)
        return []

    monkeypatch.setattr(api_module, "get_wave_personalized", personal)
    _enable_telegram_auth(monkeypatch)
    headers = {"Authorization": f"tma {_signed_init_data(7)}"}
    play = {
        "user_id": 88, "track_id": "real-track", "title": "Late",
        "artist": "Artist", "duration": 200, "listened": 100,
        "play_id": "session-01", "from_search": True,
    }
    with TestClient(create_app(db_path=tmp_path / "listens.db")) as client:
        def send(**changes):
            return client.post("/api/listening", headers=headers, json={**play, **changes})

        def profile(user):
            response = client.get(
                "/api/wave/personalized?user_id=88",
                headers={"Authorization": f"tma {_signed_init_data(user)}"},
            )
            assert response.status_code == 200 and response.json() == []
            return profiles[-1]

        assert client.post("/api/listening", json=play).status_code == 401
        assert send(listened=201).status_code == 422
        assert send(listened=-1).status_code == 422
        assert send(duration=0).status_code == 422
        assert send(track_id="https://invalid.example/watch").status_code == 422
        assert send(listened=30).status_code == 204
        assert profile(7) == []
        assert send().status_code == 204
        assert profile(7)[0]["taste_score"] == 1 + 3
        assert send(listened=180).status_code == 204
        assert send().status_code == 204
        assert profile(7)[0]["taste_score"] == 4 + 3
        assert send(play_id="session-02", listened=200, from_search=False).status_code == 204
        assert profile(7)[0]["taste_score"] == 4 + 3 + 8
        assert profile(88) == []


def test_wave_comparison_keeps_one_variant_per_launch_and_counts_real_plays(tmp_path, monkeypatch):
    from backend.wave_report import read_metrics, wave_report

    path = tmp_path / "wave.db"
    profiles = []
    tracks = [
        {"track_id": tid, "title": tid, "artist": "New", "duration": 200}
        for tid in ("one", "two", "three")
    ]

    async def personal(favorites, limit):
        profiles.append({t["track_id"]: t["taste_score"] for t in favorites})
        return tracks[:limit]

    async def mood(vibe, limit):
        return tracks[:limit]

    monkeypatch.setattr(api_module, "get_wave_personalized", personal)
    monkeypatch.setattr(api_module, "get_wave_by_mood", mood)
    variants = iter(("favorites", "personal"))
    monkeypatch.setattr(api_module.secrets, "choice", lambda options: next(variants))
    monkeypatch.setattr(api_module, "wave_comparison_enabled", lambda: True)
    url = "/api/wave/personalized?user_id=7"
    with TestClient(create_app(db_path=path)) as client:
        def listen(track, play_id, seconds, **changes):
            payload = {**track, "play_id": play_id, "user_id": 7, "listened": seconds, **changes}
            response = client.post("/api/listening", json=payload)
            assert response.status_code == 204, response.text

        _wave_favorites(client, 7, ["liked"])
        assert client.get(url).json() == tracks  # no listening history yet
        listen({**tracks[0], "track_id": "seed"}, "history-1", 190)
        monkeypatch.setattr(api_module, "wave_comparison_enabled", lambda: False)
        assert client.get(url).json() == tracks
        assert profiles[-1] == {"liked": 10, "seed": 4}
        monkeypatch.setattr(api_module, "wave_comparison_enabled", lambda: True)
        assert client.get("/api/wave/mood?vibe=calm&user_id=7").json() == tracks

        first = client.get(url + "&limit=1").json()[0]
        wave_id = first["wave_id"]
        assert profiles[-1] == {"liked": 10, "seed": 0}
        assert read_metrics(path) == {}
        listen(first, "control-1", 1)
        page = client.get(url + f"&wave_id={wave_id}&exclude=one").json()
        assert [t["wave_id"] for t in page] == [wave_id, wave_id]
        assert profiles[-1] == {"liked": 10, "seed": 0}
        assert "one" not in profiles[-1]  # a start alone cannot train the profile
        listen(first, "control-1", 9, skipped=True)
        listen(first, "control-1", 9, skipped=True)
        listen(first, "repeat-1", 190)
        listen(page[0], "control-2", 10, skipped=True)
        listen(page[1], "not-wave", 190, wave_id=None)
        listen(page[1], "outsider", 190, user_id=8)
        assert client.get(f"/api/wave/personalized?user_id=8&wave_id={wave_id}").json() == tracks

        personal_wave = client.get(url).json()
        assert profiles[-1]["seed"] == 4
        assert personal_wave[0]["wave_id"] != wave_id
        save = {"user_id": 7, **personal_wave[0]}
        playlist = client.post("/api/playlists", json={"user_id": 7, "title": "List"}).json()
        add_url = f"/api/playlists/{playlist['id']}/tracks"
        assert client.post(add_url, json=save).json()["added"]
        assert client.post("/api/favorites", json=save).json()["added"]
        assert not client.post("/api/favorites", json=save).json()["added"]
        listen(personal_wave[0], "personal-1", 180)
        listen(personal_wave[0], "personal-1", 100)
        listen(personal_wave[1], "personal-2", 179)
        assert client.post("/api/favorites", json={"user_id": 7, **personal_wave[1]}).json()["added"]
        assert client.post(add_url, json={"user_id": 7, **personal_wave[2]}).json()["added"]
        assert all("wave_id" not in t for t in client.get("/api/favorites?user_id=7").json())

    results = read_metrics(path)
    assert dict(results["favorites"]) == {
        "variant": "favorites", "listeners": 1, "waves": 1, "starts": 2,
        "early": 1, "completed": 0, "saved": 0,
    }
    assert dict(results["personal"]) == {
        "variant": "personal", "listeners": 1, "waves": 1, "starts": 2,
        "early": 0, "completed": 1, "saved": 2,
    }
    report = wave_report(path)
    assert "-50.0 п.п." in report and "+50.0 п.п." in report and "+100.0 п.п." in report


def test_wave_learns_from_listens_and_skips_without_likes(tmp_path, monkeypatch):
    from backend import audio_service

    seeds = []

    def watch(seed, limit):
        seeds.append(seed)
        return [
            {"track_id": tid, "title": title, "artist": artist, "duration": 210}
            for tid, title, artist in (
                ("skipped", "Bad Song", "Avoid"),
                ("reupload", "Bad Song (Official Audio)", "Avoid"),
                ("related", "Bright", "Enjoy"),
                ("unknown", "Fresh", "Another"),
                ("disliked", "Shadow", "Avoid"),
            )
        ], None

    async def radio(artists, limit, timeout):
        assert artists == ["Enjoy"]
        return []

    monkeypatch.setattr(audio_service, "_fetch_ytmusic_watch_radio_sync", watch)
    monkeypatch.setattr(audio_service, "_fetch_deezer_artist_radio_tracks", radio)
    with TestClient(create_app(db_path=tmp_path / "listen.db")) as client:
        for tid, title, artist, skipped in (
            ("played", "Sun", "Enjoy", False),
            ("skipped", "Bad Song", "Avoid", True),
            ("skipped-2", "Another Song", "Avoid", True),
        ):
            response = client.post("/api/listening", json={
                "user_id": 42, "play_id": f"play-{tid}", "track_id": tid,
                "title": title, "artist": artist, "duration": 200,
                "listened": 6 if skipped else 190, "skipped": skipped,
            })
            assert response.status_code == 204
        wave = client.get("/api/wave/personalized?user_id=42&limit=2")
        assert [t["track_id"] for t in wave.json()] == ["related", "unknown"]
        assert seeds == ["played"]
        assert client.get("/api/wave/personalized?user_id=43").json() == []


def test_wave_personalized_uses_favorites_without_chart_fallback(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    calls: dict = {}

    async def fake_personalized(favorites, limit: int):
        calls["favorites"] = [track.get("track_id") for track in favorites]
        calls["limit"] = limit
        if not favorites:
            return []
        # Echo back the favorites: enough to answer deterministically.
        return [
            {
                "track_id": track_id,
                "title": f"Personal {track_id}",
                "artist": "Personal Artist",
                "duration": 200,
                "thumbnail": "",
            }
            for track_id in calls["favorites"]
        ]

    async def fake_trending(limit: int):
        return [{"track_id": "unrelated-chart"}]

    monkeypatch.setattr(api_module, "get_trending_tracks", fake_trending)
    monkeypatch.setattr(api_module, "get_wave_personalized", fake_personalized)

    with TestClient(app) as client:
        _wave_favorites(client, 42, ["yt-like-1", "yt-like-2"])

        ok = client.get(
            "/api/wave/personalized", params={"limit": 18, "user_id": 42}
        )
        assert ok.status_code == 200, ok.text
        assert calls["limit"] == 18
        # Newest favorite first (backend order), same pair of tracks.
        assert sorted(calls["favorites"]) == ["yt-like-1", "yt-like-2"]
        favorite_tracks = set(calls.get("favorites", []))
        assert ok.json() and all(
            track["track_id"] in favorite_tracks for track in ok.json()
        )

        other_user = client.get(
            "/api/wave/personalized", params={"limit": 5, "user_id": 43}
        )
        assert other_user.status_code == 200, other_user.text
        assert other_user.json() == []

    # The database file exists.
    assert (tmp_path / "api.db").is_file()


def test_wave_personalized_soft_user_id_never_422(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    seen: list = []

    async def fake_personalized(favorites, limit: int):
        seen.append(list(favorites))
        return []

    async def fake_trending(limit: int):
        return [{"track_id": "unrelated-chart"}]

    monkeypatch.setattr(api_module, "get_trending_tracks", fake_trending)
    monkeypatch.setattr(api_module, "get_wave_personalized", fake_personalized)

    with TestClient(app) as client:
        # A missing, empty, malformed, zero or negative user_id (e.g. the
        # historic "?limit=18?user_id=…" broken URL) must never fail the
        # request with 422 or 401: the wave just has no taste profile.
        variants = (
            None,
            "",
            "not-a-number",
            "0",
            "-5",
        )
        for raw in variants:
            params: dict = {"limit": 4}
            if raw is not None:
                params["user_id"] = raw
            response = client.get("/api/wave/personalized", params=params)
            assert response.status_code == 200, (raw, response.text)
            assert response.json() == []

        assert len(seen) == len(variants)
        assert all(favorites == [] for favorites in seen)

        # A valid explicit user_id still reaches the favourites lookup.
        _wave_favorites(client, 7, ["yt-al"])
        ok = client.get(
            "/api/wave/personalized", params={"limit": 4, "user_id": "7"}
        )
        assert ok.status_code == 200
        assert [track.get("track_id") for track in seen[-1]] == ["yt-al"]


def test_wave_personalized_strict_mode_skips_unsigned(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    profile_calls: list = []

    async def fake_personalized(favorites, limit: int):
        profile_calls.append([track.get("track_id") for track in favorites])
        return []

    async def fake_trending(limit: int):
        return [{"track_id": "unrelated-chart"}]

    _enable_telegram_auth(monkeypatch)
    monkeypatch.setattr(api_module, "get_trending_tracks", fake_trending)
    monkeypatch.setattr(api_module, "get_wave_personalized", fake_personalized)

    with TestClient(app) as client:
        # Strict initData mode: an unsigned request (even claiming a
        # foreign user_id) is not rejected with 401/422 — the side effect
        # (building a taste profile from someone else's favourites) is
        # simply skipped.
        anon = client.get(
            "/api/wave/personalized", params={"limit": 5, "user_id": 999}
        )
        assert anon.status_code == 200
        assert anon.json() == []
        assert profile_calls[-1] == []

        signed = client.get(
            "/api/wave/personalized",
            params={"limit": 5},
            headers={"Authorization": f"tma {_signed_init_data(777)}"},
        )
        assert signed.status_code == 200
        assert profile_calls[-1] == []


def test_wave_mood_profile_pool_is_randomized(tmp_path, monkeypatch):
    """Mood wave fetches YT Music mood playlists and randomizes track order."""
    from backend import audio_service
    from backend.audio_service import (
        AudioServiceError,
        build_taste_profile,
        get_wave_by_mood,
    )

    import random as random_module

    audio_service._mood_categories_cache.clear()
    audio_service._mood_playlist_ids_cache.clear()
    audio_service._mood_playlist_tracks_cache.clear()
    rng_state = random_module.getstate()
    try:
        favorites = [
            {
                "track_id": f"t{index}",
                "artist": f"Artist {index}",
                "title": "Song",
            }
            for index in range(10)
        ]
        profile = build_taste_profile(favorites)
        assert len(profile) == 8
        assert profile[0] == "Artist 0 official audio"

        sampled = build_taste_profile(favorites, sample_size=5)
        assert len(sampled) == 5

        def fake_ytm_call(method_name, *args, **kwargs):
            if method_name == "get_mood_categories":
                return {
                    "Moods": [
                        {"title": "Chill", "params": "p-chill"},
                        {"title": "Focus", "params": "p-focus"},
                    ]
                }
            if method_name == "get_mood_playlists":
                return [
                    {"playlistId": "RDCL-1", "title": "Lofi Loft"},
                    {"playlistId": "RDCL-2", "title": "Ambient Focus"},
                ]
            if method_name == "get_playlist":
                pid = args[0]
                return {
                    "tracks": [
                        {
                            "videoId": f"{pid}-v{i}",
                            "title": f"Calm Song {pid} {i}",
                            "artists": [{"name": f"Performer {pid}-{i}"}],
                            "duration_seconds": 180,
                            "thumbnails": [
                                {"url": "https://lh3.googleusercontent.com/cover=w120-h120", "width": 120, "height": 120}
                            ],
                        }
                        for i in range(12)
                    ]
                }
            return None

        monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_ytm_call)

        random_module.seed(1)
        batch = asyncio.run(get_wave_by_mood("calm", limit=18))
        assert len(batch) == 18
        assert all(track["thumbnail"].endswith("=w1200-h1200") for track in batch)
        assert [t["track_id"] for t in batch] != sorted(
            t["track_id"] for t in batch
        )

        with pytest.raises(AudioServiceError):
            asyncio.run(get_wave_by_mood("unknown-vibe", limit=5))
    finally:
        random_module.setstate(rng_state)
        audio_service._mood_categories_cache.clear()
        audio_service._mood_playlist_ids_cache.clear()
        audio_service._mood_playlist_tracks_cache.clear()


def test_wave_favorite_parser_and_title_dedupe():
    from backend.audio_service import (
        _WaveCollector,
        _parse_favorite_item,
        build_taste_profile,
    )

    for sep in ("-", "–", "—"):
        parsed = _parse_favorite_item(
            {
                "title": f"Miyagi & Andy Panda {sep} Tantra (Official Audio)",
                "artist": "Official Channel",
            }
        )
        assert parsed["artist"] == "Miyagi & Andy Panda"
        assert parsed["title"] == "Tantra"
        assert (
            "Miyagi & Andy Panda"
            in build_taste_profile(
                [
                    {
                        "title": f"Miyagi & Andy Panda {sep} Tantra",
                        "artist": "Official Channel",
                    }
                ]
            )[0]
        )

    # Real non-aggregator artist keeps its artist metadata intact.
    direct = _parse_favorite_item(
        {"title": "Part One - Intro", "artist": "Hajime"}
    )
    assert direct["artist"] == "Hajime"
    assert direct["title"] == "Part One - Intro"

    collector = _WaveCollector(
        5, favorite_ids={"liked-1"}, favorite_titles={"tantra"}
    )
    added = collector.add_batch(
        [
            {
                "track_id": "reupload",
                "title": "Tantra [Official Video]",
                "artist": "Other",
                "duration": 180,
            },
            {
                "track_id": "liked-1",
                "title": "Different",
                "artist": "Artist",
                "duration": 180,
            },
            {
                "track_id": "fresh-1",
                "title": "Fresh Track",
                "artist": "Fresh Artist",
                "duration": 180,
            },
        ]
    )
    assert added == 1
    assert [t["track_id"] for t in collector.tracks] == ["fresh-1"]


def test_personal_wave_returns_short_radio_without_mood_refill(monkeypatch):
    """Keep available radio tracks and their artwork when the pool runs out."""
    from backend import audio_service

    def fake_ytm_call(method_name, *args, **kwargs):
        if method_name == "get_watch_playlist":
            return {
                "tracks": [
                    {
                        "videoId": "radio-1",
                        "title": "Radio Track",
                        "length": "3:15",
                        "artists": [{"name": "Radio Artist"}],
                        "thumbnail": [
                            {
                                "url": "https://lh3.googleusercontent.com/xyz=w60-h60-l90-rj",
                                "width": 60,
                                "height": 60,
                            },
                            {
                                "url": "https://lh3.googleusercontent.com/xyz=w180-h180-l90-rj",
                                "width": 180,
                                "height": 180,
                            },
                        ],
                    }
                ],
                "related": None,
            }
        return None

    async def empty_deezer(*args, **kwargs):
        return []

    async def empty_trending(limit=20):
        return []

    async def fake_mood(vibe, limit=15):
        return [
            {
                "track_id": f"mood-{vibe}-1",
                "title": "Mood Refill",
                "artist": "Mood Artist",
                "duration": 200,
                "thumbnail": "",
            }
        ]

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_ytm_call)
    monkeypatch.setattr(
        audio_service, "_fetch_deezer_artist_radio_tracks", empty_deezer
    )
    monkeypatch.setattr(audio_service, "get_trending_tracks", empty_trending)
    monkeypatch.setattr(audio_service, "get_wave_by_mood", fake_mood)

    favorites = [{"track_id": "liked", "title": "Artist - lofi song", "artist": "Channel"}]
    tracks = asyncio.run(audio_service.get_wave_personalized(favorites, limit=2))
    by_id = {t["track_id"]: t for t in tracks}
    assert "radio-1" in by_id
    assert by_id["radio-1"]["thumbnail"] == "https://lh3.googleusercontent.com/xyz=w1200-h1200-l90-rj"
    assert len(tracks) == 1


def test_personal_wave_style_queries_follow_likes(monkeypatch):
    """Deezer + YouTube likes resolve seeds to YTMusic watch radio & related tracks."""
    from backend import audio_service

    seen_watch_ids: list[str] = []

    async def fake_resolve_dz(deezer_id, **kwargs):
        return "yt-from-dz", ""

    def fake_ytm_call(method_name, *args, **kwargs):
        if method_name == "get_watch_playlist":
            vid = kwargs["videoId"]
            seen_watch_ids.append(vid)
            return {
                "tracks": [
                    {
                        "videoId": f"rec-{vid}-1",
                        "title": f"Rec {vid}",
                        "length": "3:00",
                        "artists": [{"name": f"Performer {vid}"}],
                    }
                ],
                "related": f"rel-{vid}",
            }
        if method_name == "get_song_related":
            return [
                {
                    "contents": [
                        {
                            "videoId": "rel-track-1",
                            "title": "Related Song",
                            "artists": [{"name": "Related Artist"}],
                        }
                    ]
                }
            ]
        return None

    async def empty_deezer(*args, **kwargs):
        return []

    async def empty_trending(limit=20):
        return []

    async def empty_mood(vibe, limit=15):
        return []

    monkeypatch.setattr(
        audio_service, "_resolve_deezer_to_youtube_id", fake_resolve_dz
    )
    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_ytm_call)
    monkeypatch.setattr(
        audio_service, "_fetch_deezer_artist_radio_tracks", empty_deezer
    )
    monkeypatch.setattr(audio_service, "get_trending_tracks", empty_trending)
    monkeypatch.setattr(audio_service, "get_wave_by_mood", empty_mood)

    favorites = [
        {
            "track_id": "liked-1",
            "title": "Miyagi & Andy Panda - Tantra (Official Audio)",
            "artist": "Official Channel",
        },
        {
            "track_id": "deezer:42",
            "title": "Murder In My Mind",
            "artist": "Kordhell",
            "duration": 180,
        },
    ]
    tracks = asyncio.run(audio_service.get_wave_personalized(favorites, limit=10))
    assert set(seen_watch_ids) == {"liked-1", "yt-from-dz"}
    returned_ids = {track["track_id"] for track in tracks}
    assert not returned_ids & {"liked-1", "deezer:42"}
    assert "rel-track-1" in returned_ids


def test_personal_wave_reupload_same_title_filtered(monkeypatch):
    """A re-upload with a different track_id but the same song title is dropped."""
    from backend import audio_service

    def fake_ytm_call(method_name, *args, **kwargs):
        if method_name == "get_watch_playlist":
            return {
                "tracks": [
                    {
                        "videoId": "other-upload-999",
                        "title": "Tantra (Official Audio 2026)",
                        "artists": [{"name": "Random Channel"}],
                        "length": "3:00",
                    },
                    {
                        "videoId": "brand-new-1",
                        "title": "Completely Different Song",
                        "artists": [{"name": "Other Artist"}],
                        "length": "3:00",
                    },
                ],
                "related": None,
            }
        return None

    async def empty_deezer(*args, **kwargs):
        return []

    async def empty_trending(limit=20):
        return []

    async def empty_mood(vibe, limit=15):
        return []

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_ytm_call)
    monkeypatch.setattr(
        audio_service, "_fetch_deezer_artist_radio_tracks", empty_deezer
    )
    monkeypatch.setattr(audio_service, "get_trending_tracks", empty_trending)
    monkeypatch.setattr(audio_service, "get_wave_by_mood", empty_mood)

    favorites = [
        {
            "track_id": "liked-1",
            "title": "Miyagi & Andy Panda - Tantra (Official Audio)",
            "artist": "Official Channel",
        }
    ]
    tracks = asyncio.run(audio_service.get_wave_personalized(favorites, limit=5))
    ids = {track["track_id"] for track in tracks}
    assert "other-upload-999" not in ids
    assert "liked-1" not in ids
    assert "brand-new-1" in ids


def test_personal_wave_without_seeds_avoids_charts_and_random_moods(monkeypatch):
    from backend import audio_service

    async def unexpected_source(*args, **kwargs):
        pytest.fail("A personal wave may not use charts or random mood playlists")

    monkeypatch.setattr(audio_service, "get_trending_tracks", unexpected_source)
    monkeypatch.setattr(audio_service, "get_wave_by_mood", unexpected_source)
    assert asyncio.run(audio_service.get_wave_personalized([], limit=15)) == []

    # Search history items (no track_id) resolve via search_tracks and seed radio.
    search_queries: list[str] = []
    watch_seeds: list[str] = []

    async def fake_search(query, limit=15):
        search_queries.append(query)
        return [
            {
                "track_id": "yt-seed-hist",
                "title": "Get Lucky",
                "artist": "Daft Punk",
                "duration": 240,
                "thumbnail": "",
            }
        ]

    def fake_ytm_call(method_name, *args, **kwargs):
        if method_name == "get_watch_playlist":
            watch_seeds.append(kwargs["videoId"])
            return {
                "tracks": [
                    {
                        "videoId": "radio-hist-1",
                        "title": "Instant Crush",
                        "artists": [{"name": "Daft Punk"}],
                        "length": "5:37",
                    }
                ],
                "related": None,
            }
        return None

    async def empty_deezer(*args, **kwargs):
        return []

    monkeypatch.setattr(audio_service, "search_tracks", fake_search)
    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_ytm_call)
    monkeypatch.setattr(
        audio_service, "_fetch_deezer_artist_radio_tracks", empty_deezer
    )

    hist_tracks = asyncio.run(
        audio_service.get_wave_personalized(
            [{"title": "Daft Punk", "artist": ""}], limit=2
        )
    )
    assert search_queries == ["Daft Punk"]
    assert watch_seeds == ["yt-seed-hist"]
    assert {t["track_id"] for t in hist_tracks} == {
        "radio-hist-1",
        "yt-seed-hist",
    }


def test_discover_similar_tracks_sync_uses_deezer(monkeypatch):
    """Deezer artist radio fallback resolves artist id and returns filtered radio tracks."""
    from backend import audio_service

    async def fake_deezer_get_json(url, *, params=None, timeout=8.0):
        if "search/artist" in url:
            return {"data": [{"id": 42}]}
        if "/artist/42/radio" in url:
            return {
                "data": [
                    {
                        "id": 2,
                        "title": "Utopia",
                        "artist": {"name": "Miyagi"},
                        "duration": 210,
                        "album": {
                            "cover_xl": "https://cdn-images.dzcdn.net/images/cover/abc/500x500-000000-80-0-0.jpg"
                        },
                    },
                    {
                        "id": 3,
                        "title": "Too Short",
                        "artist": {"name": "Miyagi"},
                        "duration": 15,
                    },
                ]
            }
        return {"data": []}

    monkeypatch.setattr(audio_service, "_deezer_get_json", fake_deezer_get_json)
    discovered = asyncio.run(
        audio_service._fetch_deezer_artist_radio_tracks(["Miyagi"], 10, 10.0)
    )
    assert len(discovered) == 1
    assert discovered[0]["track_id"] == "deezer:2"
    assert discovered[0]["title"] == "Utopia"
    assert "1000x1000" in discovered[0]["thumbnail"]


def test_thumb_endpoint_validation_success_and_fallback(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")

    async def ok_thumb(url: str):
        return b"img-bytes", "image/webp"

    async def fail_thumb(url: str):
        raise RuntimeError("upstream error")

    with TestClient(app) as client:
        bad = client.get("/api/thumb", params={"u": "https://evil.example/a.jpg"})
        assert bad.status_code == 400

        monkeypatch.setattr(api_module, "fetch_thumbnail_bytes", ok_thumb)
        ok = client.get(
            "/api/thumb", params={"u": "https://i.ytimg.com/vi/abc/hqdefault.jpg"}
        )
        assert ok.status_code == 200
        assert ok.content == b"img-bytes"
        assert ok.headers["content-type"] == "image/webp"
        assert "max-age=86400" in ok.headers["cache-control"]

        monkeypatch.setattr(api_module, "fetch_thumbnail_bytes", fail_thumb)
        fallback = client.get(
            "/api/thumb",
            params={"u": "https://i.ytimg.com/vi/abc/hqdefault.jpg"},
            follow_redirects=False,
        )
        assert fallback.status_code == 302
        assert (
            fallback.headers["location"]
            == "https://i.ytimg.com/vi/abc/hqdefault.jpg"
        )


def test_stream_query_endpoint_supports_range_requests(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    audio_file = tmp_path / "sample.m4a"
    audio_file.write_bytes(b"0123456789abcdef")

    async def fake_cached(track_id: str):
        assert track_id == "deezer:42"
        return audio_file

    monkeypatch.setattr(api_module, "get_cached_audio_file", fake_cached)

    with TestClient(app) as client:
        resp = client.get(
            "/api/stream",
            params={"track_id": "deezer:42"},
            headers={"Range": "bytes=0-3"},
        )
        assert resp.status_code == 206
        assert resp.content == b"0123"
        assert resp.headers["content-range"] == "bytes 0-3/16"


def test_rate_limiter_returns_429_when_limit_exceeded(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")

    async def fake_search(query, limit=15):
        return []

    monkeypatch.setattr(api_module, "search_tracks", fake_search)
    with TestClient(app, client=("127.0.0.1", 1234)) as client:
        for _ in range(30):
            assert client.get("/api/search?q=test").status_code == 200
        blocked = client.get("/api/search?q=test&user_id=123")
        assert blocked.status_code == 429
        assert 1 <= int(blocked.headers["retry-after"]) <= 60
        assert blocked.headers["x-content-type-options"] == "nosniff"
        assert client.get("/api/health").status_code == 200


def test_authenticated_limits_are_separate_behind_the_same_proxy(tmp_path, monkeypatch):
    _enable_telegram_auth(monkeypatch)
    monkeypatch.setenv("API_REQUESTS_PER_MINUTE", "1")
    app = create_app(db_path=tmp_path / "test.db")
    with TestClient(app) as client:
        for user in (10, 11):
            headers = {"Authorization": f"tma {_signed_init_data(user)}"}
            assert client.get("/api/favorites", headers=headers).status_code == 200
            assert client.get("/api/favorites", headers=headers).status_code == 429
        assert client.get("/api/health").status_code == 200
        for headers in ({"X-Forwarded-For": "192.0.2.1"}, {"Authorization": "tma hash=%C3%A9"}):
            assert client.get("/api/health", headers=headers).status_code == 429
        assert client.get("/health").status_code == 200


def test_stream_endpoint_returns_503_when_shutting_down(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")

    with TestClient(app) as client:
        monkeypatch.setattr(
            api_module, "is_audio_service_shutting_down", lambda: True
        )
        resp = client.get("/api/stream", params={"track_id": "deezer:719670792"})
        assert resp.status_code == 503


@pytest.mark.asyncio
async def test_serve_audio_stream_cancels_when_client_disconnects(monkeypatch):
    cancelled = asyncio.Event()

    async def slow_cached(track_id: str):
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    class DisconnectedRequest:
        async def is_disconnected(self) -> bool:
            return True

    monkeypatch.setattr(api_module, "get_cached_audio_file", slow_cached)
    response = await api_module._serve_audio_stream(
        "deezer:719670792", request=DisconnectedRequest()  # type: ignore[arg-type]
    )
    assert response.status_code == 499
    assert cancelled.is_set()


def test_graceful_server_handle_exit_triggers_audio_shutdown(tmp_path):
    import signal
    import uvicorn
    import main as main_module
    from backend import audio_service

    app = create_app(db_path=tmp_path / "api.db")
    server = main_module._GracefulServer(uvicorn.Config(app))
    audio_service.reset_audio_service_shutdown()
    try:
        server.handle_exit(signal.SIGINT, None)
        assert audio_service.is_audio_service_shutting_down() is True
    finally:
        audio_service.reset_audio_service_shutdown()


def test_long_track_id_and_img_youtube_thumb_contracts(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    long_url_id = "https://example.com/tracks/" + ("a" * 260)

    async def ok_thumb(url: str):
        return b"img", "image/jpeg"

    monkeypatch.setattr(api_module, "fetch_thumbnail_bytes", ok_thumb)

    with TestClient(app) as client:
        fav = client.post(
            "/api/favorites",
            json={"user_id": 10, "track_id": long_url_id, "title": "Long URL Track"},
        )
        assert fav.status_code == 200
        assert fav.json()["added"] is True

        pl = client.post("/api/playlists", json={"user_id": 10, "title": "URLs"}).json()
        added = client.post(
            f"/api/playlists/{pl['id']}/tracks",
            json={"user_id": 10, "track_id": long_url_id, "title": "Long URL Track"},
        )
        assert added.status_code == 200
        assert added.json()["added"] is True

        thumb_resp = client.get(
            "/api/thumb",
            params={"u": "https://img.youtube.com/vi/dQw4w9WgXcQ/hqdefault.jpg"},
        )
        assert thumb_resp.status_code == 200
        assert thumb_resp.content == b"img"


def test_create_runtime_app_lifespan_starts_cleanly(tmp_path, monkeypatch):
    import main as main_module
    from config import Settings

    monkeypatch.setattr(
        main_module,
        "get_trending_page",
        lambda offset=0, limit=20: asyncio.sleep(0, result={}),
    )
    settings = Settings(
        bot_token="",
        webapp_url="",
        host="127.0.0.1",
        port=8080,
        db_path=tmp_path / "runtime.db",
        log_level="INFO",
    )
    app = main_module.create_runtime_app(settings)
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/api/health").json()["database"] == "ok"
        assert client.get("/app/").status_code == 200


def test_trending_paginated_endpoint_returns_slices_and_has_more(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    pool = [
        {
            "track_id": f"trk_{i:03d}",
            "title": f"Top Hit {i}",
            "artist": f"Artist {i}",
            "duration": 180 + (i % 60),
            "thumbnail": "",
        }
        for i in range(45)
    ]

    async def fake_trending_page(offset: int = 0, limit: int = 20):
        chunk = pool[offset : offset + limit]
        return {
            "items": chunk,
            "offset": offset,
            "limit": limit,
            "total": len(pool),
            "has_more": offset + len(chunk) < len(pool),
        }

    monkeypatch.setattr(api_module, "get_trending_page", fake_trending_page)

    with TestClient(app) as client:
        p1 = client.get("/api/trending", params={"offset": 0, "limit": 20})
        assert p1.status_code == 200
        d1 = p1.json()
        assert len(d1["items"]) == 20
        assert d1["total"] == 45
        assert d1["has_more"] is True

        p2 = client.get("/api/trending", params={"offset": 20, "limit": 20})
        assert p2.status_code == 200
        d2 = p2.json()
        assert len(d2["items"]) == 20
        assert d2["has_more"] is True

        p3 = client.get("/api/trending", params={"offset": 40, "limit": 20})
        assert p3.status_code == 200
        d3 = p3.json()
        assert len(d3["items"]) == 5
        assert d3["has_more"] is False


def test_trending_rotation_uses_song_names_across_visits_and_provider_changes(tmp_path, monkeypatch):
    from backend import audio_service

    chart = [
        {"track_id": f"yt_{i}", "artist": f"Artist {i}", "title": f"Song {i}"}
        for i in range(120)
    ]
    monkeypatch.setattr(audio_service, "TRENDING_DEEP_CACHE", {
        "tracks": chart, "updated_at": time.monotonic(), "empty_at": 0.0, "exhausted": True,
    })
    with TestClient(create_app(db_path=tmp_path / "rotation.db")) as client:
        recent = []
        visits = []
        for visit in range(7):
            params = {"offset": 0, "limit": 20, "rotation": visit, "recent": ",".join(recent)}
            response = client.get("/api/trending", params=params)
            assert response.status_code == 200
            page = response.json()["items"]
            songs = {(t["artist"], t["title"]) for t in page}
            assert len(songs) == 20
            assert all(songs.isdisjoint(previous) for previous in visits[-4:])
            visits.append(songs)
            recent = (recent + [t["rotation_key"] for t in page])[-80:]
            if visit == 1:
                for i, track in enumerate(chart):
                    track["track_id"] = f"deezer:{1000 + i}"

        assert client.get("/api/trending", params=params).json()["items"] == page
        assert all("rotation_key" not in t for t in chart)


def test_wave_endpoints_forward_and_filter_exclude_ids(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")

    async def fake_mood(vibe, limit=15, favorites=None, exclude_ids=None):
        excluded = set(exclude_ids or ())
        return [
            {
                "track_id": f"m_{i}",
                "title": f"Mood {i}",
                "artist": f"Artist {i}",
                "duration": 200,
                "thumbnail": "",
            }
            for i in range(6)
            if f"m_{i}" not in excluded
        ][:limit]

    async def fake_personal(favorites, limit=15, exclude_ids=None):
        excluded = set(exclude_ids or ())
        return [
            {
                "track_id": f"p_{i}",
                "title": f"Personal {i}",
                "artist": f"Singer {i}",
                "duration": 200,
                "thumbnail": "",
            }
            for i in range(6)
            if f"p_{i}" not in excluded
        ][:limit]

    monkeypatch.setattr(api_module, "get_wave_by_mood", fake_mood)
    monkeypatch.setattr(api_module, "get_wave_personalized", fake_personal)

    with TestClient(app) as client:
        r_mood = client.get(
            "/api/wave/mood",
            params={"vibe": "energetic", "limit": 10, "exclude": "m_0,m_2"},
        )
        assert r_mood.status_code == 200
        mood_ids = [item["track_id"] for item in r_mood.json()]
        assert "m_0" not in mood_ids
        assert "m_2" not in mood_ids

        r_pers = client.get(
            "/api/wave/personalized",
            params={"user_id": 7, "limit": 10, "exclude": "p_1,p_4"},
        )
        assert r_pers.status_code == 200
        pers_ids = [item["track_id"] for item in r_pers.json()]
        assert "p_1" not in pers_ids
        assert "p_4" not in pers_ids


def test_single_track_download_endpoints_work_without_favorites(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    audio_file = tmp_path / "cached_track.m4a"
    audio_file.write_bytes(b"FAKE-M4A-DATA-12345")

    async def fake_cached(track_id: str):
        return audio_file

    monkeypatch.setattr(api_module, "get_cached_audio_file", fake_cached)

    with TestClient(app) as client:
        # Works even when track is not in favorites at all.
        resp = client.get(
            "/api/download",
            params={
                "track_id": "dQw4w9WgXcQ",
                "title": "Ночной полёт",
                "artist": "Кино",
            },
        )
        assert resp.status_code == 200
        assert resp.content == b"FAKE-M4A-DATA-12345"
        cd = resp.headers["content-disposition"]
        assert cd.startswith("attachment;")
        assert "filename*=UTF-8''" in cd
        assert ".m4a" in cd

        path_resp = client.get(
            "/api/tracks/dQw4w9WgXcQ/download",
            params={"title": "Test Song", "artist": "Tester"},
        )
        assert path_resp.status_code == 200
        assert 'filename="Tester - Test Song.m4a"' in path_resp.headers["content-disposition"]


def test_single_track_telegram_download_requires_auth_and_sends_audio(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    audio_file = tmp_path / "tg_track.m4a"
    audio_file.write_bytes(b"AUDIO-BYTES")

    async def fake_cached(track_id: str):
        return audio_file

    monkeypatch.setattr(api_module, "get_cached_audio_file", fake_cached)
    _enable_telegram_auth(monkeypatch)
    auth = {"Authorization": f"tma {_signed_init_data(555)}"}

    with TestClient(app) as client:
        # Unauthenticated request must fail when BOT_TOKEN is configured.
        no_auth = client.post(
            "/api/download/telegram",
            json={"track_id": "abc123", "title": "Song", "artist": "Artist"},
        )
        assert no_auth.status_code == 401

        # Without running bot -> 503.
        no_bot = client.post(
            "/api/download/telegram",
            headers=auth,
            json={"track_id": "abc123", "title": "Song", "artist": "Artist"},
        )
        assert no_bot.status_code == 503

        sent_calls = []

        class FakeBot:
            async def send_audio(self, **kwargs):
                sent_calls.append(kwargs)
                return object()

        app.state.bot = FakeBot()
        ok = client.post(
            "/api/download/telegram",
            headers=auth,
            json={
                "track_id": "abc123",
                "title": "My Track",
                "artist": "My Artist",
                "duration": 215,
            },
        )
        assert ok.status_code == 200
        body = ok.json()
        assert body["sent"] is True
        assert body["track_id"] == "abc123"
        assert len(sent_calls) == 1
        assert sent_calls[0]["chat_id"] == 555
        assert sent_calls[0]["title"] == "My Track"
        assert sent_calls[0]["performer"] == "My Artist"
        assert sent_calls[0]["duration"] == 215


def test_favorites_zip_download_packages_available_tracks(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    _enable_telegram_auth(monkeypatch)
    auth = {"Authorization": f"tma {_signed_init_data(42)}"}

    file1 = tmp_path / "one.m4a"
    file1.write_bytes(b"TRACK-ONE-BYTES")
    file2 = tmp_path / "two.mp3"
    file2.write_bytes(b"TRACK-TWO-BYTES")

    async def fake_cached(track_id: str):
        if track_id == "bad_track":
            raise AudioServiceError("unavailable")
        if track_id == "t1":
            return file1
        return file2

    monkeypatch.setattr(api_module, "get_cached_audio_file", fake_cached)

    with TestClient(app) as client:
        assert client.get("/api/favorites/download").status_code == 401
        assert client.get("/api/favorites/download", headers=auth).status_code == 400

        for item in [
            {"track_id": "t1", "title": "First", "artist": "Artist A"},
            {"track_id": "bad_track", "title": "Broken", "artist": "Nobody"},
            {"track_id": "t2", "title": "Second", "artist": "Artist B"},
        ]:
            assert (
                client.post("/api/favorites", headers=auth, json=item).status_code == 200
            )

        zip_resp = client.get("/api/favorites/download", headers=auth)
        assert zip_resp.status_code == 200
        assert zip_resp.headers["content-type"] == "application/zip"
        assert "favorites.zip" in zip_resp.headers["content-disposition"]

        with zipfile.ZipFile(io.BytesIO(zip_resp.content), "r") as zf:
            names = sorted(zf.namelist())
            assert names == ["Artist A - First.m4a", "Artist B - Second.mp3"]
            assert zf.read("Artist A - First.m4a") == b"TRACK-ONE-BYTES"
            assert zf.read("Artist B - Second.mp3") == b"TRACK-TWO-BYTES"


def test_favorites_bulk_telegram_download_progress_retry_and_lock(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    monkeypatch.setattr(api_module, "BULK_TELEGRAM_SEND_DELAY_SECONDS", 0.0)
    _enable_telegram_auth(monkeypatch)
    auth = {"Authorization": f"tma {_signed_init_data(888)}"}

    file_ok = tmp_path / "ok.m4a"
    file_ok.write_bytes(b"GOOD-AUDIO")

    async def fake_cached(track_id: str):
        if track_id == "broken":
            raise AudioServiceError("cannot fetch")
        return file_ok

    monkeypatch.setattr(api_module, "get_cached_audio_file", fake_cached)

    attempts = {"count": 0, "chats": []}
    hold_send = threading.Event()

    class SlowRetryBot:
        async def send_audio(self, **kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                # Simulate Telegram FloodWait -> must retry without failing track.
                class _DummyMethod:
                    __api_method__ = "sendAudio"

                raise TelegramRetryAfter(_DummyMethod(), "retry", retry_after=0)
            if attempts["count"] == 2:
                # Wait briefly until test verifies duplicate launch guard.
                for _ in range(100):
                    if hold_send.is_set():
                        break
                    await asyncio.sleep(0.01)
            attempts["chats"].append((kwargs["chat_id"], kwargs.get("title")))
            return object()

    with TestClient(app) as client:
        # Missing bot -> 503 even before favorites check.
        assert (
            client.post("/api/favorites/download/telegram", headers=auth).status_code
            == 503
        )

        app.state.bot = SlowRetryBot()
        # Empty favorites -> 400.
        assert (
            client.post("/api/favorites/download/telegram", headers=auth).status_code
            == 400
        )

        for item in [
            {"track_id": "ok_1", "title": "Alpha", "artist": "One"},
            {"track_id": "broken", "title": "Dead", "artist": "Two"},
            {"track_id": "ok_2", "title": "Beta", "artist": "Three"},
        ]:
            assert (
                client.post("/api/favorites", headers=auth, json=item).status_code == 200
            )

        started = client.post("/api/favorites/download/telegram", headers=auth)
        assert started.status_code == 200
        start_body = started.json()
        assert start_body["status"] == "running"
        assert start_body["total"] == 3
        assert start_body["already_running"] is False

        # Re-triggering while active must return already_running=True instead of starting a 2nd job.
        duplicate = client.post("/api/favorites/download/telegram", headers=auth)
        assert duplicate.status_code == 200
        assert duplicate.json()["already_running"] is True

        hold_send.set()
        final_status = None
        for _ in range(40):
            st = client.get(
                "/api/favorites/download/telegram/status", headers=auth
            ).json()
            if st["status"] != "running":
                final_status = st
                break
            time.sleep(0.05)

        assert final_status is not None
        assert final_status["status"] == "completed"
        assert final_status["total"] == 3
        assert final_status["processed"] == 3
        assert final_status["sent"] == 2
        assert final_status["failed"] == 1
        assert len(final_status["errors"]) == 1


def test_frontend_surfaces_downloads_and_pagination(tmp_path):
    app = create_app(db_path=tmp_path / "api.db")

    with TestClient(app) as client:
        index = client.get("/app/").text
        script = client.get("/app/app.js").text
        styles = client.get("/app/style.css").text

        assert 'id="trending-more"' in index
        assert 'id="trending-more-btn"' in index
        assert 'id="favorites-download-all"' in index
        assert 'id="full-download"' in index
        assert 'id="app-toast"' in index
        assert re.search(r'\./assets/[0-9a-f]{16}/style\.css"', index)
        assert re.search(r'\./assets/[0-9a-f]{16}/app\.js"', index)
        assert 'id="wave-sentinel"' in index
        assert 'id="wave-more-btn"' in index

        # Expanded player header symmetry: left group holds collapse + download before center status.
        assert 'class="full-player__left"' in index
        left_pos = index.index('class="full-player__left"')
        collapse_pos = index.index('id="collapse-player"')
        dl_pos = index.index('id="full-download"')
        status_pos = index.index('class="full-player__status"')
        actions_pos = index.index('class="full-player__actions"')
        add_pl_pos = index.index('id="full-add-playlist"')
        like_pos = index.index('id="full-like"')
        assert left_pos < collapse_pos < dl_pos < status_pos < actions_pos < add_pl_pos < like_pos

        assert 'id="action-menu"' in index
        assert 'id="action-items"' in index
        assert "track-card__more" in script
        assert "showTrackActions(track)" in script
        assert "/api/trending?offset=" in script
        assert "/api/download" in script
        assert "/api/download/telegram" in script
        assert "/api/favorites/download" in script
        assert "IntersectionObserver" in script

        assert ".track-card__more" in styles
        assert ".favorites-toolbar" in styles
        assert ".trending-more" in styles
        assert ".full-player__left" in styles
        assert "grid-template-columns: minmax(0, 1fr) minmax(0, auto) minmax(0, 1fr);" in styles


def test_download_endpoints_convert_webm_and_opus_to_mp3_and_cleanup(
    tmp_path, monkeypatch
):
    import backend.audio_service as audio_service

    app = create_app(db_path=tmp_path / "api.db")
    _enable_telegram_auth(monkeypatch)
    auth = {"Authorization": f"tma {_signed_init_data(777)}"}

    webm_file = tmp_path / "cached_song.webm"
    webm_file.write_bytes(b"\x1a\x45\xdf\xa3fake-webm")
    opus_file = tmp_path / "cached_song.opus"
    opus_file.write_bytes(b"OggSfake-opus")
    m4a_file = tmp_path / "cached_song.m4a"
    m4a_file.write_bytes(b"\x00\x00\x00\x1cftypM4A \x00\x00\x00\x00m4a-bytes")

    async def fake_cached(track_id: str):
        if track_id == "opus_id":
            return opus_file
        if track_id == "m4a_id":
            return m4a_file
        return webm_file

    temp_outputs = []
    ffmpeg_calls = []

    class SuccessProc:
        returncode = 0

        async def communicate(self):
            return b"", b""

        def kill(self):
            pass

    async def fake_exec(*cmd, **kwargs):
        ffmpeg_calls.append(cmd)
        out_path = audio_service.Path(cmd[-1])
        temp_outputs.append(out_path)
        out_path.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00converted-mp3-data")
        return SuccessProc()

    monkeypatch.setattr(api_module, "get_cached_audio_file", fake_cached)
    monkeypatch.setattr(audio_service.shutil, "which", lambda _name: "ffmpeg")
    monkeypatch.setattr(audio_service.asyncio, "create_subprocess_exec", fake_exec)

    with TestClient(app) as client:
        # 1. Single HTTP download for .webm -> returns MP3 and cleans up temp file.
        dl = client.get(
            "/api/download",
            params={"track_id": "webm_id", "title": "Track One", "artist": "Band"},
        )
        assert dl.status_code == 200
        assert dl.headers["content-type"] == "audio/mpeg"
        assert 'filename="Band - Track One.mp3"' in dl.headers["content-disposition"]
        assert ".webm" not in dl.headers["content-disposition"]
        assert dl.content.startswith(b"ID3")
        assert len(temp_outputs) == 1
        assert not temp_outputs[-1].exists()

        # 2. Single HTTP download for .m4a -> skips ffmpeg cleanly.
        calls_before_m4a = len(ffmpeg_calls)
        dl_m4a = client.get(
            "/api/tracks/m4a_id/download",
            params={"title": "Native M4A", "artist": "Band"},
        )
        assert dl_m4a.status_code == 200
        assert dl_m4a.headers["content-type"] == "audio/mp4"
        assert 'filename="Band - Native M4A.m4a"' in dl_m4a.headers["content-disposition"]
        assert len(ffmpeg_calls) == calls_before_m4a

        # A browser can request a compatible stream for either source format.
        for tid, source in (("webm_id", webm_file), ("m4a_id", m4a_file)):
            native = client.get("/api/stream", params={"track_id": tid})
            assert native.content == source.read_bytes()
            stream = client.get("/api/stream", params={"track_id": tid, "compat": "mp3"})
            assert stream.status_code == 200
            assert stream.headers["content-type"] == "audio/mpeg"
            assert "content-disposition" not in stream.headers
            assert stream.content.startswith(b"ID3")
            assert not temp_outputs[-1].exists()
            assert source.exists()
        assert len(ffmpeg_calls) == calls_before_m4a + 2

        # 3. Single Telegram download for .opus -> sends .mp3 and cleans temp file.
        sent_single = []

        class RecordingBot:
            async def send_audio(self, **kwargs):
                audio_input = kwargs["audio"]
                sent_single.append(
                    {
                        "filename": audio_input.filename,
                        "path": audio_service.Path(audio_input.path),
                        "bytes": audio_service.Path(audio_input.path).read_bytes(),
                    }
                )
                return object()

        app.state.bot = RecordingBot()
        tg_single = client.post(
            "/api/download/telegram",
            headers=auth,
            json={"track_id": "opus_id", "title": "Opus Track", "artist": "Voice"},
        )
        assert tg_single.status_code == 200
        assert tg_single.json()["filename"] == "Voice - Opus Track.mp3"
        assert sent_single[-1]["filename"] == "Voice - Opus Track.mp3"
        assert sent_single[-1]["bytes"].startswith(b"ID3")
        assert not temp_outputs[-1].exists()

        # 4. Bulk ZIP download mixes converted .webm/.opus (.mp3) and native .m4a.
        for item in [
            {"track_id": "webm_id", "title": "Zip Webm", "artist": "A1"},
            {"track_id": "opus_id", "title": "Zip Opus", "artist": "A2"},
            {"track_id": "m4a_id", "title": "Zip M4A", "artist": "A3"},
        ]:
            assert client.post("/api/favorites", headers=auth, json=item).status_code == 200

        zip_resp = client.get("/api/favorites/download", headers=auth)
        assert zip_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(zip_resp.content), "r") as zf:
            names = sorted(zf.namelist())
            assert names == [
                "A1 - Zip Webm.mp3",
                "A2 - Zip Opus.mp3",
                "A3 - Zip M4A.m4a",
            ]
            assert all(not n.endswith((".webm", ".opus")) for n in names)
            assert zf.read("A1 - Zip Webm.mp3").startswith(b"ID3")
            assert zf.read("A2 - Zip Opus.mp3").startswith(b"ID3")
        assert all(not p.exists() for p in temp_outputs)

        # 5. Bulk Telegram download converts .webm/.opus to .mp3 and cleans temp files.
        sent_single.clear()
        monkeypatch.setattr(api_module, "BULK_TELEGRAM_SEND_DELAY_SECONDS", 0.0)
        bulk = client.post("/api/favorites/download/telegram", headers=auth)
        assert bulk.status_code == 200
        for _ in range(40):
            st = client.get(
                "/api/favorites/download/telegram/status", headers=auth
            ).json()
            if st["status"] != "running":
                assert st["status"] == "completed"
                assert st["sent"] == 3
                break
            time.sleep(0.05)
        bulk_filenames = sorted(item["filename"] for item in sent_single)
        assert bulk_filenames == [
            "A1 - Zip Webm.mp3",
            "A2 - Zip Opus.mp3",
            "A3 - Zip M4A.m4a",
        ]
        assert all(not p.exists() for p in temp_outputs)
