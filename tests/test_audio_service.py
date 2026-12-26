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
    audio_service._stream_access_cache.clear()
    audio_service._deezer_to_yt_cache.clear()
    audio_service._mood_categories_cache.clear()
    audio_service._mood_playlist_ids_cache.clear()
    audio_service._mood_playlist_tracks_cache.clear()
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


async def test_shared_video_with_playlist_resolves_track_metadata(monkeypatch):
    captured = {}
    url = "https://music.youtube.com/watch?v=ewGcdVRVsyQ&list=RDAMVMewGcdVRVsyQ"
    info = {
        "id": "ewGcdVRVsyQ",
        "title": "Es Eskaliert",
        "uploader": "rtx_qp",
        "duration": 164,
        "thumbnail": "https://img.example/cover.jpg",
    }
    monkeypatch.setattr(
        audio_service.yt_dlp,
        "YoutubeDL",
        lambda params: FakeYDL(params, captured, info),
    )

    tracks = await audio_service.search_tracks(url, limit=50)

    assert captured["url"] == url
    assert captured["params"]["extract_flat"] == "in_playlist"
    assert captured["params"]["noplaylist"] is True
    assert captured["download"] is False
    assert tracks == [{
        "track_id": info["id"],
        "title": info["title"],
        "artist": info["uploader"],
        "duration": info["duration"],
        "thumbnail": info["thumbnail"],
    }]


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


@pytest.mark.parametrize(
    ("raw", "count"),
    [
        ("1.9B", 1_900_000_000), ("4,2 млн просмотров", 4_200_000),
        ("1\xa0234\xa0567", 1_234_567), ("2.7K views", 2_700),
        ("3,201", 3_201), (0, 0), (False, None), ("unknown", None), (None, None),
    ],
)
def test_search_reads_view_counts(raw, count):
    assert audio_service._parse_search_count(raw) == count


async def test_artist_search_sorts_collaborations_before_limit_and_keeps_unknowns(monkeypatch):
    calls = []

    def fake_search(method, query, filter, limit):
        calls.append(filter)
        return [
            {"videoId": tid, "artists": [{"name": a} for a in artists],
             "title": title, "views": views, "duration_seconds": 200}
            for tid, artists, title, views in [
                ("low", ["Кино"], "Альбом", "99K"),
                ("other", ["Другой"], "Кино", "8B"),
                ("no-count", ["Кино"], "Новинка", None),
                ("mid", ["Кино"], "Рассвет", "2,3 млн"),
                ("hit", ["Гость", "Кино"], "Ночь", "123M"),
            ]
        ]

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_search)
    top = await audio_service.search_tracks("кино", limit=2)
    assert [t["view_count"] for t in top] == [123_000_000, 2_300_000]
    all_tracks = await audio_service.search_tracks("КИНО", limit=5)
    assert [t["track_id"] for t in all_tracks] == ["hit", "mid", "low", "no-count", "other"]
    assert calls == ["songs", "songs"]


async def test_fallback_search_uses_public_views_or_deezer_rank(monkeypatch):
    entries = [
        {"id": "small", "artist": "Nova", "title": "First", "duration": 200, "view_count": 45},
        {"id": "large", "artist": "Nova", "title": "Second", "duration": 200, "view_count": 900},
    ]
    monkeypatch.setattr(
        audio_service.yt_dlp, "YoutubeDL", lambda params: FakeYDL(params, {}, {"entries": entries})
    )
    results = audio_service._search_yt_tracks_sync("Nova", 1)
    assert results[0]["track_id"] == "large"

    async def fake_deezer(*args, **kwargs):
        return {"data": [
            {"id": i, "artist": {"name": "Nova"}, "title": str(i), "rank": rank}
            for i, rank in ((1, 200), (2, 900))
        ]}

    monkeypatch.setattr(audio_service, "_deezer_get_json", fake_deezer)
    results = await audio_service._deezer_search_tracks("Nova", 1)
    assert results[0]["track_id"] == "deezer:2"
    assert "view_count" not in results[0]


def test_popularity_does_not_override_requested_song_or_version():
    original = {"artist": "Nova", "title": "Light", "view_count": 700}
    lesser = {**original, "view_count": 55}
    hit = {"artist": "Nova", "title": "Morning", "view_count": 10_000_000}
    remix = {"artist": "Nova", "title": "Light (Remix)", "view_count": 500_000}
    tracks = [hit, remix, lesser, original]
    assert audio_service._rank_search_tracks(tracks, "Nova Light")[:2] == [original, lesser]
    assert audio_service._rank_search_tracks(tracks, "Nova Light remix")[0] == remix
    upload = {"artist": "The Show", "title": "The Band - Lights", "view_count": 200_000}
    song = {"artist": "The Band", "title": "Lights", "view_count": 200}
    assert audio_service._rank_search_tracks([upload, song], "The Band Ligts")[0] == song


@pytest.mark.parametrize("query", ["Nova Lights", "Lights Nova", "Nova — Lights"])
def test_search_prioritizes_credits_and_keeps_all_results(query):
    tracks = [
        {"artist": "Nova", "title": "Lights (Remix)"},
        {"artist": "Nova, The Moon", "title": "Lights (feat. The Moon)"},
        {"artist": "Faraway", "title": "Morning Walk"},
        {"artist": "Waves", "title": "Lights"},
        {"artist": "Karaoke Club", "title": "Lights (Made Popular by Nova)"},
        {"artist": "Wrong", "title": "A song about Nova Lights! Best Nova Lights of all time"},
    ]
    ranked = audio_service._rank_search_tracks(tracks, query)
    assert ranked[0] == tracks[1]
    assert ranked.index(tracks[0]) < ranked.index(tracks[5])
    assert sorted(t["artist"] for t in ranked) == sorted(t["artist"] for t in tracks)


@pytest.mark.parametrize(
    ("request_text", "version"),
    [("ремикс", "Remix"), ("кавер", "Cover"), ("slowed", "Slowed + Reverb")],
)
def test_search_respects_explicit_version_and_song(request_text, version):
    original = {"artist": "Кино", "title": "Группа крови"}
    wanted = {"artist": "Кино", "title": f"Группа крови ({version})"}
    other = {"artist": "Кино", "title": f"Пачка сигарет ({version})"}
    ranked = audio_service._rank_search_tracks(
        [original, other, wanted], f"Кино Группа крови {request_text}"
    )
    assert ranked == [wanted, original, other]


