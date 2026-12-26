"""End-to-end limits at the ASGI boundary, including long-lived responses."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from backend import request_limits
from backend.api import create_app


def test_player_headers_allow_embedded_telegram_and_audio(tmp_path):
    with TestClient(create_app(db_path=tmp_path / "player.db")) as client:
        for path in ("/app", "/app/", "/app/index.html"):
            page = client.get(path)
            assert page.status_code == 200
            policy = dict(
                rule.strip().split(" ", 1)
                for rule in page.headers["Content-Security-Policy"].split(";")
            )
            assert "https://web.telegram.org" in policy["frame-ancestors"]
            assert "https://telegram.org/js/telegram-web-app.js" in policy["script-src"]
            assert "'unsafe-inline'" not in policy["script-src"]
            assert "'unsafe-eval'" not in policy["script-src"]
            assert "'self'" in policy["media-src"] and "blob:" in policy["media-src"]
            assert policy["object-src"] == "'none'"
        for path in ("/app/app.js", "/api/health", "/api/missing"):
            response = client.get(path)
            assert response.headers["X-Content-Type-Options"] == "nosniff"
            assert response.headers["Referrer-Policy"] == "no-referrer"
            assert "microphone=()" in response.headers["Permissions-Policy"]


def test_rolling_window_recovers_without_restarting(tmp_path, monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: 0.0)
    monkeypatch.setattr(request_limits, "time", clock)
    monkeypatch.setenv("API_REQUESTS_PER_MINUTE", "2")
    with TestClient(create_app(db_path=tmp_path / "limits.db")) as client:
        assert client.get("/api/health").status_code == 200
        clock.monotonic = lambda: 10.1
        assert client.get("/api/health").status_code == 200
        busy = client.get("/api/health")
        assert busy.status_code == 429
        assert busy.headers["Retry-After"] == "50"
        assert busy.headers["X-Content-Type-Options"] == "nosniff"
        assert client.get("/health").status_code == 200
        assert client.get("/app/").status_code == 200
        clock.monotonic = lambda: 60.0
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/health").status_code == 429


def test_large_import_batch_and_normal_post_have_different_limits(tmp_path):
    tracks = [
        {"track_id": f"id{i:09d}", "title": f"Track {i}",
         "thumbnail": "https://i.ytimg.com/" + "a" * 1500}
        for i in range(100)
    ]
    with TestClient(create_app(db_path=tmp_path / "import.db")) as client:
        body = {"user_id": 1, "tracks": tracks}
        assert client.post("/api/favorites", json=body).status_code == 413
        saved = client.post("/api/favorites/import", json=body)
        assert saved.json() == {"added": 100, "existing": 0}
        oversized = b" " * (2 * 1024 * 1024 + 1)
        assert client.post("/api/favorites/import", content=oversized).status_code == 413


@pytest.mark.asyncio
async def test_chunked_request_size_is_checked_before_json_parsing(tmp_path):
    async def chunks():
        yield b" " * (128 * 1024)
        yield b"{}"

    app = create_app(db_path=tmp_path / "chunked.db")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post(
            "/api/favorites", content=chunks(), headers={"Content-Type": "application/json"}
        )
        assert "Content-Length" not in result.request.headers
        assert result.status_code == 413


@pytest.mark.asyncio
async def test_stalled_body_times_out_and_frees_the_slot(tmp_path, monkeypatch):
    monkeypatch.setenv("API_MAX_IN_FLIGHT", "1")
    monkeypatch.setattr(request_limits, "_BODY_TIMEOUT_SECONDS", 0.05)

    async def stalled():
        yield b"{"
        await asyncio.Event().wait()

    app = create_app(db_path=tmp_path / "timeout.db")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await asyncio.wait_for(
            client.post("/api/favorites", content=stalled(), headers={"Content-Type": "application/json"}),
            timeout=3,
        )
        assert result.status_code == 408
        assert (await client.get("/api/missing")).status_code == 404


@pytest.mark.asyncio
async def test_in_flight_slot_held_until_stream_closes(tmp_path, monkeypatch):
    monkeypatch.setenv("API_MAX_IN_FLIGHT", "1")
    app = create_app(db_path=tmp_path / "stream.db")
    started = asyncio.Event()
    release = asyncio.Event()

    @app.get("/api/test-stream")
    async def stream():
        async def chunks():
            yield b"first"
            started.set()
            await release.wait()
            yield b"last"

        return StreamingResponse(chunks(), status_code=206)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        task = asyncio.create_task(client.get("/api/test-stream"))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            busy = await client.get("/api/missing")
            assert busy.status_code == 503
            assert busy.headers["Retry-After"] == "2"
            assert (await client.get("/health")).status_code == 200
        finally:
            release.set()
            result = await task
        assert result.status_code == 206 and result.content == b"firstlast"
        assert (await client.get("/api/test-stream")).status_code == 206
