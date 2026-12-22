import pytest

from backend.db import Database, MAX_SEARCH_HISTORY

TRACK = {
    "track_id": "yt:abc123",
    "title": "Test Song",
    "artist": "Test Artist",
    "url": "https://example.com/watch?v=abc123",
    "thumbnail": "https://example.com/cover.jpg",
    "duration": 215,
}


@pytest.fixture
async def database(tmp_path):
    db = Database(tmp_path / "test.db")
    await db.connect()
    yield db
    await db.close()


async def test_favorites_are_unique_and_user_scoped(database):
    assert await database.add_favorite(1, TRACK) is True
    assert await database.add_favorite(1, TRACK) is False

    favorites = await database.list_favorites(1)
    assert len(favorites) == 1
    assert favorites[0]["track_id"] == "yt:abc123"
    assert favorites[0]["title"] == "Test Song"
    assert favorites[0]["duration"] == 215

    other_track = {**TRACK, "track_id": "yt:other", "title": "Other Song"}
    assert await database.add_favorite(2, other_track) is True
    assert len(await database.list_favorites(1)) == 1
    assert len(await database.list_favorites(2)) == 1

    assert await database.remove_favorite(1, "yt:abc123") is True
    assert await database.remove_favorite(1, "yt:abc123") is False
    assert await database.list_favorites(1) == []


async def test_track_validation(database):
    with pytest.raises(ValueError, match="required"):
        await database.add_favorite(1, {"track_id": "x", "title": ""})

    # URL is optional: the plan's favorites schema identifies tracks by track_id.
    assert await database.add_favorite(1, {"track_id": "no-url", "title": "No URL"})


async def test_play_history_updates_in_place_and_survives_restart(database, monkeypatch):
    monkeypatch.setattr("backend.db.MAX_RECENT_PLAYS", 2)
    play = {
        **TRACK, "play_id": "playback-a", "listened": 110,
        "skipped": False, "from_search": False,
    }
    await database.record_play(1, play)
    await database.record_play(1, {**play, "listened": 210})
    await database.record_play(1, play)
    await database.record_play(2, play)
    await database.close()
    await database.connect()
    assert [p["listened"] for p in await database.recent_plays(1)] == [210]
    for session in ("playback-b", "playback-c"):
        await database.record_play(1, {**play, "play_id": session, "track_id": session})
    assert [p["track_id"] for p in await database.recent_plays(1)] == ["playback-c", "playback-b"]
    assert [p["listened"] for p in await database.recent_plays(2)] == [110]


async def test_play_history_migrates_existing_library(database):
    await database.add_favorite(42, TRACK)
    playlist = await database.create_playlist(42, "Existing")
    await database.add_track_to_playlist(42, playlist["id"], TRACK)
    await database.connection.execute("DROP TABLE listening_history")
    await database.close()
    await database.connect()
    assert await database.recent_plays(42) == []
    assert (await database.list_favorites(42))[0]["track_id"] == TRACK["track_id"]
    assert (await database.playlist_seeds(42))[0]["track_id"] == TRACK["track_id"]
    assert await database.playlist_seeds(43) == []


async def test_wave_report_is_read_only_and_recommendations_are_bounded(database, monkeypatch):
    from backend.wave_report import read_metrics, wave_report

    missing = database.path.with_name("missing.db")
    assert read_metrics(missing) == {}
    assert not missing.exists()
    await database.connection.execute("DROP TABLE wave_recommendations")
    assert read_metrics(database.path) == {}
    await database.close()
    await database.connect()

    monkeypatch.setattr("backend.db.MAX_WAVE_RECOMMENDATIONS", 2)
    await database.register_wave(1, "old", "favorites", [TRACK])
    await database.register_wave(2, "old", "personal", [TRACK])
    await database.register_wave(1, "new", "personal", [TRACK, {**TRACK, "track_id": "more"}])
    assert await database.wave_variant(1, "old") is None
    assert await database.wave_variant(2, "old") == "personal"

    play = {
        **TRACK, "wave_id": "new", "play_id": "new-play", "listened": 2,
        "skipped": False, "from_search": False,
    }
    await database.record_play(1, {**play, "track_id": "outside"})
    assert read_metrics(database.path) == {}
    await database.record_play(1, play)
    assert await database.recent_plays(1) == []
    assert "нужны прослушивания обоих вариантов" in wave_report(database.path)
    await database.register_wave(1, "new", "personal", [TRACK])
    assert read_metrics(database.path)["personal"]["starts"] == 1


