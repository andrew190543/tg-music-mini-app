"""Co-listening within a single person's chronological history."""

from collections import Counter, defaultdict
from math import sqrt
from typing import Any


MIN_PAIRS = 2


def artist_key(name: str) -> str:
    primary = name.split(", ", 1)[0]
    return " ".join(primary.casefold().replace("ё", "е").split())


def play_keys(play: dict[str, Any]) -> tuple[str, str]:
    # Keep skips in the sequence as boundaries instead of bridging across them.
    if play["skipped"] or play["listened"] * 2 < play["duration"]:
        return "", ""
    return play["track_id"], artist_key(play["artist"])


class Neighbors:
    """Count adjacent plays, without counting A-B-A twice for a single B."""

    def __init__(self) -> None:
        self.frequency: Counter[str] = Counter()
        self.links: dict[str, Counter[str]] = defaultdict(Counter)
        self.last = ""
        self._paired_with = ""

    def observe(self, key: str) -> None:
        previous = self.last
        self.last = key
        if key:
            self.frequency[key] += 1
        if not key or not previous or key == previous or key == self._paired_with:
            self._paired_with = ""
            return
        self.links[previous][key] += 1
        self.links[key][previous] += 1
        self._paired_with = previous

    def similarities(self) -> dict[str, float]:
        """Normalize shared plays so frequent items don't win by volume alone."""
        return {
            key: count / sqrt(self.frequency[self.last] * self.frequency[key])
            for key, count in self.links.get(self.last, {}).items()
            if count >= MIN_PAIRS
        }


def apply_history_similarity(
    profile: list[dict[str, Any]], recent_plays: list[dict[str, Any]]
) -> None:
    """Annotate existing seeds only. The repository returns newest plays first."""
    if len(recent_plays) < 2 * MIN_PAIRS or not play_keys(recent_plays[0])[0]:
        return
    tracks, artists = Neighbors(), Neighbors()
    for play in reversed(recent_plays):
        track, artist = play_keys(play)
        tracks.observe(track)
        artists.observe(artist)

    by_track, by_artist = tracks.similarities(), artists.similarities()
    if not by_track and not by_artist:
        return

    skips: Counter[str] = Counter()
    for item in profile:
        skips[artist_key(item["artist"])] += item["skips"]
    for item in profile:
        key = artist_key(item["artist"])
        if item["taste_score"] <= 0 or item["skips"] or (key and skips[key] >= 2):
            continue
        affinity = max(by_track.get(item["track_id"], 0), by_artist.get(key, 0))
        if affinity:
            item["history_similarity"] = affinity
