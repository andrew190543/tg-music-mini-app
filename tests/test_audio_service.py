import asyncio
import json
import time

import httpx
import pytest

import config
from backend import audio_service


def _clear_service_state() -> None:
    audio_service._stream_client = None
    audio_service._stream_client_proxy = None
    audio_service._stream_client_loop = None
    audio_service._stream_info_cache.clear()
    audio_service._deezer_to_yt_cache.clear()
    audio_service._mood_categories_cache.clear()
    with audio_service._thumb_cache_lock:
        audio_service._thumb_cache.clear()
        audio_service._thumb_cache_bytes = 0
        audio_service._thumb_inflight.clear()
    with audio_service._stream_resolve_lock:
        audio_service._stream_resolve_inflight.clear()
    with audio_service._audio_cache_meta_lock:
        audio_service._audio_cache_index.clear()
        audio_service._audio_cache_media_types.clear()
        audio_service._active_cache_paths.clear()
    with audio_service._audio_download_lock:
        audio_service._audio_download_inflight.clear()
    audio_service.reset_audio_service_shutdown()
    audio_service._close_ytmusic_sync()
    audio_service._invalidate_proxy_cache()


@pytest.fixture(autouse=True)
def disposable_shared_stream_client(tmp_path, monkeypatch):
    """Isolate module-level clients, caches, proxy env, and disk cache per test."""
    _clear_service_state()
    monkeypatch.setattr(config, "ENV_PATH", tmp_path / "missing.env")
    monkeypatch.setattr(config, "_ENV_FILE_KEYS", frozenset())
    monkeypatch.setenv("YTDLP_PROXY", "none")
    cache_dir = tmp_path / "audio-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(audio_service, "_audio_cache_dir", lambda: cache_dir)
    yield
    _clear_service_state()


class FakeYDL:
    """Minimal yt-dlp stand-in that records parameters."""

    def __init__(self, params, captured, info):
        captured["params"] = params
        self._captured = captured
        self._info = info

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def extract_info(self, url, download=False):
        self._captured["url"] = url
        self._captured["download"] = download
        return self._info


async def test_search_tracks_refines_query_and_maps_results(monkeypatch):
    captured = {}
    info = {
        "entries": [
            {
                "id": "abc",
                "title": "Song A",
                "uploader": "Uploader A",
                "duration": 215.7,
                "thumbnails": [
                    {"url": "https://img/small.jpg"},
                    {"url": "https://img/large.jpg"},
                ],
            },
            {
                "id": "def",
                "title": "Song B",
                "channel": "Channel B",
                "duration": 240,
                "thumbnail": "https://img/b.jpg",
            },
            {"title": "No id", "duration": 200},
            None,
        ]
    }
    monkeypatch.setattr(audio_service, "_get_ytmusic_sync", lambda: None)
    monkeypatch.setattr(
        audio_service.yt_dlp,
        "YoutubeDL",
        lambda params: FakeYDL(params, captured, info),
    )

    results = await audio_service.search_tracks("  Daft   Punk  ", limit=5)

    assert captured["url"] == "ytsearch30:Daft Punk audio"
    assert captured["download"] is False
    assert captured["params"]["extract_flat"] is True
    assert captured["params"]["quiet"] is True
    assert results == [
        {
            "track_id": "abc",
            "title": "Song A",
            "artist": "Uploader A",
            "duration": 215,
            "thumbnail": "https://img/large.jpg",
        },
        {
            "track_id": "def",
            "title": "Song B",
            "artist": "Channel B",
            "duration": 240,
            "thumbnail": "https://img/b.jpg",
        },
    ]


async def test_search_tracks_filters_live_shorts_and_long_mixes(monkeypatch):
    captured = {}
    info = {
        "entries": [
            {"id": "valid45", "title": "45s", "duration": 45},
            {"id": "valid900", "title": "15m", "duration": 900},
            {"id": "valid215", "title": "Song", "duration": 215},
            {"id": "short44", "title": "Short", "duration": 44},
            {"id": "long901", "title": "Mix", "duration": 901},
            {
                "id": "live_status",
                "title": "Live",
                "duration": 300,
                "live_status": "is_live",
            },
            {
                "id": "is_live",
                "title": "Live 2",
                "duration": 300,
                "is_live": True,
            },
            {"id": "unknown", "title": "Unknown", "duration": None},
            {"id": "zero", "title": "Zero", "duration": 0},
            {"id": "negative", "title": "Negative", "duration": -10},
            {"id": "missing_duration", "title": "Missing"},
            {"title": "No id", "duration": 300},
        ]
    }
    monkeypatch.setattr(audio_service, "_get_ytmusic_sync", lambda: None)
    monkeypatch.setattr(
        audio_service.yt_dlp,
        "YoutubeDL",
        lambda params: FakeYDL(params, captured, info),
    )

    results = await audio_service.search_tracks("music", limit=10)

    assert [track["track_id"] for track in results] == [
        "valid45",
        "valid900",
        "valid215",
    ]
    assert captured["url"] == "ytsearch30:music audio"