def test_search_prefers_exact_song_over_a_title_mentioning_the_query():
    description = {
        "artist": "DJ",
        "title": "Cold Streets, Warm Lights | The Weeknd | New Blinding Lights",
    }
    other = {"artist": "Hans", "title": "Blinding Lights"}
    original = {"artist": "The Weeknd", "title": "Blinding Lights"}
    ranked = audio_service._rank_search_tracks(
        [description, other, original], "The Weeknd Blinding Lights"
    )
    assert ranked == [original, other, description]


@pytest.mark.parametrize("query", ["Mira Blue Sky", "Blue Sky Mira", "Mira Blue Sky prod. by Jay"])
def test_search_prefers_artist_upload_over_reupload_with_shorter_title(query):
    reupload = {"artist": "Fan", "title": "Mira - Blue Sky"}
    original = {"artist": "Mira Music", "title": "Mira – Blue Sky (prod. by Jay)"}
    ranked = audio_service._rank_search_tracks([reupload, original], query)
    assert ranked == [original, reupload]


async def test_search_includes_all_versions_and_low_similarity_songs(monkeypatch):
    titles = ["Lights (Live)", "Lights (Cover)", "Lights (Remix)"]
    titles += [f"Unrelated {i}" for i in range(46)]
    titles.append("Lights (feat. The Moon)")

    def fake_search(method, query, filter, limit):
        assert (method, query, filter, limit) == ("search", "Nova Lights", "songs", 50)
        return [
            {
                "videoId": str(i),
                "title": title,
                "artists": [{"name": "Nova" if title.startswith("Lights") else "Else"}],
                "duration_seconds": 200,
            }
            for i, title in enumerate(titles)
        ]

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_search)
    results = await audio_service.search_tracks("Nova Lights", limit=50)
    assert results[0]["title"] == "Lights (feat. The Moon)"
    assert len(results) == 50
    assert {t["title"] for t in results} == set(titles)


@pytest.mark.parametrize("limit", [1, 50])
async def test_search_finds_full_title_in_videos_before_song_remix(monkeypatch, limit):
    def item(tid, artist, title, duration=180):
        return {
            "videoId": tid,
            "title": title,
            "artists": [{"name": artist}],
            "duration_seconds": duration,
        }

    remix = item(
        "kase-U51HE8", "KickArtz",
        "Es eskaliert (Justin Pollnik & KickArtz Remix) (feat. Justin Pollnik)", 130,
    )
    partial = item("hcObaN75A6U", "fauxpas", "Eskaliert")
    recording = item("ewGcdVRVsyQ", "rtx_qp", "Es Eskaliert", 165)
    other = item("same-name", "Someone", "Es eskaliert")
    tracks = [remix, partial] + [item(f"other{i}", "Else", f"Song {i}") for i in range(48)]

    def fake_search(method, query, filter, limit):
        if filter == "songs":
            return tracks[:limit]
        return [recording, remix, other, item("unrelated-video", "Else", "Clip")]

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_search)
    results = await audio_service.search_tracks(" Es   eskaliert ", limit=limit)
    ids = [t["track_id"] for t in results]
    assert len(set(ids)) == len(ids) == limit
    assert ids[0] == "ewGcdVRVsyQ"
    if limit == 50:
        assert ids[1] == "kase-U51HE8"
        assert ids.index("same-name") < ids.index("hcObaN75A6U")
        assert "unrelated-video" not in ids


@pytest.mark.parametrize(
    ("artist", "title", "query"),
    [
        ("FACE", "Антидепрессант (prod. by Vessels)", "Face антидепрессант"),
        ("Луна", "Огонёк [прод. Свет]", "огонек луна"),
        ("Mira", "Silver Skies (Produced by Jay)", "Mira Silver Skies"),
        ("Nova", "New Horizons (Official Audio)", "Nova Horizons"),
        ("Nova", "New Horizons", "Horizons Nova New"),
        ("Луна", "Невесомость", "луна невисомость"),
        ("Mira", "Daydreaming", "Mira daydr"),
    ],
)
async def test_search_finds_recordings_without_copying_video_titles(
    monkeypatch, artist, title, query
):
    def item(track_id, channel, name):
        return {
            "videoId": track_id,
            "title": name,
            "artists": [{"name": channel}],
            "duration_seconds": 200,
        }

    recording = f"{artist} – {title}"

    def fake_search(method, query, filter, limit):
        if filter == "songs":
            return [
                item("remix", artist, f"{title} (Remix)"),
                item("other", artist, "Morning"),
            ]
        return [
            item("original", f"{artist} Music", recording),
            item("clip", artist, "Unrelated"),
            item("cover", "Other", f"{recording} (Cover)"),
        ]

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_search)
    results = await audio_service.search_tracks(query, limit=10)
    assert results[0]["track_id"] == "original"
    assert results[0]["title"] == recording
    ids = {track["track_id"] for track in results}
    assert {"remix", "other"} <= ids
    assert "clip" not in ids


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Southern Sky", ["catalog", "recording", "remix"]),
        ("Nova Southern Sky", ["catalog", "remix"]),
    ],
)
async def test_search_distinguishes_same_title_by_different_artists(
    monkeypatch, query, expected
):
    def item(track_id, artist, title):
        return {
            "videoId": track_id,
            "title": title,
            "artists": [{"name": artist}],
            "duration_seconds": 200,
        }

    calls = []

    def fake_search(method, query, filter, limit):
        calls.append(filter)
        if filter == "songs":
            return [
                item("remix", "Atlas", "Southern Sky (Remix)"),
                item("catalog", "Nova", "Southern Sky"),
            ]
        return [item("recording", "Atlas", "Southern Sky")]

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_search)
    results = await audio_service.search_tracks(query)
    assert [t["track_id"] for t in results] == expected
    assert calls == (["songs", "videos"] if "recording" in expected else ["songs"])


@pytest.mark.parametrize("unavailable", [False, True])
async def test_search_checks_videos_for_partial_titles_and_keeps_songs(monkeypatch, unavailable):
    def fake_search(method, query, filter, limit):
        if filter == "songs":
            return [{"videoId": "partial", "title": "Light", "duration_seconds": 200}]
        if unavailable:
            raise TimeoutError("Video search unavailable")
        return [
            {"videoId": "exact", "title": "Nova - New Light (Official Audio)",
             "duration_seconds": 180},
        ]

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_search)
    results = await audio_service.search_tracks("New Light", limit=10)
    expected = ["partial"] if unavailable else ["exact", "partial"]
    assert [t["track_id"] for t in results] == expected


