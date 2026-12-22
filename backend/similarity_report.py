"""Chronological, read-only evaluation of co-listening. No user or song IDs in output."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from itertools import groupby
from operator import itemgetter
from pathlib import Path

from config import load_settings
from .similarity import MIN_PAIRS, Neighbors, play_keys


@dataclass
class Evaluation:
    pairs: int = 0
    reliable: int = 0
    transitions: int = 0
    predictions: int = 0
    hits: int = 0
    frequency_hits: int = 0

    def test_next(self, model: Neighbors, key: str) -> None:
        # Both predictions must be made before the next play is observed.
        if not key or not model.last or key == model.last:
            return
        self.transitions += 1
        choices = model.similarities()
        if not choices:
            return
        self.predictions += 1
        self.hits += max(choices, key=choices.get) == key
        frequent = next(k for k, _ in model.frequency.most_common(2) if k != model.last)
        self.frequency_hits += frequent == key

    def count_pairs(self, model: Neighbors) -> None:
        for key, neighbors in model.links.items():
            for other, count in neighbors.items():
                if key < other:
                    self.pairs += 1
                    self.reliable += count >= MIN_PAIRS

    def summary(self, label: str) -> str:
        text = f"{label} — пар {self.pairs}, повторившихся {self.reliable}"
        if not self.predictions:
            return f"{text}. Пока нет прогнозов для проверки (переходов {self.transitions})."
        return (
            f"{text}. Прогнозов {self.predictions}/{self.transitions}, "
            f"совпадений по сходству {self.hits}/{self.predictions}, "
            f"по частоте {self.frequency_hits}/{self.predictions}."
        )


def similarity_report(path: Path) -> str:
    empty = "Пока нет истории прослушиваний."
    if not path.is_file():
        return empty
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='listening_history'"
        ).fetchone():
            return empty
        rows = db.execute(
            """SELECT user_id, track_id, artist, duration, listened, skipped
               FROM listening_history ORDER BY user_id, id"""
        )
        track_stats, artist_stats = Evaluation(), Evaluation()
        users = events = positives = 0
        for _, history in groupby(rows, itemgetter("user_id")):
            users += 1
            tracks, artists = Neighbors(), Neighbors()
            for row in history:
                track, artist = play_keys(dict(row))
                events += 1
                positives += bool(track)
                track_stats.test_next(tracks, track)
                artist_stats.test_next(artists, artist)
                tracks.observe(track)
                artists.observe(artist)
            track_stats.count_pairs(tracks)
            artist_stats.count_pairs(artists)
        if not users:
            return empty
        shared = db.execute(
            """SELECT COUNT(*) FROM (
                   SELECT track_id FROM listening_history
                   WHERE NOT skipped AND listened * 2 >= duration
                   GROUP BY track_id HAVING COUNT(DISTINCT user_id) >= 2
               )"""
        ).fetchone()[0]
    return "\n".join((
        f"Слушателей {users}, воспроизведений {events}, прослушано от половины {positives}.",
        track_stats.summary("Треки"),
        artist_stats.summary("Исполнители"),
        f"Треков с пересечением между слушателями {shared}.",
    ))


if __name__ == "__main__":
    print(similarity_report(load_settings().db_path))