@pytest.mark.parametrize(
    "query", ["Song official audio", "Song lyrics", "Song audio"]
)
async def test_search_tracks_does_not_duplicate_music_hint(
    monkeypatch, query
):
    captured = {}
    monkeypatch.setattr(audio_service, "_get_ytmusic_sync", lambda: None)
    monkeypatch.setattr(
        audio_service.yt_dlp,
        "YoutubeDL",
        lambda params: FakeYDL(params, captured, {"entries": []}),
    )

    async def empty_deezer(q, limit):
        return []

    monkeypatch.setattr(
        audio_service, "_deezer_search_tracks", empty_deezer
    )

    assert await audio_service.search_tracks(query, limit=3) == []
    assert captured["url"] == f"ytsearch30:{query}"


async def test_search_tracks_returns_only_the_requested_limit(monkeypatch):
    captured = {}
    info = {
        "entries": [
            {"id": f"id{i}", "title": f"Song {i}", "duration": 200}
            for i in range(10)
        ]
    }
    monkeypatch.setattr(audio_service, "_get_ytmusic_sync", lambda: None)
    monkeypatch.setattr(
        audio_service.yt_dlp,
        "YoutubeDL",
        lambda params: FakeYDL(params, captured, info),
    )

    results = await audio_service.search_tracks("query", limit=3)

    assert [track["track_id"] for track in results] == ["id0", "id1", "id2"]
    assert captured["url"] == "ytsearch30:query audio"


async def test_search_tracks_default_limit_is_15(monkeypatch):
    captured = {}
    monkeypatch.setattr(audio_service, "_get_ytmusic_sync", lambda: None)
    monkeypatch.setattr(
        audio_service.yt_dlp,
        "YoutubeDL",
        lambda params: FakeYDL(params, captured, {"entries": []}),
    )

    async def empty_deezer(q, limit):
        return []

    monkeypatch.setattr(
        audio_service, "_deezer_search_tracks", empty_deezer
    )

    assert await audio_service.search_tracks("query") == []
    assert captured["url"] == "ytsearch30:query audio"


async def test_search_tracks_wraps_ytdlp_errors(monkeypatch):
    class BrokenYDL:
        def __init__(self, params):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def extract_info(self, url, download=False):
            raise RuntimeError("network is down")

    monkeypatch.setattr(audio_service, "_get_ytmusic_sync", lambda: None)
    monkeypatch.setattr(audio_service.yt_dlp, "YoutubeDL", BrokenYDL)

    async def empty_deezer(q, limit):
        return []

    monkeypatch.setattr(
        audio_service, "_deezer_search_tracks", empty_deezer
    )

    with pytest.raises(audio_service.AudioServiceError):
        await audio_service.search_tracks("query")


async def test_search_tracks_uses_ytmusic_primarily_and_falls_back_to_deezer(
    monkeypatch,
):
    class FakeYTM:
        def __init__(self):
            self.calls = []

        def search(self, query, filter=None, limit=20):
            self.calls.append((query, filter, limit))
            return [
                {
                    "videoId": "ytm-remix",
                    "title": "Instant Crush (Remix)",
                    "artists": [{"name": "Daft Punk"}],
                    "duration_seconds": 250,
                    "thumbnails": [
                        {
                            "url": "https://lh3.googleusercontent.com/cover=w60-h60",
                            "width": 60,
                            "height": 60,
                        }
                    ],
                },
                {
                    "videoId": "ytm-orig",
                    "title": "Instant Crush",
                    "artists": [{"name": "Daft Punk - Topic"}],
                    "duration_seconds": 337,
                    "thumbnails": [
                        {
                            "url": "https://lh3.googleusercontent.com/cover=w120-h120",
                            "width": 120,
                            "height": 120,
                        }
                    ],
                },
            ]

    ytm = FakeYTM()
    monkeypatch.setattr(audio_service, "_get_ytmusic_sync", lambda: ytm)

    def fail_ytdlp(params):
        raise AssertionError("yt-dlp must not run when YTMusic succeeds")

    monkeypatch.setattr(audio_service.yt_dlp, "YoutubeDL", fail_ytdlp)

    results = await audio_service.search_tracks("Daft Punk Instant Crush", limit=5)
    assert ytm.calls == [("Daft Punk Instant Crush", "songs", 25)]
    # Original track outranks remix even if listed second by provider.
    assert [t["track_id"] for t in results] == ["ytm-orig", "ytm-remix"]
    assert results[0]["artist"] == "Daft Punk"
    assert results[0]["thumbnail"].endswith("=w1200-h1200")

    # When both YTMusic and yt-dlp fail/return empty, async Deezer fallback answers.
    monkeypatch.setattr(audio_service, "_get_ytmusic_sync", lambda: None)
    monkeypatch.setattr(
        audio_service.yt_dlp,
        "YoutubeDL",
        lambda params: FakeYDL(params, {}, {"entries": []}),
    )

    async def fake_deezer_json(url, *, params=None, timeout=8.0):
        return {
            "data": [
                {
                    "id": 999,
                    "title": "Instant Crush",
                    "artist": {"name": "Daft Punk"},
                    "duration": 337,
                    "album": {
                        "cover_big": "https://cdn-images.dzcdn.net/images/cover/x/500x500-000000-80-0-0.jpg"
                    },
                }
            ]
        }

    monkeypatch.setattr(audio_service, "_deezer_get_json", fake_deezer_json)
    dz_results = await audio_service.search_tracks("Instant Crush", limit=3)
    assert len(dz_results) == 1
    assert dz_results[0]["track_id"] == "deezer:999"
    assert "1000x1000" in dz_results[0]["thumbnail"]


