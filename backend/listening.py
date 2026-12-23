"""Turn a user's library and recent playbacks into weighted radio seeds."""

from typing import Any

from .similarity import apply_history_similarity


def is_early_skip(play: dict[str, Any]) -> bool:
    return bool(play["skipped"] and play["listened"] < 10 and play["listened"] * 2 < play["duration"])


def is_completed(play: dict[str, Any]) -> bool:
    return play["listened"] * 10 >= play["duration"] * 9


def build_taste_profile(
    favorites: list[dict[str, Any]],
    playlist_tracks: list[dict[str, Any]],
    plays: list[dict[str, Any]],
    *,
    favorites_only: bool = False,
) -> list[dict[str, Any]]:
    tracks: dict[str, dict[str, Any]] = {}

    def entry(track: dict[str, Any]) -> dict[str, Any]:
        track_id = track["track_id"]
        if track_id not in tracks:
            tracks[track_id] = {
                "track_id": track_id,
                "artist": track["artist"],
                "title": track["title"],
                "duration": track["duration"],
                "taste_score": 0,
                "skips": 0,
            }
        return tracks[track_id]

    for favorite in favorites:
        entry(favorite)["taste_score"] += 10
    if favorites_only:
        # The control keeps the same repeat exclusions without weighting feedback.
        for track in playlist_tracks + plays:
            entry(track)
        return list(tracks.values())

    in_playlists: set[str] = set()
    for track in playlist_tracks:
        if track["track_id"] not in in_playlists:
            entry(track)["taste_score"] += 6
            in_playlists.add(track["track_id"])

    completed: set[str] = set()
    for play in plays:
        item = entry(play)
        listened = play["listened"]
        duration = play["duration"]
        if listened * 2 < duration:
            if play["skipped"]:
                item["skips"] += 1
                item["taste_score"] -= 4 if is_early_skip(play) else 1
            continue

        if is_completed(play):
            item["taste_score"] += 8 if play["track_id"] in completed else 4
            completed.add(play["track_id"])
        else:
            item["taste_score"] += 1
        if play["from_search"]:
            item["taste_score"] += 3

    profile = list(tracks.values())
    apply_history_similarity(profile, plays)
    return profile