@pytest.mark.parametrize("video_failure", [False, True])
async def test_search_supplements_only_requested_versions(monkeypatch, video_failure):
    calls = []

    def song(tid, title):
        return {
            "videoId": tid,
            "title": title,
            "artists": [{"name": "Nova"}],
            "duration_seconds": 200,
        }

    def fake_search(method, query, filter, limit):
        calls.append(filter)
        if filter == "songs":
            return [song("original", "Lights"), song("other", "Morning")]
        if video_failure:
            raise TimeoutError("Video search unavailable")
        return [
            song("remix", "Lights (Remix)"),
            song("other", "Morning (Remix)"),
            song("cover", "Lights (Cover)"),
        ]

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_search)
    results = await audio_service.search_tracks("Nova Lights remix")
    assert calls == ["songs", "videos"]
    expected = ["original", "other"]
    if not video_failure:
        expected.insert(0, "remix")
    assert [t["track_id"] for t in results] == expected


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


@pytest.mark.parametrize("age, expected", [(18, True), (None, False)])
async def test_youtube_restriction_cached_per_track_until_refresh(monkeypatch, age, expected):
    calls = []

    def extract(url, params):
        calls.append(url)
        if url.endswith("blocked") and len(calls) == 1:
            return {"availability": "needs_auth", "age_limit": age, "formats": []}
        return {"url": "https://cdn.example/track.m4a"}

    monkeypatch.setattr(audio_service, "_ydl_extract_info", extract)
    for _ in range(2):
        with pytest.raises(audio_service.YouTubeAccessError) as err:
            await audio_service.get_audio_stream_url("blocked")
        assert err.value.age_restricted is expected
    assert len(calls) == 1
    assert await audio_service.get_audio_stream_url("public") == "https://cdn.example/track.m4a"
    refreshed, cached = await audio_service._resolve_stream_info("blocked", force_refresh=True)
    assert not cached and refreshed.url == "https://cdn.example/track.m4a"
    assert len(calls) == 3


async def test_no_negative_cache_for_missing_formats_or_playable_age_label(monkeypatch):
    answers = iter([
        {"formats": [], "availability": "public"},
        {"age_limit": 18, "url": "https://cdn.example/track.m4a"},
    ])
    monkeypatch.setattr(audio_service, "_ydl_extract_info", lambda *_: next(answers))
    with pytest.raises(audio_service.AudioServiceError, match="прямой URL"):
        await audio_service.get_audio_stream_url("retry")
    assert await audio_service.get_audio_stream_url("retry") == "https://cdn.example/track.m4a"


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


@pytest.mark.parametrize("reject_second_part", [False, True])
async def test_small_youtube_track_download_and_fresh_url_refresh(
    tmp_path, monkeypatch, reject_second_part
):
    payload = b"\x1a\x45\xdf\xa3" + b"x" * (2 * 1024 * 1024)
    url = f"https://media.googlevideo.com/videoplayback?clen={len(payload)}"
    requests = []
    resolutions = []

    async def resolve(track_id, *, force_refresh=False):
        resolutions.append(force_refresh)
        return audio_service.ResolvedStreamInfo(
            url=url + ("&new=1" if force_refresh else ""), yt_id=track_id
        ), False

    def handler(request):
        requests.append(request.headers["range"])
        if reject_second_part and "new" not in request.url.params:
            if len(requests) == 1:
                return httpx.Response(
                    206,
                    headers={"Content-Range": f"bytes 0-2/{len(payload)}"},
                    content=b"old",
                )
            return httpx.Response(403)
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes 0-{len(payload) - 1}/{len(payload)}"},
            content=payload,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async def fake_client():
            return client

        monkeypatch.setattr(audio_service, "_get_stream_client", fake_client)
        monkeypatch.setattr(audio_service, "_resolve_stream_info", resolve)
        monkeypatch.setattr(audio_service, "_audio_cache_dir", lambda: tmp_path)
        path = await audio_service.get_cached_audio_file("small-track")
        assert path.read_bytes() == payload
        assert await audio_service.get_cached_audio_file("small-track") == path

    whole = f"bytes=0-{len(payload) - 1}"
    assert resolutions == ([False, True] if reject_second_part else [False])
    next_chunk = f"bytes=3-{3 + audio_service._CDN_RANGE_CHUNK - 1}"
    assert requests == ([whole, next_chunk, whole] if reject_second_part else [whole])
    assert not list(tmp_path.glob("*.part"))


async def test_cdn_refresh_is_bounded_and_falls_back_to_ytdlp(tmp_path, monkeypatch):
    info = audio_service.ResolvedStreamInfo(
        url="https://media.googlevideo.com/videoplayback?clen=1024", yt_id="test-id"
    )
    calls = []

    async def reject(*args, **kwargs):
        calls.append("download")
        raise audio_service._StreamExpiredError("CDN 403")

    async def resolve(track_id, *, force_refresh=False):
        assert force_refresh
        calls.append("refresh")
        return info, False

    async def fallback(track_id, destination, yt_id, **kwargs):
        calls.append("fallback")
        assert yt_id == "test-id"
        return destination, False

    monkeypatch.setattr(audio_service, "_download_range_stream_once", reject)
    monkeypatch.setattr(audio_service, "_resolve_stream_info", resolve)
    monkeypatch.setattr(audio_service, "_download_via_ytdlp", fallback)
    await audio_service._download_audio_to_cache("test-id", info, tmp_path / "test.m4a")
    assert calls == ["download", "refresh", "download", "fallback"]


@pytest.mark.parametrize("wrong_range", ["bytes 1-3/4", "bytes 0-3/4", "bytes 0-2/2"])
async def test_does_not_cache_inconsistent_cdn_range(monkeypatch, wrong_range):
    def handler(request):
        return httpx.Response(206, headers={"Content-Range": wrong_range}, content=b"bad")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        async def fake_client():
            return client

        monkeypatch.setattr(audio_service, "_get_stream_client", fake_client)
        info = audio_service.ResolvedStreamInfo(url="https://media.googlevideo.com/audio")
        cache_dir = audio_service._audio_cache_dir()
        with pytest.raises(audio_service.AudioServiceError):
            await audio_service._download_range_stream_once("bad", info, cache_dir / "bad.m4a")
        assert not list(cache_dir.iterdir())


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
    def _reset():
        audio_service.TRENDING_CACHE["tracks"] = []
        audio_service.TRENDING_CACHE["updated_at"] = 0.0
        audio_service.TRENDING_CACHE["empty_at"] = 0.0
        audio_service.TRENDING_REFRESH_TASK = None
        audio_service.TRENDING_DEEP_CACHE["tracks"] = []
        audio_service.TRENDING_DEEP_CACHE["updated_at"] = 0.0
        audio_service.TRENDING_DEEP_CACHE["empty_at"] = 0.0
        audio_service.TRENDING_DEEP_CACHE["exhausted"] = False
        audio_service.TRENDING_DEEP_REFRESH_TASK = None

    _reset()
    yield
    _reset()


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


