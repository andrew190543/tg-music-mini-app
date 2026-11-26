import sqlite3

import pytest

from backend.db import Database

TRACK = {
    "track_id": "yt:abc",
    "title": "Song A",
    "artist": "Artist A",
    "url": "https://example.com/watch?v=abc",
    "thumbnail": "https://img/a.jpg",
    "duration": 180,
}


@pytest.fixture
async def phase1_db(tmp_path):
    path = tmp_path / "phase1.db"
    db = Database(path)
    await db.connect()
    yield db, path
    await db.close()


async def test_phase1_favorites_api(phase1_db):
    db, path = phase1_db
    # connect() must be safe to call repeatedly.
    await db.connect()
    assert path.is_file()

    assert await db.add_favorite(42, TRACK) is True
    # The same track must not be added twice for one user.
    assert await db.add_favorite(42, TRACK) is False

    favorites = await db.list_favorites(42)
    assert len(favorites) == 1
    track = favorites[0]
    assert track["track_id"] == "yt:abc"
    assert track["title"] == "Song A"
    assert track["artist"] == "Artist A"
    assert track["duration"] == 180
    assert track["thumbnail"] == "https://img/a.jpg"

    second_track = {
        **TRACK,
        "track_id": "sc:def",
        "title": "Song B",
        "url": "https://example.com/b",
    }
    assert await db.add_favorite(42, second_track) is True
    assert await db.add_favorite(99, TRACK) is True

    assert [item["track_id"] for item in await db.list_favorites(42)] == [
        "sc:def",
        "yt:abc",
    ]
    assert len(await db.list_favorites(99)) == 1
    assert await db.list_favorites(123) == []

    assert await db.remove_favorite(42, "yt:abc") is True
    assert await db.remove_favorite(42, "yt:abc") is False
    assert len(await db.list_favorites(42)) == 1
    # Removing a favorite must not touch another user's rows.
    assert len(await db.list_favorites(99)) == 1


async def test_phase1_schema_has_required_columns_and_index(phase1_db):
    _, path = phase1_db
    with sqlite3.connect(path) as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(favorites)")
        }
        indexes = {
            row[1] for row in connection.execute("PRAGMA index_list(favorites)")
        }

    assert {
        "user_id",
        "track_id",
        "title",
        "artist",
        "duration",
        "thumbnail",
        "url",
        "added_at",
    } <= columns
    assert "idx_favorites_user_added" in indexes


async def test_phase1_add_favorite_requires_track_id_and_title(phase1_db):
    db, _ = phase1_db
    with pytest.raises(ValueError, match="required"):
        await db.add_favorite(1, {"track_id": "", "title": "Title", "url": "u"})

    with pytest.raises(ValueError, match="required"):
        await db.add_favorite(1, {"track_id": "yt:abc", "title": "", "url": "u"})