async def test_search_tracks_empty_query_does_not_call_ytdlp(monkeypatch):
    called = False

    def fail_if_called(params):
        nonlocal called
        called = True
        return FakeYDL(params, {}, {})

    monkeypatch.setattr(audio_service.yt_dlp, "YoutubeDL", fail_if_called)

    assert await audio_service.search_tracks("   ") == []
    assert called is False


async def test_get_audio_stream_url_uses_requested_format(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        audio_service.yt_dlp,
        "YoutubeDL",
        lambda params: FakeYDL(
            params, captured, {"url": "https://cdn.example/audio.m4a"}
        ),
    )

    url = await audio_service.get_audio_stream_url("abc123")

    assert url == "https://cdn.example/audio.m4a"
    assert captured["url"] == "https://www.youtube.com/watch?v=abc123"
    assert captured["download"] is False
    assert (
        captured["params"]["format"]
        == "bestaudio[ext=m4a][protocol!*=m3u8][protocol!*=dash]/"
        "bestaudio[ext=webm][protocol!*=m3u8][protocol!*=dash]/"
        "bestaudio[protocol!*=m3u8][protocol!*=dash]/"
        "best[ext=mp4][protocol!*=m3u8][protocol!*=dash]/"
        "best[protocol!*=m3u8][protocol!*=dash]"
    )
    assert captured["params"]["quiet"] is True
    assert captured["params"]["noplaylist"] is True


async def test_get_audio_stream_url_keeps_full_urls(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        audio_service.yt_dlp,
        "YoutubeDL",
        lambda params: FakeYDL(
            params, captured, {"url": "https://cdn.example/audio.m4a"}
        ),
    )

    page_url = "https://soundcloud.com/artist/track"
    await audio_service.get_audio_stream_url(page_url)

    assert captured["url"] == page_url


async def test_get_audio_stream_url_falls_back_to_formats(monkeypatch):
    captured = {}
    info = {
        "formats": [
            {
                "url": "https://cdn.example/audio.webm",
                "acodec": "opus",
                "ext": "webm",
            },
            {
                "url": "https://cdn.example/audio.m4a",
                "acodec": "mp4a",
                "ext": "m4a",
            },
        ]
    }
    monkeypatch.setattr(
        audio_service.yt_dlp,
        "YoutubeDL",
        lambda params: FakeYDL(params, captured, info),
    )

    url = await audio_service.get_audio_stream_url("abc123")

    assert url == "https://cdn.example/audio.m4a"


async def test_get_audio_stream_url_raises_without_direct_url(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        audio_service.yt_dlp,
        "YoutubeDL",
        lambda params: FakeYDL(params, captured, {"title": "No stream"}),
    )

    with pytest.raises(audio_service.AudioServiceError):
        await audio_service.get_audio_stream_url("abc123")

    with pytest.raises(ValueError, match="track_id"):
        await audio_service.get_audio_stream_url("   ")