@pytest.mark.parametrize(
    "gaps, expected",
    [
        ((1, 3), ["w1", "r1", "w2", "w3", "w4", "r2"]),
        ((3, 1), ["w1", "w2", "w3", "r1", "w4", "r2"]),
    ],
)
def test_popular_mix_prefers_world_hits_and_varies_russian_positions(
    monkeypatch, gaps, expected
):
    spacing = iter(gaps)
    monkeypatch.setattr(audio_service.random, "randint", lambda low, high: next(spacing))

    def song(tid, artist, title):
        return {"track_id": tid, "artist": artist, "title": title, "duration": 200}

    first = song("w1", "Global Artist", "Hit")
    second = song("w2", "Artist Two", "Popular")
    third = song("w3", "Artist Three", "Song")
    fourth = song("w4", "Artist Four", "Music")
    local = song("local", "Local Band", "Regional Song")
    charts = {
        "ZZ": [third, local, second, first, fourth],
        "US": [first, second],
        "GB": [first],
        "TR": [local, first],
        "RU": [
            song("other", "Other Artist", "Нигоҳ"),
            song("tr", "BLOK3", "Hit"),
            song("unrelated", "Local Band", "Other song"),
            song("r1", "Первый", "Песня"),
            song("r2", "Второй", "Снег"),
        ],
    }
    duplicate = dict(first, track_id="deezer:1")
    tracks = audio_service._popular_mix(charts, [duplicate], 20)
    assert [t["track_id"] for t in tracks] == expected


async def test_trending_orders_world_before_russian_and_unwraps_chart_playlist(monkeypatch):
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
        "deezer:201",
        "yt_one",
        "yt_two",
    ]
    assert tracks[1]["artist"] == "Артист Один"
    assert tracks[1]["duration"] == 199
    assert tracks[1]["thumbnail"] == "https://img/one.jpg"
    assert "1000x1000" in tracks[0]["thumbnail"]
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


def _make_wave_cand(
    track_id: str,
    title: str,
    artist: str,
    *,
    source_id: str = "seed:1",
    score: float = 1.0,
    duration: int = 195,
) -> dict:
    return {
        "track": {
            "track_id": track_id,
            "title": title,
            "artist": artist,
            "duration": duration,
            "thumbnail": "",
        },
        "source_id": source_id,
        "score": score,
    }


@pytest.mark.parametrize("title", ["겨울 발라드", "Мелодия", "Night Life", "حبيبي"])
def test_wave_uses_scores_without_regional_quotas(title):
    candidates = [
        _make_wave_cand(f"favorite_{i}", f"{title} {i}", f"Band {i}", score=5.0)
        for i in range(10)
    ] + [
        _make_wave_cand(f"other_{i}", f"Ещё песня {i}", f"Другой артист {i}")
        for i in range(10)
    ]

    tracks = audio_service._select_balanced_wave(candidates, limit=8)
    assert len(tracks) == 8
    assert all(track["track_id"].startswith("favorite_") for track in tracks)


def test_wave_excludes_labelled_tribute_recordings_without_hiding_original_titles():
    candidates = [
        _make_wave_cand("copy", "Instant Crush Originally Performed By Daft Punk", "New Tribute Kings"),
        _make_wave_cand("original", "Instant Crush (feat. Julian Casablancas)", "Daft Punk"),
        _make_wave_cand("song", "Tribute", "Tenacious D"),
    ]
    tracks = audio_service._select_balanced_wave(candidates, limit=3)
    assert {t["track_id"] for t in tracks} == {"original", "song"}


def test_weighted_seeds_prefer_replays_and_ignore_negative_signals():
    tracks = [
        {"track_id": "skip", "artist": "X", "title": "Bad", "taste_score": -4},
        {"track_id": "once", "artist": "A", "title": "Good", "taste_score": 4},
        {"track_id": "repeat", "artist": "B", "title": "Great", "taste_score": 12},
    ]
    seeds = audio_service._select_weighted_favorite_seeds(tracks)
    assert [s["track_id"] for s in seeds] == ["repeat", "once"]


def test_wave_separates_repeated_artists_across_sources():
    candidates = [
        _make_wave_cand(str(i), f"Music {i}", artist, score=10 - i)
        for i, artist in enumerate(["A", "B", "B", "A", "A"])
    ]
    tracks = audio_service._select_balanced_wave(candidates, limit=5)
    assert [t["artist"] for t in tracks] == ["A", "B", "A", "B"]


def test_mood_filters_aggressive_and_calm_solo_piano():
    # Aggressive wave must reject soft classic rock like Eagles / U2 / Rolling Stones.
    assert audio_service._track_matches_mood(
        {"title": "Hotel California", "artist": "Eagles"}, "aggressive"
    ) is False
    assert audio_service._track_matches_mood(
        {"title": "Pride (In The Name Of Love)", "artist": "U2"}, "aggressive"
    ) is False
    assert audio_service._track_matches_mood(
        {"title": "Master of Puppets", "artist": "Metallica"}, "aggressive"
    ) is True
    assert audio_service._track_matches_mood(
        {"title": "Murder In My Mind", "artist": "Kordhell"}, "aggressive"
    ) is True

    # Calm wave should cap solo piano/neoclassical tracks and mix in RU/INTL vocal chill.
    calm_candidates = [
        _make_wave_cand(
            f"piano_{i}",
            f"Nocturne Piano Solo Op. {i}",
            ["Ludovico Einaudi", "Yiruma", "Roberto Cacciapaglia"][i % 3],
            source_id="seed_piano",
            score=10.0,
        )
        for i in range(12)
    ] + [
        _make_wave_cand(
            f"ru_calm_{i}",
            f"Тихий вечер {i}",
            f"Сироткин {i}",
            source_id=f"seed_ru_{i % 2}",
            score=4.0,
        )
        for i in range(8)
    ] + [
        _make_wave_cand(
            f"intl_calm_{i}",
            f"Soft Rain Chill {i}",
            f"Indie Vocalist {i}",
            source_id=f"seed_intl_{i % 2}",
            score=4.0,
        )
        for i in range(8)
    ]

    calm_wave = audio_service._select_balanced_wave(
        calm_candidates, limit=15, vibe="calm"
    )
    assert len(calm_wave) == 15
    piano_count = sum(
        1
        for t in calm_wave
        if audio_service._CALM_INSTRUMENTAL_PIANO_RE.search(
            f"{t['artist']} {t['title']}"
        )
    )
    assert piano_count <= 3
    assert any(
        audio_service._classify_track_region(t["title"], t["artist"]) == "ru"
        for t in calm_wave
    )