async def test_profile_combines_favorites_playlists_and_manual_skips(database):
    from backend.api import _load_user_taste_context

    await database.add_favorite(7, TRACK)
    for title in ("Mix", "Driving"):
        playlist = await database.create_playlist(7, title)
        await database.add_track_to_playlist(7, playlist["id"], TRACK)
    for elapsed in (6, 14):
        await database.record_play(7, {
            **TRACK, "play_id": f"manual-{elapsed}", "listened": elapsed,
            "skipped": True, "from_search": True,
        })
    profile, variant = await _load_user_taste_context(database, 7)
    assert variant is None
    assert len(profile) == 1
    assert profile[0]["taste_score"] == 10 + 6 - 4 - 1
    assert profile[0]["skips"] == 2
    assert await _load_user_taste_context(database, 8) == ([], None)


async def test_search_history_is_limited_and_clearable(database):
    await database.add_search_history(1, "  radio   head  ")
    await database.add_search_history(1, "   ")

    initial = await database.list_search_history(1, limit=100)
    assert [item["query"] for item in initial] == ["radio head"]

    for index in range(MAX_SEARCH_HISTORY + 5):
        await database.add_search_history(1, f"query {index}")

    history = await database.list_search_history(1, limit=100)
    assert len(history) == MAX_SEARCH_HISTORY == 4
    assert history[0]["query"] == f"query {MAX_SEARCH_HISTORY + 4}"
    assert history[0]["searched_at"]
    assert "query 4" not in {item["query"] for item in history}

    recent = await database.list_search_history(1)
    assert len(recent) == MAX_SEARCH_HISTORY

    assert await database.clear_search_history(1) == MAX_SEARCH_HISTORY
    assert await database.list_search_history(1) == []


async def test_old_search_history_is_trimmed_per_user_and_repeats_move_to_top(database):
    await database.connection.executemany(
        "INSERT INTO search_history (user_id, query) VALUES (?, ?)",
        [(user, str(i)) for user in (1, 2) for i in range(10)],
    )
    await database.connection.commit()
    await database.close()
    await database.connect()

    assert await database.clear_search_history(2) == 4
    assert await database.delete_search_query(1, "9")
    assert [row["query"] for row in await database.list_search_history(1)] == ["8", "7", "6"]

    for query in ("9", "  6  ", "10"):
        await database.add_search_history(1, query)
    history = await database.list_search_history(1, limit=10)
    assert [row["query"] for row in history] == ["10", "6", "9", "8"]


async def test_playlists_crud_and_ownership(database):
    playlist = await database.create_playlist(1, "  My   Mix  ")
    assert playlist["title"] == "My Mix"
    assert playlist["user_id"] == 1

    listed = await database.list_playlists(1)
    assert len(listed) == 1
    assert listed[0]["track_count"] == 0
    assert listed[0]["covers"] == []

    assert await database.add_track_to_playlist(1, playlist["id"], TRACK) is True
    assert await database.add_track_to_playlist(1, playlist["id"], TRACK) is False

    tracks = await database.list_playlist_tracks(1, playlist["id"])
    assert tracks is not None
    assert len(tracks) == 1
    assert tracks[0]["track_id"] == "yt:abc123"
    assert tracks[0]["position"] == 0

    listed = await database.list_playlists(1)
    assert listed[0]["track_count"] == 1

    assert (
        await database.add_track_to_playlist(2, playlist["id"], TRACK) is None
    )
    assert await database.list_playlist_tracks(2, playlist["id"]) is None
    assert await database.remove_track_from_playlist(2, playlist["id"], "yt:abc123") is False

    assert (
        await database.remove_track_from_playlist(1, playlist["id"], "yt:abc123")
        is True
    )
    assert await database.list_playlist_tracks(1, playlist["id"]) == []

    assert await database.delete_playlist(2, playlist["id"]) is False
    assert await database.delete_playlist(1, playlist["id"]) is True
    assert await database.list_playlists(1) == []
    assert await database.list_playlist_tracks(1, playlist["id"]) is None


async def test_playlist_covers_follow_track_order_and_stop_at_four(database):
    playlist = await database.create_playlist(1, "Mix")
    for n in range(6):
        track = dict(TRACK, track_id=f"t{n}", thumbnail=f"https://example.com/{n}.jpg")
        await database.add_track_to_playlist(1, playlist["id"], track)
    await database.remove_track_from_playlist(1, playlist["id"], "t1")
    listed = await database.list_playlists(1)
    assert listed[0]["track_count"] == 5
    assert listed[0]["covers"] == [
        f"https://example.com/{n}.jpg" for n in (0, 2, 3, 4)
    ]
    assert await database.list_playlists(2) == []


async def test_playlist_requires_title(database):
    with pytest.raises(ValueError, match="title"):
        await database.create_playlist(1, "   ")


async def test_connect_is_idempotent_and_ping_works(database):
    await database.connect()
    assert await database.ping() is True