async def test_get_cached_audio_file_downloads_once(tmp_path, monkeypatch):
    calls = {"n": 0}

    async def fake_resolve(track_id, *, force_refresh=False):
        calls["n"] += 1
        return audio_service.ResolvedStreamInfo(url="https://cdn.example/audio"), False

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"audio-bytes")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def fake_stream_client():
        return client

    monkeypatch.setattr(audio_service, "_resolve_stream_info", fake_resolve)
    monkeypatch.setattr(audio_service, "_get_stream_client", fake_stream_client)
    monkeypatch.setattr(audio_service, "_audio_cache_dir", lambda: tmp_path)

    try:
        first = await audio_service.get_cached_audio_file("cachetest1")
        second = await audio_service.get_cached_audio_file("cachetest1")
    finally:
        await client.aclose()

    assert first == second
    assert first.is_file()
    assert first.read_bytes() == b"audio-bytes"
    # The CDN is hit only once; the second call is a pure disk hit.
    assert calls["n"] == 1


async def test_get_cached_audio_file_returns_actual_detected_extension(
    tmp_path, monkeypatch
):
    async def fake_resolve(track_id, *, force_refresh=False):
        return (
            audio_service.ResolvedStreamInfo(
                url="https://cdn.example/stream/no-ext-hint"
            ),
            False,
        )

    webm_bytes = b"\x1a\x45\xdf\xa3" + b"opus-payload"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=webm_bytes)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def fake_stream_client():
        return client

    monkeypatch.setattr(audio_service, "_resolve_stream_info", fake_resolve)
    monkeypatch.setattr(audio_service, "_get_stream_client", fake_stream_client)
    monkeypatch.setattr(audio_service, "_audio_cache_dir", lambda: tmp_path)

    try:
        saved = await audio_service.get_cached_audio_file("webm-no-hint")
    finally:
        await client.aclose()

    assert saved.suffix == ".webm"
    assert saved.is_file()
    assert saved.read_bytes() == webm_bytes
    assert audio_service.audio_media_type_for(saved) == "audio/webm"


async def test_get_cached_audio_file_requires_track_id():
    with pytest.raises(ValueError, match="track_id"):
        await audio_service.get_cached_audio_file("   ")


async def test_get_cached_audio_file_coalesces_concurrent_waiters_and_cancels_when_empty(
    tmp_path, monkeypatch
):
    resolve_calls = {"n": 0}
    started = asyncio.Event()
    proceed = asyncio.Event()
    download_cancelled = asyncio.Event()

    async def fake_resolve(track_id, *, force_refresh=False):
        resolve_calls["n"] += 1
        return (
            audio_service.ResolvedStreamInfo(
                url="https://rr1---sn-test.googlevideo.com/videoplayback?id=1"
            ),
            False,
        )

    async def fake_download(
        track_id,
        stream_info,
        destination,
        *,
        allow_url_refresh=False,
        cache_key=None,
        protect_path=None,
        total_timeout=100.0,
    ):
        started.set()
        try:
            await proceed.wait()
        except asyncio.CancelledError:
            download_cancelled.set()
            raise
        destination.write_bytes(b"\x1a\x45\xdf\xa3" + b"shared-payload")
        return destination, False

    monkeypatch.setattr(audio_service, "_resolve_stream_info", fake_resolve)
    monkeypatch.setattr(audio_service, "_download_audio_to_cache", fake_download)
    monkeypatch.setattr(audio_service, "_audio_cache_dir", lambda: tmp_path)

    t1 = asyncio.create_task(audio_service.get_cached_audio_file("shared1"))
    await started.wait()
    t2 = asyncio.create_task(audio_service.get_cached_audio_file("shared1"))
    await asyncio.sleep(0)

    # Cancelling one waiter keeps the shared flight alive for the remaining waiter.
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1
    assert not download_cancelled.is_set()

    proceed.set()
    saved = await t2
    assert saved.is_file()
    assert resolve_calls["n"] == 1

    # When the sole waiter cancels, the in-flight download is cancelled immediately.
    started.clear()
    proceed.clear()
    download_cancelled.clear()
    t3 = asyncio.create_task(audio_service.get_cached_audio_file("shared2"))
    await started.wait()
    t3.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t3
    await asyncio.wait_for(download_cancelled.wait(), timeout=1.0)