async def test_personalized_wave_multiseed_and_exclude_ids(monkeypatch):
    favorites = [
        {"track_id": "yt1", "title": "Там ревели горы", "artist": "Miyagi", "duration": 210},
        {"track_id": "yt2", "title": "Blinding Lights", "artist": "The Weeknd", "duration": 200},
    ]

    def fake_watch_radio_sync(seed_id, limit=20):
        if seed_id == "yt1":
            tracks = [
                {
                    "track_id": f"w_ar_{i}",
                    "title": f"Rai Street {i}",
                    "artist": "ElGrandeToto",
                    "duration": 185,
                    "thumbnail": "",
                }
                for i in range(12)
            ] + [
                {
                    "track_id": f"w_ru_{i}",
                    "title": f"Самурай {i}",
                    "artist": f"Скриптонит {i}",
                    "duration": 205,
                    "thumbnail": "",
                }
                for i in range(8)
            ]
            return tracks, None
        tracks = [
            {
                "track_id": f"w_intl_{i}",
                "title": f"Starlight Drive {i}",
                "artist": f"Weeknd Vibes {i}",
                "duration": 195,
                "thumbnail": "",
            }
            for i in range(10)
        ]
        return tracks, None

    async def fake_deezer_artist_radio(artists, limit=18, timeout=8.0):
        return [
            {
                "track_id": f"dz_ru_{i}",
                "title": f"Молния {i}",
                "artist": f"Баста {i}",
                "duration": 195,
                "thumbnail": "",
            }
            for i in range(6)
        ] + [
            {
                "track_id": f"dz_intl_{i}",
                "title": f"Echoes {i}",
                "artist": f"Indie Band {i}",
                "duration": 200,
                "thumbnail": "",
            }
            for i in range(6)
        ]

    monkeypatch.setattr(
        audio_service, "_fetch_ytmusic_watch_radio_sync", fake_watch_radio_sync
    )
    monkeypatch.setattr(
        audio_service, "_fetch_deezer_artist_radio_tracks", fake_deezer_artist_radio
    )
    monkeypatch.setattr(
        audio_service,
        "get_trending_tracks",
        lambda limit=20: asyncio.sleep(0, result=[]),
    )

    first_batch = await audio_service.get_wave_personalized(favorites, limit=12)
    assert len(first_batch) == 12
    first_ids = {t["track_id"] for t in first_batch}
    assert "yt1" not in first_ids
    assert "yt2" not in first_ids
    # Maghreb rap snowball from seed yt1 must be capped.
    assert sum(1 for t in first_batch if t["artist"] == "ElGrandeToto") <= 2

    second_batch = await audio_service.get_wave_personalized(
        favorites, limit=10, exclude_ids=first_ids
    )
    second_ids = {t["track_id"] for t in second_batch}
    assert len(second_batch) > 0
    assert not (first_ids & second_ids)


async def test_get_trending_page_deep_pool_over_100_disjoint(monkeypatch):
    def fake_ytm_call(method_name, *args, **kwargs):
        if method_name == "get_charts":
            country = kwargs.get("country") or "RU"
            artist = "Артист" if country == "RU" else f"Artist {country}"
            title = "Хит" if country == "RU" else f"Hit {country}"
            return {
                "videos": {
                    "items": [
                        {
                            "videoId": f"yt_{country}_{i:03d}",
                            "title": f"{title} {i}",
                            "artists": [{"name": f"{artist} {i}"}],
                            "duration_seconds": 195,
                        }
                        for i in range(45)
                    ]
                }
            }
        if method_name == "search":
            q = (args[0] if args else "top")[:8].replace(" ", "_")
            return [
                {
                    "videoId": f"yts_{q}_{i:03d}",
                    "title": f"Chart Search {q} {i}",
                    "artists": [{"name": f"Star {i}"}],
                    "duration_seconds": 200,
                }
                for i in range(25)
            ]
        return {}

    async def fake_deezer_json(url, *, params=None, timeout=8.0):
        if "chart/0/tracks" in url:
            return {
                "data": [
                    {
                        "id": 1000 + i,
                        "title": f"Deezer Chart {i}",
                        "duration": 190,
                        "artist": {"name": f"DZ Artist {i}"},
                        "album": {},
                    }
                    for i in range(60)
                ]
            }
        return {}

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_ytm_call)
    monkeypatch.setattr(audio_service, "_deezer_get_json", fake_deezer_json)

    page1 = await audio_service.get_trending_page(offset=0, limit=20)
    assert len(page1["items"]) == 20
    assert page1["total"] >= 100
    assert page1["has_more"] is True
    assert any(t["track_id"].startswith("yt_RU_") for t in page1["items"])

    collected = list(page1["items"])
    offset = 20
    for _ in range(8):
        page = await audio_service.get_trending_page(offset=offset, limit=20)
        collected.extend(page["items"])
        if not page["has_more"] or not page["items"]:
            break
        offset += 20

    ids = [t["track_id"] for t in collected]
    assert len(ids) >= 100
    assert len(set(ids)) == len(ids)
    repeated = await audio_service.get_trending_page(offset=0, limit=20)
    assert repeated["items"] == page1["items"]


async def test_rotated_chart_keeps_its_prefix_when_expanded_and_recovers_from_disk(monkeypatch):
    chart = [
        {"track_id": f"id_{i}", "artist": f"Artist {i}", "title": f"Song {i}"}
        for i in range(300)
    ]
    calls = []

    async def fetch(limit):
        calls.append(limit)
        return chart[:limit]

    monkeypatch.setattr(audio_service, "_fetch_popular_tracks", fetch)
    recent = [t["track_id"] for t in chart[:20]]

    async def page(offset):
        result = await audio_service.get_trending_page(offset, 20, rotation=34, recent=recent)
        return [t["track_id"] for t in result["items"]]

    first = await page(0)
    assert len(first) == 20 and set(first).isdisjoint(recent)
    seen = first.copy()
    for offset in range(20, 300, 20):
        seen.extend(await page(offset))
    assert len(seen) == len(set(seen)) == 300
    assert await page(0) == first
    assert calls == [120, 300]

    # Simulate a restart with only the on-disk snapshot and no chart provider.
    chart.clear()
    audio_service.TRENDING_DEEP_CACHE["tracks"] = []
    assert await page(0) == first


