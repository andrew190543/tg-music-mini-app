"""Async SQLite repository for the music library, searches and listening history."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import aiosqlite

from .listening import is_completed, is_early_skip

MAX_SEARCH_HISTORY = 4
MAX_RECENT_PLAYS = 300
MAX_WAVE_RECOMMENDATIONS = 1000
MAX_PLAYLIST_TITLE = 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS favorites (
    user_id INTEGER NOT NULL,
    track_id TEXT NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL DEFAULT '',
    duration INTEGER NOT NULL DEFAULT 0,
    thumbnail TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    added_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, track_id)
);

CREATE INDEX IF NOT EXISTS idx_favorites_user_added
    ON favorites (user_id, added_at DESC);

CREATE TABLE IF NOT EXISTS search_history (
    user_id INTEGER NOT NULL,
    query TEXT NOT NULL,
    searched_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, query)
);

CREATE INDEX IF NOT EXISTS idx_search_history_user_time
    ON search_history (user_id, searched_at DESC);

CREATE TABLE IF NOT EXISTS playlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_playlists_user_created
    ON playlists (user_id, created_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS playlist_tracks (
    playlist_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    track_id TEXT NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL DEFAULT '',
    duration INTEGER NOT NULL DEFAULT 0,
    thumbnail TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    added_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (playlist_id, track_id),
    FOREIGN KEY (playlist_id) REFERENCES playlists(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_playlist_tracks_order
    ON playlist_tracks (playlist_id, position ASC);

CREATE TABLE IF NOT EXISTS listening_history (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    play_id TEXT NOT NULL,
    track_id TEXT NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    duration INTEGER NOT NULL,
    listened INTEGER NOT NULL,
    skipped INTEGER NOT NULL,
    from_search INTEGER NOT NULL,
    UNIQUE (user_id, play_id)
);

CREATE INDEX IF NOT EXISTS idx_recent_plays
    ON listening_history (user_id, id DESC);

CREATE TABLE IF NOT EXISTS wave_recommendations (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    wave_id TEXT NOT NULL,
    track_id TEXT NOT NULL,
    variant TEXT NOT NULL CHECK (variant IN ('favorites', 'personal')),
    play_id TEXT,
    early_skip INTEGER NOT NULL DEFAULT 0,
    completed INTEGER NOT NULL DEFAULT 0,
    saved INTEGER NOT NULL DEFAULT 0,
    UNIQUE (user_id, wave_id, track_id)
);

CREATE INDEX IF NOT EXISTS idx_wave_recent ON wave_recommendations (user_id, id DESC);
"""


def _normalize_duration(value: Any) -> int:
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        return 0
    return max(0, seconds)


def _normalize_query(query: str) -> str:
    return " ".join(str(query or "").split())


def _normalize_playlist_title(title: str) -> str:
    cleaned = " ".join(str(title or "").split())
    return cleaned[:MAX_PLAYLIST_TITLE]