async def test_download_range_stream_uses_512k_chunks_and_retries_stalled_read(
    tmp_path, monkeypatch
):
    payload = b"ftypM4A " + (b"x" * (600 * 1024))
    seen_ranges = []
    seen_connections = []
    calls = {"n": 0}

    class StalledThenFullStream(httpx.AsyncByteStream):
        def __init__(self, data, stall: bool):
            self._data = data
            self._stall = stall

        async def __aiter__(self):
            if self._stall:
                await asyncio.sleep(0.4)
            yield self._data

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        range_hdr = request.headers.get("range", "")
        seen_ranges.append(range_hdr)
        seen_connections.append(request.headers.get("connection"))
        start = 0
        end = len(payload) - 1
        if range_hdr.startswith("bytes="):
            raw_start, raw_end = range_hdr[6:].split("-", 1)
            start = int(raw_start)
            if raw_end:
                end = min(int(raw_end), len(payload) - 1)
        slice_bytes = payload[start : end + 1]
        stall = calls["n"] == 1
        return httpx.Response(
            206,
            headers={
                "Content-Range": f"bytes {start}-{end}/{len(payload)}",
                "Content-Length": str(len(slice_bytes)),
            },
            stream=StalledThenFullStream(slice_bytes, stall=stall),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def fake_stream_client():
        return client

    monkeypatch.setattr(audio_service, "_get_stream_client", fake_stream_client)
    monkeypatch.setattr(audio_service, "_RANGE_CHUNK_READ_TIMEOUT_SECONDS", 0.08)

    dest = tmp_path / "track.m4a"
    info = audio_service.ResolvedStreamInfo(
        url="https://rr1---sn-test.googlevideo.com/videoplayback?id=1"
    )
    try:
        saved = await audio_service._download_range_stream_once(
            "yt-chunk-test", info, dest, timeout=5.0
        )
    finally:
        await client.aclose()

    assert saved.read_bytes() == payload
    assert seen_ranges[0] == f"bytes=0-{512 * 1024 - 1}"
    assert seen_connections[0] != "close"
    assert seen_connections[1] == "close"


async def test_request_shutdown_aborts_inflight_download_without_ytdlp_fallback(
    tmp_path, monkeypatch
):
    ytdlp_called = {"flag": False}
    started = asyncio.Event()

    async def fake_resolve(track_id, *, force_refresh=False):
        return (
            audio_service.ResolvedStreamInfo(
                url="https://rr1---sn-test.googlevideo.com/videoplayback?id=1"
            ),
            False,
        )

    class HangStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            await asyncio.sleep(10.0)
            yield b"late"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=HangStream())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def fake_stream_client():
        return client

    async def fake_ytdlp(*args, **kwargs):
        ytdlp_called["flag"] = True
        raise AssertionError("yt-dlp fallback must not run during shutdown")

    monkeypatch.setattr(audio_service, "_resolve_stream_info", fake_resolve)
    monkeypatch.setattr(audio_service, "_get_stream_client", fake_stream_client)
    monkeypatch.setattr(audio_service, "_download_via_ytdlp", fake_ytdlp)
    monkeypatch.setattr(audio_service, "_audio_cache_dir", lambda: tmp_path)

    task = asyncio.create_task(audio_service.get_cached_audio_file("deezer:999"))
    await started.wait()
    audio_service.request_audio_service_shutdown()
    try:
        with pytest.raises(audio_service.AudioServiceError):
            await asyncio.wait_for(task, timeout=2.0)
    finally:
        audio_service.reset_audio_service_shutdown()
        await client.aclose()

    assert ytdlp_called["flag"] is False


async def test_request_shutdown_does_not_deadlock_when_lock_contended():
    """Calling request_audio_service_shutdown while a lock is held never blocks."""
    cancel_event = audio_service.threading.Event()
    audio_service._active_ytdlp_cancel_events.add(cancel_event)
    held = audio_service._executor_lock.acquire(blocking=False)
    assert held is True
    try:
        audio_service.request_audio_service_shutdown()
        assert audio_service.is_audio_service_shutting_down() is True
    finally:
        audio_service._executor_lock.release()

    # Yield to the event loop so the scheduled retry runs and sets cancel_event.
    await asyncio.sleep(0)
    try:
        assert cancel_event.is_set() is True
    finally:
        audio_service._active_ytdlp_cancel_events.discard(cancel_event)
        audio_service.reset_audio_service_shutdown()


async def test_shared_stream_client_is_reused_across_calls():
    await audio_service.close_stream_client()
    first = await audio_service._get_stream_client()
    second = await audio_service._get_stream_client()

    # Same process-wide client instance, still open for further streams.
    assert first is second
    assert first.is_closed is False

    await audio_service.close_stream_client()
    # Closing twice is safe and the next call creates a fresh client.
    assert audio_service._stream_client is None
    await audio_service.close_stream_client()


# ------------------------------------------------------------------ trending


class MultiSearchYDL:
    """yt-dlp stand-in answering each queried URL from a lookup table."""

    def __init__(self, responses, queries):
        self._responses = responses
        self._queries = queries

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def extract_info(self, url, download=False):
        if url not in self._responses:
            raise AssertionError(f"Unexpected search url: {url}")
        self._queries.append(url)
        return self._responses[url]


class FakeChartResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self._status_code = status_code

    def raise_for_status(self):
        if self._status_code >= 400:
            raise RuntimeError(f"HTTP {self._status_code}")

    def json(self):
        return self._payload


class FakeChartClient:
    """Sync httpx-like stand-in for the Yandex/Deezer chart HTTP calls."""

    def __init__(self, responses):
        self._responses = responses
        self.requested_urls = []
        self.closed = False

    def get(self, url, headers=None):
        self.requested_urls.append(url)
        payload, status = self._responses.get(url, ({}, 404))
        return FakeChartResponse(payload, status)

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


@pytest.fixture(autouse=True)
def fresh_trending_cache():
    audio_service.TRENDING_CACHE["tracks"] = []
    audio_service.TRENDING_CACHE["updated_at"] = 0.0
    audio_service.TRENDING_CACHE["empty_at"] = 0.0
    audio_service.TRENDING_REFRESH_TASK = None
    yield
    audio_service.TRENDING_CACHE["tracks"] = []
    audio_service.TRENDING_CACHE["updated_at"] = 0.0
    audio_service.TRENDING_CACHE["empty_at"] = 0.0
    audio_service.TRENDING_REFRESH_TASK = None


def test_is_trending_track_rejects_compilations_and_conference_lengths():
    def entry(**kwargs):
        base = {"videoId": "x", "title": "Song", "duration_seconds": 200}
        base.update(kwargs)
        return base

    def parse(item):
        return audio_service._ytmusic_item_to_track(
            item,
            min_seconds=audio_service.TRENDING_MIN_TRACK_SECONDS,
            max_seconds=audio_service.TRENDING_MAX_TRACK_SECONDS,
            allow_missing_duration=False,
        )

    assert parse(entry()) is not None
    assert parse(entry(duration_seconds=90)) is not None
    assert parse(entry(duration_seconds=360)) is not None

    assert parse(entry(duration_seconds=89)) is None
    assert parse(entry(duration_seconds=361)) is None
    assert parse(entry(title="Summer Mix 2026")) is None
    assert parse(entry(title="Best Compilation of Hits")) is None
    assert parse(entry(title="Hits 1 Hour")) is None
    assert parse(entry(title="Non-Stop Party")) is None
    assert parse(entry(title="Song Live Version")) is None
    assert parse(entry(duration_seconds=None)) is None
    assert parse(entry(duration_seconds=3600, title="Long Stream")) is None
    assert parse(entry(podcast={"name": "Pod"}, duration_seconds=200)) is None


async def test_trending_stage1_maps_yandex_chart_to_youtube_ids(monkeypatch):
    """YTMusic chart playlists unwrap to YouTube tracks and top up from Deezer chart."""
    ytm_calls = []

    def fake_ytm_call(method_name, *args, **kwargs):
        ytm_calls.append((method_name, args, kwargs))
        if method_name == "get_charts":
            return {
                "videos": [
                    {"title": "Daily Top Music Videos", "playlistId": "PL_CHART_1"}
                ]
            }
        if method_name == "get_playlist":
            return {
                "tracks": [
                    {
                        "videoId": "yt_one",
                        "title": "Песня Один",
                        "artists": [{"name": "Артист Один - Topic"}],
                        "duration_seconds": 199,
                        "thumbnails": [{"url": "https://img/one.jpg"}],
                    },
                    {
                        "videoId": "yt_two",
                        "title": "Песня Два",
                        "artists": [{"name": "Артист Два"}],
                        "duration_seconds": 300,
                    },
                    {"videoId": "bad_short", "title": "Short", "duration_seconds": 30},
                ]
            }
        return None

    async def fake_deezer_json(url, *, params=None, timeout=8.0):
        assert url == "https://api.deezer.com/chart"
        return {
            "tracks": {
                "data": [
                    {
                        "id": 201,
                        "title": "Deezer Hit",
                        "artist": {"name": "Deezer Artist"},
                        "duration": 210,
                        "album": {
                            "cover_big": "https://cdn-images.dzcdn.net/images/cover/a/500x500-000000-80-0-0.jpg"
                        },
                    }
                ]
            }
        }

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_ytm_call)
    monkeypatch.setattr(audio_service, "_deezer_get_json", fake_deezer_json)
    monkeypatch.setattr(audio_service.random, "shuffle", lambda items: None)
    monkeypatch.setattr(audio_service.time, "time", lambda: 0.0)

    tracks = await audio_service.get_trending_tracks(limit=20)

    assert [track["track_id"] for track in tracks] == [
        "yt_one",
        "yt_two",
        "deezer:201",
    ]
    assert tracks[0]["artist"] == "Артист Один"
    assert tracks[0]["duration"] == 199
    assert tracks[0]["thumbnail"] == "https://img/one.jpg"
    assert "1000x1000" in tracks[2]["thumbnail"]
    assert any(call[0] == "get_playlist" for call in ytm_calls)