async def test_prepare_downloadable_audio_skips_ffmpeg_for_m4a_and_mp3(
    tmp_path, monkeypatch
):
    m4a_file = tmp_path / "song.m4a"
    m4a_file.write_bytes(b"\x00\x00\x00\x1cftypM4A \x00\x00\x00\x00payload")
    mp3_file = tmp_path / "song.mp3"
    mp3_file.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00payload")

    def fail_subprocess(*args, **kwargs):
        raise AssertionError("ffmpeg should not be called for .m4a or .mp3")

    monkeypatch.setattr(audio_service.asyncio, "create_subprocess_exec", fail_subprocess)

    prep_m4a = await audio_service.prepare_downloadable_audio(
        m4a_file, title="Song M4A", artist="Artist"
    )
    assert prep_m4a.path == m4a_file
    assert prep_m4a.media_type == "audio/mp4"
    assert prep_m4a.ext == ".m4a"
    assert prep_m4a.cleanup_path is None

    prep_mp3 = await audio_service.prepare_downloadable_audio(
        mp3_file, title="Song MP3", artist="Artist"
    )
    assert prep_mp3.path == mp3_file
    assert prep_mp3.media_type == "audio/mpeg"
    assert prep_mp3.ext == ".mp3"
    assert prep_mp3.cleanup_path is None


async def test_prepare_downloadable_audio_cleans_temp_file_on_failure_and_missing_ffmpeg(
    tmp_path, monkeypatch
):
    webm_file = tmp_path / "track.webm"
    webm_file.write_bytes(b"\x1a\x45\xdf\xa3fake-webm-bytes")

    created_paths = []
    real_mkstemp = audio_service.tempfile.mkstemp

    def tracking_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        created_paths.append(audio_service.Path(name))
        return fd, name

    monkeypatch.setattr(audio_service.tempfile, "mkstemp", tracking_mkstemp)

    # 1. Missing ffmpeg -> clear AudioServiceError without crash or leftover temp file.
    monkeypatch.setattr(audio_service.shutil, "which", lambda _name: None)
    with pytest.raises(audio_service.AudioServiceError, match="ffmpeg"):
        await audio_service.prepare_downloadable_audio(
            webm_file, title="Title", artist="Artist"
        )
    assert created_paths == []

    # 2. Failing ffmpeg subprocess -> temp .mp3 must be deleted cleanly.
    monkeypatch.setattr(audio_service.shutil, "which", lambda _name: "ffmpeg")

    class FailingProc:
        returncode = 1

        async def communicate(self):
            return b"", b"conversion error"

        def kill(self):
            pass

    async def fake_exec(*cmd, **kwargs):
        assert "-nostdin" in cmd
        whitelist = cmd.index("-protocol_whitelist")
        assert cmd[whitelist + 1] == "file"
        assert whitelist < cmd.index("-i")
        assert "-vn" in cmd
        assert "libmp3lame" in cmd
        assert "title=Track" in cmd
        assert "artist=Singer" in cmd
        return FailingProc()

    monkeypatch.setattr(audio_service.asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(audio_service.AudioServiceError, match="MP3"):
        await audio_service.prepare_downloadable_audio(
            webm_file, title="Track", artist="Singer"
        )
    assert len(created_paths) == 1
    assert not created_paths[0].exists()


@pytest.mark.skipif(
    audio_service.shutil.which("ffmpeg") is None,
    reason="ffmpeg is not installed in environment",
)
async def test_prepare_downloadable_audio_transcodes_real_webm_to_mp3(tmp_path):
    webm_file = tmp_path / "sample.webm"
    proc = await audio_service.asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=0.3",
        "-c:a",
        "libopus",
        str(webm_file),
        stdout=audio_service.asyncio.subprocess.PIPE,
        stderr=audio_service.asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    assert proc.returncode == 0, err.decode("utf-8", errors="ignore")

    prepared = await audio_service.prepare_downloadable_audio(
        webm_file, title="Тестовый трек", artist="Тест Артист", track_id="yt1"
    )
    try:
        assert prepared.ext == ".mp3"
        assert prepared.media_type == "audio/mpeg"
        assert prepared.cleanup_path == prepared.path
        assert prepared.path.exists()
        assert prepared.path.stat().st_size > 0
        assert audio_service.audio_media_type_for(prepared.path) == "audio/mpeg"
        assert prepared.path.read_bytes().startswith(b"ID3")
    finally:
        if prepared.cleanup_path is not None:
            prepared.cleanup_path.unlink(missing_ok=True)


def test_mood_wave_dynamic_en_and_ru_category_mapping():
    en_cats = [
        {"title": "Chill", "params": "p-chill"},
        {"title": "Focus", "params": "p-focus"},
        {"title": "Sleep", "params": "p-sleep"},
        {"title": "Feel good", "params": "p-feelgood"},
        {"title": "Party", "params": "p-party"},
        {"title": "Commute", "params": "p-commute"},
        {"title": "Workout", "params": "p-workout"},
        {"title": "Energize", "params": "p-energize"},
        {"title": "Sad", "params": "p-sad"},
        {"title": "Russian chanson", "params": "p-chanson"},
        {"title": "Metal", "params": "p-metal"},
    ]
    assert [c["title"] for c in audio_service._match_mood_categories(en_cats, "calm")] == [
        "Chill",
        "Focus",
        "Sleep",
    ]
    assert [
        c["title"] for c in audio_service._match_mood_categories(en_cats, "energetic")
    ] == ["Feel good", "Party", "Energize"]
    assert [
        c["title"] for c in audio_service._match_mood_categories(en_cats, "aggressive")
    ] == ["Workout", "Energize"]
    assert [c["title"] for c in audio_service._match_mood_categories(en_cats, "sad")] == [
        "Sad"
    ]

    ru_cats = [
        {"title": "Отдых", "params": "r-chill"},
        {"title": "Концентрация", "params": "r-focus"},
        {"title": "Сон", "params": "r-sleep"},
        {"title": "Хорошее настроение", "params": "r-feelgood"},
        {"title": "Вечеринка", "params": "r-party"},
        {"title": "В дороге", "params": "r-commute"},
        {"title": "Тренировка", "params": "r-workout"},
        {"title": "Заряд энергии", "params": "r-energize"},
        {"title": "Грустная", "params": "r-sad"},
        {"title": "Русский Шансон", "params": "r-chanson"},
    ]
    assert [c["title"] for c in audio_service._match_mood_categories(ru_cats, "calm")] == [
        "Отдых",
        "Концентрация",
        "Сон",
    ]
    assert [
        c["title"] for c in audio_service._match_mood_categories(ru_cats, "energetic")
    ] == ["Хорошее настроение", "Вечеринка", "Заряд энергии"]
    assert [
        c["title"] for c in audio_service._match_mood_categories(ru_cats, "aggressive")
    ] == ["Тренировка", "Заряд энергии"]
    assert [c["title"] for c in audio_service._match_mood_categories(ru_cats, "sad")] == [
        "Грустная"
    ]


async def test_mood_wave_filters_regional_playlists_and_caches(monkeypatch):
    calls: list[tuple[str, tuple]] = []

    def fake_ytm_call(method_name, *args, **kwargs):
        calls.append((method_name, args))
        if method_name == "get_mood_categories":
            return {
                "Moods & moments": [
                    {"title": "Feel good", "params": "p-fg"},
                    {"title": "Party", "params": "p-party"},
                ]
            }
        if method_name == "get_mood_playlists":
            params = args[0]
            if params == "p-fg":
                return [
                    {"playlistId": "RDCL-BAD-HINDI", "title": "Hindi Feel Good"},
                    {"playlistId": "RDCL-BAD-TURK", "title": "Turkish Pop Vibes"},
                    {"playlistId": "RDCL-BAD-ARAB", "title": "Khaleeji Feel Good"},
                    {"playlistId": "RDCL-BAD-INDO", "title": "Indo Indie On Repeat"},
                    {"playlistId": "RDCL-BAD-RU-BOLLY", "title": "Любовь по-болливудски"},
                    {"playlistId": "RDCL-WIN", "title": "Windows-Down EDM"},
                    {"playlistId": "RDCL-POP", "title": "Bubble Pop"},
                ]
            return [
                {"playlistId": "RDCL-BAD-SERT", "title": "Sertanejo Party"},
                {"playlistId": "RDCL-BAD-AFRO", "title": "Afrobeats Party"},
                {"playlistId": "RDCL-BAD-PINOY", "title": "Pinoy Party Hits"},
                {"playlistId": "RDCL-DANCE", "title": "Dance Pop Bangers"},
            ]
        if method_name == "get_playlist":
            pid = args[0]
            assert not pid.startswith("RDCL-BAD-")
            return {
                "tracks": [
                    {
                        "videoId": f"{pid}-t{i}",
                        "title": f"Track {pid} {i}",
                        "artists": [{"name": f"Artist {pid}-{i}"}],
                        "duration_seconds": 180 + i,
                        "videoType": "MUSIC_VIDEO_TYPE_ATV",
                    }
                    for i in range(6)
                ]
            }
        raise AssertionError(f"Unexpected YTM call: {method_name} {args}")

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_ytm_call)

    first = await audio_service.get_wave_by_mood("energetic", limit=12)
    assert len(first) == 12
    assert all(not t["track_id"].startswith("RDCL-BAD-") for t in first)
    first_pl_calls = [c for c in calls if c[0] == "get_playlist"]
    assert len(first_pl_calls) == 3

    calls.clear()
    second = await audio_service.get_wave_by_mood("energetic", limit=12)
    assert len(second) == 12
    # Both mood playlist IDs (12h) and loaded playlists (1.5h) are cached.
    assert calls == []