class Database:
    """Small async wrapper around an ``aiosqlite`` connection."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    @property
    def connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def connect(self) -> None:
        async with self._lock:
            if self._conn is not None:
                return

            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = await aiosqlite.connect(self.path)
            self._conn.row_factory = aiosqlite.Row
            await self._conn.execute("PRAGMA journal_mode=WAL;")
            await self._conn.execute("PRAGMA foreign_keys=ON;")
            await self._conn.executescript(SCHEMA)
            # Trim histories saved with the previous limit, including inactive users.
            await self._conn.execute(
                """
                DELETE FROM search_history WHERE rowid IN (
                    SELECT rowid FROM (
                        SELECT rowid, ROW_NUMBER() OVER (
                            PARTITION BY user_id ORDER BY searched_at DESC, rowid DESC
                        ) AS position FROM search_history
                    ) WHERE position > ?
                );
                """,
                (MAX_SEARCH_HISTORY,),
            )
            await self._conn.commit()

    async def close(self) -> None:
        async with self._lock:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None

    async def ping(self) -> bool:
        cursor = await self.connection.execute("SELECT 1;")
        row = await cursor.fetchone()
        await cursor.close()
        return bool(row and row[0] == 1)

    async def add_favorite(self, user_id: int, track: dict[str, Any]) -> bool:
        """Insert or update a favorite track."""
        track_id = str(track.get("track_id") or "").strip()
        title = str(track.get("title") or "").strip()
        if not track_id or not title:
            raise ValueError("track_id and title are required")

        artist = str(track.get("artist") or "").strip()
        duration = _normalize_duration(track.get("duration"))
        thumbnail = str(track.get("thumbnail") or "").strip()
        url = str(track.get("url") or "").strip()

        async with self._lock:
            cursor = await self.connection.execute(
                "SELECT 1 FROM favorites WHERE user_id = ? AND track_id = ?;",
                (int(user_id), track_id),
            )
            existed = await cursor.fetchone() is not None
            await cursor.close()

            await self.connection.execute(
                """
                INSERT INTO favorites (
                    user_id, track_id, title, artist, duration, thumbnail, url, added_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id, track_id) DO UPDATE SET
                    title = excluded.title,
                    artist = excluded.artist,
                    duration = excluded.duration,
                    thumbnail = excluded.thumbnail,
                    url = excluded.url,
                    added_at = CURRENT_TIMESTAMP;
                """,
                (int(user_id), track_id, title, artist, duration, thumbnail, url),
            )
            if not existed:
                await self._mark_wave_save(user_id, track)
            await self.connection.commit()
            return not existed

    async def import_favorites(self, user_id: int, tracks: list[dict[str, Any]]) -> int:
        """Insert a confirmed batch without changing existing likes or wave metrics."""
        async with self._lock:
            try:
                # Favorites are read newest first, including ties on added_at.
                async with self.connection.executemany(
                    """
                    INSERT INTO favorites (user_id, track_id, title, artist, duration, thumbnail, url)
                    VALUES (:user_id, :track_id, :title, :artist, :duration, :thumbnail, :url)
                    ON CONFLICT(user_id, track_id) DO NOTHING;
                    """,
                    [{**track, "user_id": user_id} for track in reversed(tracks)],
                ) as cursor:
                    added = cursor.rowcount
                await self.connection.commit()
                return added
            except BaseException:
                await self.connection.rollback()
                raise

    async def remove_favorite(self, user_id: int, track_id: str) -> bool:
        cleaned_id = str(track_id or "").strip()
        if not cleaned_id:
            return False

        async with self._lock:
            cursor = await self.connection.execute(
                "DELETE FROM favorites WHERE user_id = ? AND track_id = ?;",
                (int(user_id), cleaned_id),
            )
            deleted = cursor.rowcount > 0
            await cursor.close()
            await self.connection.commit()
            return deleted

    async def list_favorites(self, user_id: int) -> list[dict[str, Any]]:
        async with self._lock:
            cursor = await self.connection.execute(
                """
                SELECT track_id, title, artist, duration, thumbnail, url, added_at
                FROM favorites
                WHERE user_id = ?
                ORDER BY added_at DESC, rowid DESC;
                """,
                (int(user_id),),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            return [dict(row) for row in rows]

    async def wave_variant(self, user_id: int, wave_id: str) -> str | None:
        async with self.connection.execute(
            "SELECT variant FROM wave_recommendations WHERE user_id = ? AND wave_id = ? LIMIT 1",
            (user_id, wave_id),
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None

    async def register_wave(
        self, user_id: int, wave_id: str, variant: str, tracks: list[dict[str, Any]]
    ) -> None:
        """Bound the experiment separately so loading pages cannot evict play history."""
        async with self._lock:
            await self.connection.executemany(
                """
                INSERT INTO wave_recommendations (user_id, wave_id, track_id, variant)
                VALUES (?, ?, ?, ?) ON CONFLICT(user_id, wave_id, track_id) DO NOTHING;
                """,
                [(user_id, wave_id, track["track_id"], variant) for track in tracks],
            )
            await self.connection.execute(
                """
                DELETE FROM wave_recommendations WHERE user_id = ? AND id <= (
                    SELECT id FROM wave_recommendations WHERE user_id = ?
                    ORDER BY id DESC LIMIT 1 OFFSET ?
                );
                """,
                (user_id, user_id, MAX_WAVE_RECOMMENDATIONS),
            )
            await self.connection.commit()

    async def _mark_wave_save(self, user_id: int, track: dict[str, Any]) -> None:
        if track.get("wave_id"):
            await self.connection.execute(
                """UPDATE wave_recommendations SET saved = 1
                   WHERE user_id = ? AND wave_id = ? AND track_id = ?""",
                (user_id, track["wave_id"], track["track_id"]),
            )

    async def record_play(self, user_id: int, play: dict[str, Any]) -> None:
        """One row per playback, even if progress reports arrive out of order."""
        meaningful = play["skipped"] or play["listened"] * 2 >= play["duration"]
        wave_id = play.get("wave_id")
        if not meaningful and not wave_id:
            return
        async with self._lock:
            if wave_id:
                # Attribute only the first actual playback of each recommendation.
                await self.connection.execute(
                    """
                    UPDATE wave_recommendations
                    SET play_id = :play_id,
                        early_skip = MAX(early_skip, :early_skip),
                        completed = MAX(completed, :completed)
                    WHERE user_id = :user_id AND wave_id = :wave_id AND track_id = :track_id
                      AND (play_id IS NULL OR play_id = :play_id);
                    """,
                    {
                        **play,
                        "user_id": user_id,
                        "early_skip": is_early_skip(play),
                        "completed": is_completed(play),
                    },
                )
                if not meaningful:
                    await self.connection.commit()
                    return
            await self.connection.execute(
                """
                INSERT INTO listening_history
                    (user_id, play_id, track_id, title, artist, duration,
                     listened, skipped, from_search)
                VALUES (:user_id, :play_id, :track_id, :title, :artist, :duration,
                        :listened, :skipped, :from_search)
                ON CONFLICT(user_id, play_id) DO UPDATE SET
                    listened = excluded.listened,
                    duration = excluded.duration,
                    skipped = excluded.skipped
                WHERE excluded.track_id = listening_history.track_id
                  AND excluded.listened > listening_history.listened;
                """,
                {**play, "user_id": user_id},
            )
            await self.connection.execute(
                """
                DELETE FROM listening_history
                WHERE user_id = ? AND id <= (
                    SELECT id FROM listening_history
                    WHERE user_id = ? ORDER BY id DESC LIMIT 1 OFFSET ?
                );
                """,
                (user_id, user_id, MAX_RECENT_PLAYS),
            )
            await self.connection.commit()

    async def recent_plays(self, user_id: int) -> list[dict[str, Any]]:
        async with self.connection.execute(
            """
            SELECT track_id, title, artist, duration, listened, skipped, from_search
            FROM listening_history WHERE user_id = ? ORDER BY id DESC LIMIT ?;
            """,
            (user_id, MAX_RECENT_PLAYS),
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def playlist_seeds(self, user_id: int) -> list[dict[str, Any]]:
        """Read a user's recent playlist additions without one query per playlist."""
        async with self.connection.execute(
            """
            SELECT t.track_id, t.title, t.artist, t.duration
            FROM playlist_tracks AS t JOIN playlists AS p ON p.id = t.playlist_id
            WHERE p.user_id = ? ORDER BY t.added_at DESC, t.rowid DESC LIMIT ?;
            """,
            (user_id, MAX_RECENT_PLAYS),
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def add_search_history(self, user_id: int, query: str) -> None:
        cleaned = _normalize_query(query)
        if not cleaned:
            return

        async with self._lock:
            # Refresh rowid too, so repeats within the same second sort first.
            await self.connection.execute(
                """
                INSERT OR REPLACE INTO search_history (user_id, query)
                VALUES (?, ?);
                """,
                (int(user_id), cleaned),
            )
            await self.connection.execute(
                """
                DELETE FROM search_history
                WHERE user_id = ?
                  AND query NOT IN (
                      SELECT query
                      FROM search_history
                      WHERE user_id = ?
                      ORDER BY searched_at DESC, rowid DESC
                      LIMIT ?
                  );
                """,
                (int(user_id), int(user_id), MAX_SEARCH_HISTORY),
            )
            await self.connection.commit()

    async def list_search_history(
        self, user_id: int, limit: int = MAX_SEARCH_HISTORY
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), MAX_SEARCH_HISTORY))
        async with self._lock:
            cursor = await self.connection.execute(
                """
                SELECT query, searched_at
                FROM search_history
                WHERE user_id = ?
                ORDER BY searched_at DESC, rowid DESC
                LIMIT ?;
                """,
                (int(user_id), safe_limit),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            return [dict(row) for row in rows]

    async def delete_search_query(self, user_id: int, query: str) -> bool:
        cleaned = _normalize_query(query)
        if not cleaned:
            return False

        async with self._lock:
            cursor = await self.connection.execute(
                "DELETE FROM search_history WHERE user_id = ? AND query = ?;",
                (int(user_id), cleaned),
            )
            deleted = cursor.rowcount > 0
            await cursor.close()
            await self.connection.commit()
            return deleted

    async def clear_search_history(self, user_id: int) -> int:
        async with self._lock:
            cursor = await self.connection.execute(
                "DELETE FROM search_history WHERE user_id = ?;",
                (int(user_id),),
            )
            deleted = max(0, cursor.rowcount)
            await cursor.close()
            await self.connection.commit()
            return deleted

    async def create_playlist(
        self, user_id: int, title: str
    ) -> dict[str, Any]:
        cleaned = _normalize_playlist_title(title)
        if not cleaned:
            raise ValueError("Playlist title is required")

        async with self._lock:
            cursor = await self.connection.execute(
                """
                INSERT INTO playlists (user_id, title, created_at)
                VALUES (?, ?, CURRENT_TIMESTAMP);
                """,
                (int(user_id), cleaned),
            )
            playlist_id = cursor.lastrowid
            await cursor.close()
            await self.connection.commit()

            cursor = await self.connection.execute(
                """
                SELECT id, user_id, title, created_at
                FROM playlists
                WHERE id = ?;
                """,
                (playlist_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            return dict(row) if row else {"id": playlist_id, "title": cleaned}

    async def list_playlists(self, user_id: int) -> list[dict[str, Any]]:
        async with self._lock:
            cursor = await self.connection.execute(
                """
                SELECT
                    p.id,
                    p.user_id,
                    p.title,
                    p.created_at,
                    COUNT(pt.track_id) AS track_count,
                    (
                        SELECT json_group_array(thumbnail)
                        FROM (
                            SELECT thumbnail FROM playlist_tracks
                            WHERE playlist_id = p.id
                            ORDER BY position
                            LIMIT 4
                        )
                    ) AS covers
                FROM playlists p
                LEFT JOIN playlist_tracks pt ON pt.playlist_id = p.id
                WHERE p.user_id = ?
                GROUP BY p.id
                ORDER BY p.created_at DESC, p.id DESC;
                """,
                (int(user_id),),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            return [dict(row, covers=json.loads(row["covers"])) for row in rows]

    async def playlist_owned(self, user_id: int, playlist_id: int) -> bool:
        async with self._lock:
            cursor = await self.connection.execute(
                "SELECT 1 FROM playlists WHERE id = ? AND user_id = ?;",
                (int(playlist_id), int(user_id)),
            )
            owned = await cursor.fetchone() is not None
            await cursor.close()
            return owned

    async def delete_playlist(self, user_id: int, playlist_id: int) -> bool:
        async with self._lock:
            cursor = await self.connection.execute(
                "DELETE FROM playlists WHERE id = ? AND user_id = ?;",
                (int(playlist_id), int(user_id)),
            )
            deleted = cursor.rowcount > 0
            await cursor.close()
            await self.connection.commit()
            return deleted

    async def list_playlist_tracks(
        self, user_id: int, playlist_id: int
    ) -> list[dict[str, Any]] | None:
        async with self._lock:
            cursor = await self.connection.execute(
                "SELECT 1 FROM playlists WHERE id = ? AND user_id = ?;",
                (int(playlist_id), int(user_id)),
            )
            owned = await cursor.fetchone() is not None
            await cursor.close()
            if not owned:
                return None

            cursor = await self.connection.execute(
                """
                SELECT track_id, title, artist, duration, thumbnail, url, position, added_at
                FROM playlist_tracks
                WHERE playlist_id = ?
                ORDER BY position ASC, added_at ASC;
                """,
                (int(playlist_id),),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            return [dict(row) for row in rows]

    async def add_track_to_playlist(
        self, user_id: int, playlist_id: int, track: dict[str, Any]
    ) -> bool | None:
        track_id = str(track.get("track_id") or "").strip()
        title = str(track.get("title") or "").strip()
        if not track_id or not title:
            raise ValueError("track_id and title are required")

        artist = str(track.get("artist") or "").strip()
        duration = _normalize_duration(track.get("duration"))
        thumbnail = str(track.get("thumbnail") or "").strip()
        url = str(track.get("url") or "").strip()

        async with self._lock:
            cursor = await self.connection.execute(
                "SELECT 1 FROM playlists WHERE id = ? AND user_id = ?;",
                (int(playlist_id), int(user_id)),
            )
            owned = await cursor.fetchone() is not None
            await cursor.close()
            if not owned:
                return None

            cursor = await self.connection.execute(
                "SELECT 1 FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?;",
                (int(playlist_id), track_id),
            )
            existed = await cursor.fetchone() is not None
            await cursor.close()
            if existed:
                return False

            cursor = await self.connection.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 FROM playlist_tracks WHERE playlist_id = ?;",
                (int(playlist_id),),
            )
            row = await cursor.fetchone()
            await cursor.close()
            next_pos = int(row[0]) if row else 0

            await self.connection.execute(
                """
                INSERT INTO playlist_tracks (
                    playlist_id, position, track_id, title, artist, duration, thumbnail, url, added_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP);
                """,
                (
                    int(playlist_id),
                    next_pos,
                    track_id,
                    title,
                    artist,
                    duration,
                    thumbnail,
                    url,
                ),
            )
            await self._mark_wave_save(user_id, track)
            await self.connection.commit()
            return True

    async def remove_track_from_playlist(
        self, user_id: int, playlist_id: int, track_id: str
    ) -> bool:
        cleaned_id = str(track_id or "").strip()
        if not cleaned_id:
            return False

        async with self._lock:
            cursor = await self.connection.execute(
                """
                DELETE FROM playlist_tracks
                WHERE playlist_id = ?
                  AND track_id = ?
                  AND EXISTS (
                      SELECT 1 FROM playlists WHERE id = ? AND user_id = ?
                  );
                """,
                (int(playlist_id), cleaned_id, int(playlist_id), int(user_id)),
            )
            deleted = cursor.rowcount > 0
            await cursor.close()
            await self.connection.commit()
            return deleted
