"""Resolve exported song metadata against this player's playable catalogue."""

import asyncio
import logging
import re
from typing import Any

from pydantic import BaseModel, Field

from . import audio_service as audio

logger = logging.getLogger(__name__)
PLAYABLE_ID = r"^(?:[A-Za-z0-9_-]{11}|deezer:[0-9]{1,20})$"


class Song(BaseModel):
    artist: str = Field(default="", max_length=300)
    title: str = Field(default="", max_length=300)
    duration: int = Field(default=0, ge=0, le=86400)
    video_id: str = Field(default="", pattern=r"^(?:[A-Za-z0-9_-]{11})?$")

    @property
    def has_recording(self) -> bool:
        return bool(self.video_id and self.title.strip() and self.artist.strip())


class PreviewRequest(BaseModel):
    user_id: int | None = Field(default=None, gt=0, le=2**63 - 1)
    songs: list[Song] = Field(min_length=1, max_length=100)

    @property
    def lookups(self) -> int:
        return sum(not song.has_recording for song in self.songs)


class ImportedTrack(BaseModel):
    track_id: str = Field(pattern=PLAYABLE_ID)
    title: str = Field(min_length=1, max_length=300, pattern=r"\S")
    artist: str = Field(default="", max_length=300)
    duration: int = Field(default=0, ge=0, le=86400)
    thumbnail: str = Field(default="", max_length=2000)


class SaveRequest(BaseModel):
    user_id: int | None = Field(default=None, gt=0, le=2**63 - 1)
    tracks: list[ImportedTrack] = Field(min_length=1, max_length=100)


def _choose(song: Song, results: list[dict[str, Any]]) -> tuple[str, dict | None]:
    """Only enable an unambiguous title, artist and edition match by default."""
    artist = audio._normalize_search_text(re.split(r"[,;]", song.artist)[0])
    clean_title = audio._strip_search_noise(song.title)
    title = audio._normalize_search_text(audio._main_search_title(clean_title))
    versions = audio._detect_track_variants(song.title)
    review = None
    review_artist = False
    for track in results:
        if not re.fullmatch(PLAYABLE_ID, track.get("track_id", "")):
            continue
        clean = audio._strip_search_noise(track.get("title"))
        _, names = audio._search_title_forms(clean)
        same_artist = bool(artist and audio._matches_search_artist(track, artist))
        if not title or title not in names:
            continue
        length = track.get("duration") or 0
        close = not song.duration or not length or abs(length - song.duration) <= 8
        if same_artist and versions == audio._search_track_variants(track) and close:
            return "match", track
        if review is None or (same_artist and not review_artist):
            review, review_artist = track, same_artist
    return ("review", review) if review else ("missing", None)


async def _resolve(song: Song) -> tuple[str, dict | None]:
    if song.video_id:
        # A Takeout library export already specifies the exact recording.
        title, artist, duration = song.title, song.artist, song.duration
        if not song.has_recording:
            data = await audio._run_in_ytmusic_pool(
                audio._ytmusic_call_sync, "get_song", song.video_id
            )
            details = (data or {}).get("videoDetails") or {}
            if not details.get("title") or details.get("videoId") != song.video_id:
                return "missing", None
            title = details["title"]
            artist = audio._strip_topic_suffix(details.get("author") or "")
            duration = audio._coerce_duration(details.get("lengthSeconds"))
        return "match", {
            "track_id": song.video_id, "title": title, "artist": artist,
            "duration": duration,
            "thumbnail": f"https://i.ytimg.com/vi/{song.video_id}/hqdefault.jpg",
        }

    query = f"{song.artist} {song.title}".strip()
    if not song.title.strip() or "://" in query:
        return "missing", None
    return _choose(song, await audio.search_tracks(query, limit=8))


async def preview(songs: list[Song]) -> list[dict[str, Any]]:
    slots = asyncio.Semaphore(3)

    async def resolve_one(song: Song) -> dict[str, Any]:
        async with slots:
            try:
                status, track = await asyncio.wait_for(_resolve(song), timeout=15)
                if track:
                    track = ImportedTrack.model_validate(track).model_dump()
                return {"status": status, "track": track}
            except Exception as exc:
                logger.warning("Import lookup failed (%s)", type(exc).__name__)
                return {"status": "error", "track": None}

    return await asyncio.gather(*(resolve_one(song) for song in songs))