async def test_mood_wave_structural_cleaning_artist_cap_and_no_radio(
    monkeypatch,
):
    radio_calls: list[dict] = []

    def fake_ytm_call(method_name, *args, **kwargs):
        if method_name == "get_mood_categories":
            return {"Moods": [{"title": "Workout", "params": "p-wo"}]}
        if method_name == "get_mood_playlists":
            return [{"playlistId": "RDCL-WO", "title": "Beast Mode Phonk"}]
        if method_name == "get_playlist":
            return {
                "tracks": [
                    # Excluded: UGC, podcast, unavailable, too short, too long, missing duration, title compile
                    {
                        "videoId": "bad-ugc",
                        "title": "Fan Video",
                        "artists": [{"name": "User"}],
                        "duration_seconds": 180,
                        "videoType": "MUSIC_VIDEO_TYPE_UGC",
                    },
                    {
                        "videoId": "bad-pod",
                        "title": "Gym Talk",
                        "artists": [{"name": "Host"}],
                        "duration_seconds": 200,
                        "videoType": "MUSIC_VIDEO_TYPE_PODCAST_EPISODE",
                    },
                    {
                        "videoId": "bad-unavail",
                        "title": "Hidden",
                        "artists": [{"name": "Artist X"}],
                        "duration_seconds": 200,
                        "videoType": "MUSIC_VIDEO_TYPE_ATV",
                        "isAvailable": False,
                    },
                    {
                        "videoId": "bad-short",
                        "title": "Intro Skit",
                        "artists": [{"name": "Skitter"}],
                        "duration_seconds": 89,
                        "videoType": "MUSIC_VIDEO_TYPE_ATV",
                    },
                    {
                        "videoId": "bad-long",
                        "title": "Long Mix",
                        "artists": [{"name": "DJ"}],
                        "duration_seconds": 421,
                        "videoType": "MUSIC_VIDEO_TYPE_ATV",
                    },
                    {
                        "videoId": "bad-nodur",
                        "title": "No Duration",
                        "artists": [{"name": "NoDur"}],
                        "videoType": "MUSIC_VIDEO_TYPE_ATV",
                    },
                    # Same artist 4 times -> capped to max 2
                    {
                        "videoId": "artA-1",
                        "title": "Alpha One",
                        "artists": [{"name": "Artist A"}],
                        "duration_seconds": 90,
                        "videoType": "MUSIC_VIDEO_TYPE_ATV",
                    },
                    {
                        "videoId": "artA-2",
                        "title": "Alpha Two",
                        "artists": [{"name": "Artist A"}],
                        "duration_seconds": 420,
                        "videoType": "MUSIC_VIDEO_TYPE_ATV",
                    },
                    {
                        "videoId": "artA-3",
                        "title": "Alpha Three",
                        "artists": [{"name": "Artist A"}],
                        "duration_seconds": 200,
                        "videoType": "MUSIC_VIDEO_TYPE_ATV",
                    },
                    {
                        "videoId": "artA-4",
                        "title": "Alpha Four",
                        "artists": [{"name": "Artist A"}],
                        "duration_seconds": 205,
                        "videoType": "MUSIC_VIDEO_TYPE_OMV",
                    },
                    # One OMV track
                    {
                        "videoId": "omv-1",
                        "title": "Music Video Track",
                        "artists": [{"name": "Artist B"}],
                        "duration_seconds": 210,
                        "videoType": "MUSIC_VIDEO_TYPE_OMV",
                    },
                    # Duplicate videoId
                    {
                        "videoId": "omv-1",
                        "title": "Music Video Track",
                        "artists": [{"name": "Artist B"}],
                        "duration_seconds": 210,
                        "videoType": "MUSIC_VIDEO_TYPE_OMV",
                    },
                ]
            }
        if method_name == "get_watch_playlist":
            radio_calls.append(dict(kwargs))
        return None

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_ytm_call)

    # A short playlist must stay on genre even when the requested limit is higher.
    result = await audio_service.get_wave_by_mood("aggressive", limit=12)
    ids = {t["track_id"] for t in result}
    assert len(result) == len(ids) == 3
    assert "omv-1" in ids
    assert ids <= {"artA-1", "artA-2", "artA-3", "omv-1"}
    assert sum(1 for t in result if t["artist"] == "Artist A") == 2
    assert radio_calls == []