async def test_trending_falls_back_to_pooled_search(tmp_path, monkeypatch):
    """When YTMusic fails, trending falls back to Deezer chart and then disk snapshot."""
    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", lambda *a, **kw: None)

    async def fake_deezer_json(url, *, params=None, timeout=8.0):
        return {
            "tracks": {
                "data": [
                    {
                        "id": 101 + i,
                        "title": f"Popular Song {i}",
                        "artist": {"name": f"Popular Artist {i}"},
                        "duration": 210,
                    }
                    for i in range(4)
                ]
            }
        }

    monkeypatch.setattr(audio_service, "_deezer_get_json", fake_deezer_json)

    tracks = await audio_service.get_trending_tracks(limit=3)
    assert len(tracks) == 3
    assert all(t["track_id"].startswith("deezer:") for t in tracks)

    # Snapshot was persisted on disk; reset in-memory cache and fail live sources.
    snapshot_file = audio_service._trending_snapshot_path()
    assert snapshot_file.is_file()
    audio_service.TRENDING_CACHE["tracks"] = []
    audio_service.TRENDING_CACHE["updated_at"] = 0.0
    audio_service.TRENDING_CACHE["empty_at"] = 0.0

    async def failing_deezer(*args, **kwargs):
        raise RuntimeError("deezer down")

    monkeypatch.setattr(audio_service, "_deezer_get_json", failing_deezer)
    from_snapshot = await audio_service.get_trending_tracks(limit=2)
    assert len(from_snapshot) == 2
    assert {t["track_id"] for t in from_snapshot} <= {
        t["track_id"] for t in json.loads(snapshot_file.read_text(encoding="utf-8"))
    }


def _fake_refresh_writer(tracks, calls=None):
    """Build a ``_refresh_trending_cache`` stand-in that persists to cache."""

    async def fake_refresh(limit):
        if calls is not None:
            calls.append(limit)
        if not tracks:
            return []
        audio_service.TRENDING_CACHE["tracks"] = list(tracks)
        audio_service.TRENDING_CACHE["updated_at"] = (
            audio_service.time.monotonic()
        )
        return tracks

    return fake_refresh


async def test_trending_cache_is_used_within_ttl(monkeypatch):
    calls = []
    tracks = [
        {
            "track_id": "t1",
            "title": "T",
            "artist": "A",
            "duration": 200,
            "thumbnail": None,
        }
    ]
    monkeypatch.setattr(
        audio_service, "_refresh_trending_cache", _fake_refresh_writer(tracks, calls)
    )

    first = await audio_service.get_trending_tracks()
    second = await audio_service.get_trending_tracks(limit=20)

    assert first == second
    assert first[0]["track_id"] == "t1"
    assert len(calls) == 1  # the second request was a pure cache hit


async def test_trending_stale_cache_served_while_refresh_runs(monkeypatch):
    """stale-while-revalidate: an expired cache must answer instantly.

    Regression for the tunnel-timeout bug: previously the whole network
    refresh chain ran while holding the caller, so concurrent /api/trending
    requests waited dozens of seconds and died at the tunnel.
    """
    refresh_started = asyncio.Event()
    refresh_done = asyncio.Event()

    async def slow_refresh(limit):
        refresh_started.set()
        await asyncio.sleep(0.3)
        tracks = [
            {
                "track_id": "refreshed",
                "title": "T",
                "artist": "A",
                "duration": 200,
                "thumbnail": None,
            }
        ]
        audio_service.TRENDING_CACHE["tracks"] = tracks
        audio_service.TRENDING_CACHE["updated_at"] = (
            audio_service.time.monotonic()
        )
        refresh_done.set()
        return tracks

    monkeypatch.setattr(
        audio_service, "_refresh_trending_cache", slow_refresh
    )

    audio_service.TRENDING_CACHE["tracks"] = [
        {
            "track_id": "stale",
            "title": "T",
            "artist": "A",
            "duration": 200,
            "thumbnail": None,
        }
    ]
    audio_service.TRENDING_CACHE["updated_at"] = (
        audio_service.time.monotonic()
        - audio_service.TRENDING_CACHE_TTL_SECONDS
        - 1
    )

    started = time.monotonic()
    served = await audio_service.get_trending_tracks()
    assert served[0]["track_id"] == "stale"
    assert time.monotonic() - started < 0.2  # did not wait for the refresh

    await asyncio.sleep(0)  # let the scheduled refresh task start
    assert refresh_started.is_set()
    await asyncio.wait_for(refresh_done.wait(), timeout=2.0)
    assert audio_service.TRENDING_CACHE["tracks"][0]["track_id"] == "refreshed"


