import asyncio
import hashlib
import hmac
import itertools
import json
import time
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

import backend.api as api_module
from backend.api import create_app
from backend.audio_service import AudioServiceError

AUTH_BOT_TOKEN = "7000000000:AAExampleTokenForTests"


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
        assert "./app.js" in index.text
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
        assert cors.headers["access-control-allow-origin"] == "*"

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
    monkeypatch.setattr(api_module, "get_bot_token", lambda: AUTH_BOT_TOKEN)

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
    track_a = {"user_id": 42, "track_id": "yt:a", "title": "Song A", "artist": "A"}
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
    monkeypatch.setattr(api_module, "get_bot_token", lambda: AUTH_BOT_TOKEN)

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
        return [
            {
                "track_id": f"chart-{index}",
                "title": f"Chart {index}",
                "artist": "Chart",
                "duration": 180,
                "thumbnail": "",
            }
            for index in range(limit)
        ]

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

        async def empty_trending(limit: int):
            return []

        monkeypatch.setattr(api_module, "get_wave_by_mood", failing_mood)
        monkeypatch.setattr(api_module, "get_trending_tracks", empty_trending)
        broken = client.get("/api/wave/mood", params={"vibe": "sad"})
        assert broken.status_code == 502


def test_wave_personalized_uses_favorites_and_fallback(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    calls: dict = {}

    async def fake_personalized(favorites, limit: int):
        calls["favorites"] = [track.get("track_id") for track in favorites]
        calls["limit"] = limit
        if not favorites:
            # No taste profile: the empty result triggers the API-level
            # graceful fallback to the trending chart.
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
        return [
            {
                "track_id": f"chart-{index}",
                "title": f"Chart {index}",
                "artist": "Chart",
                "duration": 180,
                "thumbnail": "",
            }
            for index in range(limit)
        ]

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

        # The service returned nothing for this user (no favorites): the
        # graceful trending-chart fallback keeps the wave playable.
        other_user = client.get(
            "/api/wave/personalized", params={"limit": 5, "user_id": 43}
        )
        assert other_user.status_code == 200, other_user.text
        assert other_user.json()[0]["track_id"] == "chart-0"
        assert len(other_user.json()) == 5

    # The database file exists.
    assert (tmp_path / "api.db").is_file()


def test_wave_personalized_soft_user_id_never_422(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / "api.db")
    seen: list = []

    async def fake_personalized(favorites, limit: int):
        seen.append(list(favorites))
        return []

    async def fake_trending(limit: int):
        return [
            {
                "track_id": f"chart-{index}",
                "title": f"Chart {index}",
                "artist": "Chart",
                "duration": 180,
                "thumbnail": "",
            }
            for index in range(limit)
        ]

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
            assert len(response.json()) == 4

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
        return [
            {
                "track_id": f"chart-{index}",
                "title": f"Chart {index}",
                "artist": "Chart",
                "duration": 180,
                "thumbnail": "",
            }
            for index in range(limit)
        ]

    monkeypatch.setattr(api_module, "get_bot_token", lambda: AUTH_BOT_TOKEN)
    monkeypatch.setattr(api_module, "get_auth_mode", lambda: "auto")
    monkeypatch.setattr(api_module, "get_trending_tracks", fake_trending)
    monkeypatch.setattr(api_module, "get_wave_personalized", fake_personalized)

    with TestClient(app) as client:
        # Strict initData mode: an unsigned request (even claiming a
        # foreign user_id) is not rejected with 401/422 — the side effect
        # (building a taste profile from someone else's favourites) is
        # simply skipped and the chart covers the answer.
        anon = client.get(
            "/api/wave/personalized", params={"limit": 5, "user_id": 999}
        )
        assert anon.status_code == 200
        assert len(anon.json()) == 5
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
                    {"playlistId": "PL-1"},
                    {"playlistId": "PL-2"},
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

        async def empty_deezer(*args, **kwargs):
            return []

        monkeypatch.setattr(
            audio_service, "_fetch_deezer_mood_radio_tracks", empty_deezer
        )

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


def test_personal_wave_refills_from_detected_vibe(monkeypatch):
    """Watch-playlist tracks extract singular 'thumbnail' lists and top up via mood wave."""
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
    assert len(tracks) == 2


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


def test_personal_wave_empty_favorites_uses_trending_mix(monkeypatch):
    """No likes -> trending + mood top-up; search history queries seed watch radio."""
    from backend import audio_service

    trending_calls: list[int] = []
    mood_calls: list[str] = []

    async def fake_trending(limit=20):
        trending_calls.append(limit)
        return [
            {
                "track_id": f"trend-{i}",
                "title": f"Trend {i}",
                "artist": f"Trend Artist {i}",
                "duration": 180,
                "thumbnail": "",
            }
            for i in range(5)
        ]

    async def fake_mood(vibe, limit=15):
        mood_calls.append(vibe)
        return [
            {
                "track_id": f"mood-{vibe}-{i}",
                "title": f"Mood {vibe} {i}",
                "artist": f"Mood Artist {vibe} {i}",
                "duration": 180,
                "thumbnail": "",
            }
            for i in range(4)
        ]

    monkeypatch.setattr(audio_service, "get_trending_tracks", fake_trending)
    monkeypatch.setattr(audio_service, "get_wave_by_mood", fake_mood)

    tracks = asyncio.run(audio_service.get_wave_personalized([], limit=15))
    assert len(tracks) == 15
    assert trending_calls
    assert mood_calls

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
    api_module._search_limiter._hits.clear()
    try:
        with TestClient(app) as client:
            headers = {"x-test-rate-limit": "1"}
            for _ in range(api_module._search_limiter.max_requests):
                r = client.get("/api/search", params={"q": "test"}, headers=headers)
                assert r.status_code == 200
            blocked = client.get("/api/search", params={"q": "test"}, headers=headers)
            assert blocked.status_code == 429
    finally:
        api_module._search_limiter._hits.clear()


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
        "get_trending_tracks",
        lambda limit=20: asyncio.sleep(0, result=[]),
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