async def test_mood_wave_respects_atv_priority_over_omv(monkeypatch):
    def fake_ytm_call(method_name, *args, **kwargs):
        if method_name == "get_mood_categories":
            return {"Moods": [{"title": "Sad", "params": "p-sad"}]}
        if method_name == "get_mood_playlists":
            return [{"playlistId": "RDCL-SAD", "title": "Sad Mix"}]
        if method_name == "get_playlist":
            return {
                "tracks": [
                    {
                        "videoId": f"omv-{i}",
                        "title": f"OMV Song {i}",
                        "artists": [{"name": f"OMV Artist {i}"}],
                        "duration_seconds": 200,
                        "videoType": "MUSIC_VIDEO_TYPE_OMV",
                    }
                    for i in range(10)
                ]
                + [
                    {
                        "videoId": f"atv-{i}",
                        "title": f"ATV Song {i}",
                        "artists": [{"name": f"ATV Artist {i}"}],
                        "duration_seconds": 200,
                        "videoType": "MUSIC_VIDEO_TYPE_ATV",
                    }
                    for i in range(6)
                ]
            }
        return None

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_ytm_call)

    result = await audio_service.get_wave_by_mood("sad", limit=8)
    ids = {t["track_id"] for t in result}
    assert len(result) == 8
    # All 6 ATV tracks must be selected before picking 2 OMV tracks.
    assert {f"atv-{i}" for i in range(6)} <= ids
    assert len([tid for tid in ids if tid.startswith("omv-")]) == 2


@pytest.mark.parametrize(
    ("vibe", "category", "playlist", "wrong_playlist", "wrong_song"),
    [
        ("calm", "Отдых", "Лоу-фай хип-хоп", "Chill Phonk (slowed)", "Hardstyle"),
        ("energetic", "Energize", "Dance Pop Bangers", "Pop-Punk Party", "Lullaby"),
        ("aggressive", "Тренировка", "Beast Mode Phonk", "Cardio Pop", "Acoustic"),
        ("sad", "Sad", "#sadforever", "Salsa for Broken Hearts", "Фонк"),
    ],
)
async def test_mood_wave_checks_genre_source_and_tracks(
    monkeypatch, vibe, category, playlist, wrong_playlist, wrong_song
):
    playlist_calls = []

    def song(tid, title, artist="Artist", album="Album"):
        return {
            "videoId": tid,
            "title": title,
            "artists": [{"name": artist}],
            "album": {"name": album},
            "duration_seconds": 200,
            "videoType": "MUSIC_VIDEO_TYPE_ATV",
        }

    def fake_ytm_call(method, *args, **kwargs):
        if method == "get_mood_categories":
            return {"Moods": [{"title": category, "params": "p"}]}
        if method == "get_mood_playlists":
            # Real mood shelves can have hundreds of entries before a good match.
            return [
                {"playlistId": f"RDCL-skip{i}", "title": wrong_playlist}
                for i in range(30)
            ] + [
                {"playlistId": "PL-user", "title": playlist},
                {"playlistId": "RDCL-choir", "title": f"{playlist} Choir"},
                {"playlistId": "RDCL-wrong-author", "title": playlist},
                {"playlistId": "RDCL-good", "title": playlist},
                {"playlistId": "RDCL-good", "title": playlist},
            ]
        if method == "get_playlist":
            playlist_calls.append(args[0])
            if args[0] != "RDCL-good":
                return {"author": {"name": "User"}, "tracks": [song("user", "User")]}
            return {
                "author": {"name": "YouTube\u00a0Music"},
                "tracks": [
                    song("bad-genre", wrong_song),
                    song("choir", "Song", artist="Детский хор"),
                    song("choral", "Choral Voices"),
                    song("album", "Voices", album="The Chamber Choir"),
                    song("noise", "White Noise"),
                    song("excluded", "Already played"),
                    song("good", "Хорошо"),
                ],
            }
        pytest.fail(f"Unexpected source: {method}")

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_ytm_call)
    result = await audio_service.get_wave_by_mood(vibe, 18, exclude_ids=["excluded"])
    assert sorted(playlist_calls) == ["RDCL-good", "RDCL-wrong-author"]
    assert [t["track_id"] for t in result] == ["good"]


async def test_mood_refills_from_more_matching_playlists(monkeypatch):
    fetched = []

    def fake_ytm_call(method, *args, **kwargs):
        if method == "get_mood_categories":
            return {"Moods": [{"title": "Chill", "params": "p"}]}
        if method == "get_mood_playlists":
            return [
                {"playlistId": f"RDCL-{i}", "title": f"Ambient {i}"}
                for i in range(6)
            ]
        if method == "get_playlist":
            pid = args[0]
            fetched.append(pid)
            if pid == "RDCL-0":
                raise TimeoutError("one unavailable playlist")
            return {
                "tracks": [
                    {
                        "videoId": pid,
                        "title": f"Song {pid}",
                        "artists": [{"name": pid}],
                        "duration_seconds": 180,
                    }
                ]
            }
        pytest.fail(f"Unexpected source: {method}")

    monkeypatch.setattr(audio_service, "_ytmusic_call_sync", fake_ytm_call)
    monkeypatch.setattr(audio_service.random, "shuffle", lambda items: None)
    tracks = await audio_service.get_wave_by_mood("calm", 4, exclude_ids=["RDCL-1"])
    assert {t["track_id"] for t in tracks} == {f"RDCL-{i}" for i in range(2, 6)}
    assert len(fetched) == 6