async def test_trending_cache_refreshes_after_ttl(monkeypatch):
    calls = []
    clock = {"value": 1000.0}

    async def fake_refresh(limit):
        calls.append(limit)
        tracks = [
            {
                "track_id": "t1",
                "title": "T",
                "artist": "A",
                "duration": 200,
                "thumbnail": None,
            }
        ]
        audio_service.TRENDING_CACHE["tracks"] = tracks
        audio_service.TRENDING_CACHE["updated_at"] = clock["value"]
        return tracks

    monkeypatch.setattr(audio_service.time, "monotonic", lambda: clock["value"])
    monkeypatch.setattr(
        audio_service, "_refresh_trending_cache", fake_refresh
    )

    await audio_service.get_trending_tracks()
    await audio_service.get_trending_tracks()
    assert len(calls) == 1

    # Advance past the TTL: serve stale at once, refresh in the background.
    clock["value"] += audio_service.TRENDING_CACHE_TTL_SECONDS + 1
    stale = await audio_service.get_trending_tracks()
    assert stale[0]["track_id"] == "t1"
    await asyncio.sleep(0)  # let the background refresh actually run
    assert len(calls) == 2


async def test_trending_keeps_previous_cache_when_refresh_fails(monkeypatch):
    calls = []

    async def fake_refresh(limit):
        calls.append(limit)
        if len(calls) == 1:
            tracks = [
                {
                    "track_id": "cached",
                    "title": "T",
                    "artist": "A",
                    "duration": 200,
                    "thumbnail": None,
                }
            ]
            audio_service.TRENDING_CACHE["tracks"] = tracks
            audio_service.TRENDING_CACHE["updated_at"] = (
                audio_service.time.monotonic()
            )
            return tracks
        # A failed refresh leaves the previous cache untouched.
        return []

    monkeypatch.setattr(
        audio_service, "_refresh_trending_cache", fake_refresh
    )

    first = await audio_service.get_trending_tracks()
    audio_service.TRENDING_CACHE["updated_at"] = (
        audio_service.time.monotonic()
        - audio_service.TRENDING_CACHE_TTL_SECONDS
        - 1
    )
    second = await audio_service.get_trending_tracks()
    await asyncio.sleep(0)  # let the (failing) background refresh finish

    # A failed refresh keeps serving the previous (stale) list instead of
    # returning an empty trending screen.
    assert first[0]["track_id"] == "cached"
    assert second == first
    assert len(calls) == 2
    assert audio_service.TRENDING_CACHE["tracks"][0]["track_id"] == "cached"


async def test_trending_limits_are_sane(monkeypatch):
    captured = []

    async def fake_refresh(limit):
        captured.append(limit)
        return [
            {
                "track_id": f"t{i}",
                "title": f"Song {i}",
                "artist": f"Artist {i}",
                "duration": 200,
                "thumbnail": "",
            }
            for i in range(limit)
        ]

    monkeypatch.setattr(
        audio_service, "_refresh_trending_cache", fake_refresh
    )

    small = await audio_service.get_trending_tracks(limit=3)
    assert len(small) == 3
    await audio_service.get_trending_tracks(limit=1000)
    bad = await audio_service.get_trending_tracks(limit="bad")
    assert len(bad) == 20
    assert captured == [
        audio_service.TRENDING_CACHE_POOL_SIZE,
        audio_service.MAX_SEARCH_RESULTS,
        audio_service.TRENDING_CACHE_POOL_SIZE,
    ]


async def test_trending_empty_result_cooldown_holds(monkeypatch):
    """A failed/empty refresh records a cooldown: no upstream hammering."""
    ytm_calls = []
    deezer_calls = []

    def fake_ytm_call(method_name, *args, **kwargs):
        ytm_calls.append(method_name)
        return None

    async def fake_deezer_json(url, *, params=None, timeout=8.0):
        deezer_calls.append(url)
        return {}

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_ytm_call)
    monkeypatch.setattr(audio_service, "_deezer_get_json", fake_deezer_json)

    first = await audio_service.get_trending_tracks()
    assert first == []

    ytm_after_first = len(ytm_calls)
    deezer_after_first = len(deezer_calls)

    second = await audio_service.get_trending_tracks()
    assert second == []
    # The cooldown is honored: no new YTMusic or Deezer calls were issued.
    assert len(ytm_calls) == ytm_after_first
    assert len(deezer_calls) == deezer_after_first
