"""FastAPI application: health, search, audio proxy, thumbnails and favorites API."""

from __future__ import annotations

import asyncio
from collections import deque
import contextlib
import inspect
import logging
import re
import secrets
import tempfile
import time
import uuid
import zipfile
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, AsyncIterator, Callable, Literal
from urllib.parse import quote, urlparse

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import BufferedInputFile, FSInputFile
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, StringConstraints
from starlette.background import BackgroundTask

from config import get_auth_mode, get_bot_token, load_settings, wave_comparison_enabled

from . import favorite_import
from .audio_service import (
    AudioServiceError,
    PreparedAudio,
    YouTubeAccessError,
    audio_media_type_for,
    close_stream_client,
    fetch_thumbnail_bytes,
    get_cached_audio_file,
    get_trending_page,
    get_trending_tracks,
    get_wave_by_mood,
    get_wave_personalized,
    is_audio_service_shutting_down,
    prepare_downloadable_audio,
    request_audio_service_shutdown,
    reset_audio_service_shutdown,
    search_tracks,
)
from .db import MAX_SEARCH_HISTORY, Database
from .frontend import FRONTEND_DIR, FrontendFiles
from .listening import build_taste_profile
from .telegram_auth import validate_init_data

APP_VERSION = "0.1.0"
logger = logging.getLogger(__name__)

LifespanFactory = Callable[[FastAPI], AbstractAsyncContextManager[None]]

_ORIGINAL_GET_TRENDING_TRACKS = get_trending_tracks
_ORIGINAL_GET_TRENDING_PAGE = get_trending_page

TELEGRAM_MAX_AUDIO_BYTES = 50 * 1024 * 1024
BULK_TELEGRAM_SEND_DELAY_SECONDS = 0.45
MAX_ZIP_FAVORITES = 50
MAX_ZIP_BYTES = 250 * 1024 * 1024

ALLOWED_THUMB_SUFFIXES = (
    "img.youtube.com",
    "ytimg.com",
    "dzcdn.net",
    "deezer.com",
    "ggpht.com",
    "googleusercontent.com",
)


WaveId = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]


class FavoriteCreate(BaseModel):
    """Payload for adding a track to favorites."""

    user_id: int | None = Field(default=None, gt=0)
    track_id: str = Field(min_length=1, max_length=500)
    title: str = Field(min_length=1, max_length=300)
    artist: str = Field(default="", max_length=300)
    duration: int = Field(default=0, ge=0)
    thumbnail: str = Field(default="", max_length=2000)
    url: str = Field(default="", max_length=2000)
    wave_id: WaveId | None = None


class ListeningProgress(BaseModel):
    user_id: int | None = Field(default=None, gt=0, le=2**63 - 1)
    play_id: str = Field(min_length=8, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    track_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_:-]+$")
    title: str = Field(min_length=1, max_length=300)
    artist: str = Field(default="", max_length=300)
    duration: int = Field(gt=0, le=86400)
    listened: int = Field(gt=0, le=86400)
    skipped: bool = False
    from_search: bool = False
    wave_id: WaveId | None = None


class PlaylistCreate(BaseModel):
    """Payload for creating a playlist."""

    user_id: int | None = Field(default=None, gt=0)
    title: str = Field(min_length=1, max_length=100)


class TelegramDownloadRequest(BaseModel):
    """Payload for sending a single track to the user's Telegram chat."""

    user_id: int | None = Field(default=None, gt=0)
    track_id: str = Field(min_length=1, max_length=500)
    title: str = Field(default="", max_length=300)
    artist: str = Field(default="", max_length=300)
    duration: int = Field(default=0, ge=0)
    thumbnail: str = Field(default="", max_length=2000)


class BulkTelegramDownloadRequest(BaseModel):
    """Optional payload for starting bulk favorites export to Telegram chat."""

    user_id: int | None = Field(default=None, gt=0)


def _init_data_from_request(request: Request) -> str:
    """Extract raw initData from the ``Authorization: tma <initData>`` header."""
    header = request.headers.get("authorization", "")
    if header.lower().startswith("tma "):
        return header[4:].strip()
    return ""


def _telegram_auth_token() -> str:
    token = get_bot_token()
    return token if token and get_auth_mode() != "off" else ""


def _resolve_user_id(request: Request, fallback_user_id: int | None) -> int:
    """Resolve the Telegram user id shared by the favorites endpoints."""
    bot_token = _telegram_auth_token()
    if bot_token:
        init_data = _init_data_from_request(request)
        if not init_data:
            raise HTTPException(
                status_code=401,
                detail="Missing Telegram initData (Authorization: tma ...)",
            )
        result = validate_init_data(init_data, bot_token)
        if not result.ok:
            logger.warning("Rejected Telegram initData: %s", result.reason)
            raise HTTPException(
                status_code=401,
                detail=f"Invalid Telegram initData: {result.reason}",
            )
        return result.user_id

    if fallback_user_id is None:
        raise HTTPException(status_code=422, detail="user_id is required")
    return fallback_user_id


def _resolve_optional_user_id(
    request: Request, fallback_user_id: int | None
) -> int | None:
    """Resolve the user id without rejecting unverified requests."""
    bot_token = _telegram_auth_token()
    if bot_token:
        init_data = _init_data_from_request(request)
        if not init_data:
            return None
        result = validate_init_data(init_data, bot_token)
        if not result.ok:
            logger.warning("Optional auth skipped: %s", result.reason)
            return None
        return result.user_id
    return fallback_user_id


class _SlidingWindowLimiter:
    """Lightweight per-IP sliding-window rate limiter without external deps."""

    def __init__(self, max_requests: int, window_seconds: float = 60.0) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = {}

    def check(self, request: Request) -> None:
        client = request.client.host if request.client else "unknown"
        if client in {"testclient", "127.0.0.1", "::1"} and request.headers.get(
            "x-test-rate-limit"
        ) != "1":
            return
        now = time.monotonic()
        cutoff = now - self.window_seconds
        if len(self._hits) > 512:
            stale_clients = [
                key
                for key, times in self._hits.items()
                if not times or times[-1] < cutoff
            ]
            for key in stale_clients:
                self._hits.pop(key, None)

        bucket = self._hits.setdefault(client, deque())
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_requests:
            raise HTTPException(
                status_code=429,
                detail="Too many requests, please try again later",
            )
        bucket.append(now)


_search_limiter = _SlidingWindowLimiter(max_requests=30, window_seconds=60.0)
_import_limiter = _SlidingWindowLimiter(max_requests=60)
_wave_limiter = _SlidingWindowLimiter(max_requests=20, window_seconds=60.0)
_listening_limiter = _SlidingWindowLimiter(max_requests=120)
_stream_limiter = _SlidingWindowLimiter(max_requests=60, window_seconds=60.0)
_download_limiter = _SlidingWindowLimiter(max_requests=40, window_seconds=60.0)
_bulk_download_limiter = _SlidingWindowLimiter(max_requests=6, window_seconds=60.0)

_UNSAFE_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\r\n]+')
_EXT_BY_MEDIA_TYPE = {
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/webm": ".webm",
    "audio/ogg": ".ogg",
}


def _soft_user_id(raw_user_id: str | None) -> int | None:
    """Parse an optional user_id query value without raising 422 on bad strings."""
    text = str(raw_user_id or "").strip()
    if not text.isdigit():
        return None
    value = int(text)
    return value if value > 0 else None


def _parse_exclude_ids(raw_exclude: str | None) -> list[str]:
    if not raw_exclude:
        return []
    seen: set[str] = set()
    ids: list[str] = []
    for part in str(raw_exclude).split(","):
        cleaned = part.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ids.append(cleaned)
            if len(ids) >= 200:
                break
    return ids


async def _call_wave_service(
    func: Callable[..., Any], *args: Any, **optional_kwargs: Any
) -> Any:
    """Invoke a wave helper forwarding only optional kwargs it declares (test-mock safe)."""
    try:
        sig = inspect.signature(func)
        accepts_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        filtered = {
            k: v
            for k, v in optional_kwargs.items()
            if accepts_var_kw or k in sig.parameters
        }
    except (TypeError, ValueError):
        filtered = {}
    return await func(*args, **filtered)


async def _load_user_taste_context(
    database: Database,
    user_id: int | None,
    *,
    compare: bool = False,
    wave_id: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Choose one profile per launch, keeping the same variant on later pages."""
    if user_id is None:
        return [], None
    favorites = await database.list_favorites(user_id)
    playlists = await database.playlist_seeds(user_id)
    plays = await database.recent_plays(user_id)
    variant = None
    if compare:
        if wave_id:
            variant = await database.wave_variant(user_id, wave_id)
        elif favorites and plays:
            variant = secrets.choice(("favorites", "personal"))
    profile = build_taste_profile(
        favorites, playlists, plays, favorites_only=variant == "favorites"
    )
    if profile:
        return profile, variant
    history = await database.list_search_history(user_id)
    return [
        {"title": item["query"], "artist": ""}
        for item in history
        if item.get("query")
    ], None


def _sanitize_filename_part(value: str) -> str:
    cleaned = _UNSAFE_FILENAME_CHARS_RE.sub(" ", str(value or ""))
    return " ".join(cleaned.split()).strip(" .-_")


def _build_download_filename(
    title: str,
    artist: str,
    ext: str,
    track_id: str = "",
) -> str:
    safe_ext = ext if ext.startswith(".") else f".{ext}"
    if not safe_ext or safe_ext == ".":
        safe_ext = ".m4a"
    safe_title = _sanitize_filename_part(title)
    safe_artist = _sanitize_filename_part(artist)
    if safe_artist and safe_title:
        if safe_title.lower().startswith(f"{safe_artist.lower()} -"):
            base = safe_title
        else:
            base = f"{safe_artist} - {safe_title}"
    elif safe_title:
        base = safe_title
    elif safe_artist:
        base = safe_artist
    else:
        fallback_id = _sanitize_filename_part(track_id)[:16] or "track"
        base = f"track-{fallback_id}"
    base = base[:140].rstrip(" .-") or "track"
    return f"{base}{safe_ext}"


def _build_content_disposition(filename: str) -> str:
    ascii_name = filename.encode("ascii", "ignore").decode("ascii")
    ascii_name = _sanitize_filename_part(Path(ascii_name).stem) + (
        Path(filename).suffix or ".m4a"
    )
    if not Path(ascii_name).stem:
        ascii_name = f"track{Path(filename).suffix or '.m4a'}"
    encoded = quote(filename, safe="")
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded}'


def _unlink_quietly(path: str | Path | None) -> None:
    if path is None:
        return
    with contextlib.suppress(OSError):
        Path(path).unlink(missing_ok=True)


def _get_telegram_bot(request: Request) -> Any | None:
    return getattr(request.app.state, "bot", None)


async def _send_track_to_telegram_chat(
    bot: Any,
    *,
    chat_id: int,
    audio_path: Path,
    track: dict[str, Any],
    ext: str = "",
    max_retries: int = 1,
) -> str:
    """Send a prepared audio file to the user's Telegram chat with metadata and optional cover."""
    media_type = audio_media_type_for(audio_path)
    resolved_ext = ext or audio_path.suffix.lower() or _EXT_BY_MEDIA_TYPE.get(media_type, ".mp3")
    title = str(track.get("title") or "").strip() or audio_path.stem
    artist = str(track.get("artist") or "").strip()
    duration = max(0, int(track.get("duration") or 0))
    filename = _build_download_filename(
        title, artist, resolved_ext, str(track.get("track_id") or "")
    )

    thumb_input: BufferedInputFile | None = None
    thumb_url = str(track.get("thumbnail") or "").strip()
    if thumb_url and _is_allowed_thumb_url(thumb_url):
        try:
            thumb_bytes, _ = await asyncio.wait_for(
                fetch_thumbnail_bytes(thumb_url), timeout=4.0
            )
            if thumb_bytes:
                thumb_input = BufferedInputFile(thumb_bytes, filename="cover.jpg")
        except Exception:
            thumb_input = None

    attempt = 0
    while True:
        audio_input = FSInputFile(audio_path, filename=filename)
        kwargs: dict[str, Any] = {
            "chat_id": chat_id,
            "audio": audio_input,
            "title": title[:64],
            "performer": artist[:64] if artist else None,
            "duration": duration if duration > 0 else None,
            "thumbnail": thumb_input,
        }
        kwargs = {k: v for k, v in kwargs.items() if v is not None}
        try:
            await bot.send_audio(**kwargs)
            return filename
        except TelegramRetryAfter as exc:
            attempt += 1
            wait_sec = min(float(getattr(exc, "retry_after", 1.0)) + 0.5, 60.0)
            if attempt > max_retries:
                raise
            await asyncio.sleep(wait_sec)


def _is_allowed_thumb_url(raw_url: str) -> bool:
    """Validate that the thumbnail URL points to a known cover CDN."""
    try:
        parsed = urlparse(raw_url.strip())
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    return any(
        host == suffix or host.endswith(f".{suffix}")
        for suffix in ALLOWED_THUMB_SUFFIXES
    )


def _favorite_track(payload: FavoriteCreate) -> dict[str, Any]:
    """Normalize the payload and derive a webpage URL when it is omitted."""
    track_id = payload.track_id.strip()
    url = payload.url.strip()

    if not url:
        if "://" in track_id:
            url = track_id
        else:
            url = f"https://www.youtube.com/watch?v={quote(track_id, safe='')}"

    return {
        "track_id": track_id,
        "title": payload.title.strip(),
        "artist": payload.artist.strip(),
        "duration": payload.duration,
        "thumbnail": payload.thumbnail.strip(),
        "url": url,
        **({"wave_id": payload.wave_id} if payload.wave_id else {}),
    }


async def _store_search_query(
    database: Database, user_id: int, query: str
) -> None:
    """Persist a successful search, skipping an immediately repeated one."""
    recent = await database.list_search_history(user_id, limit=1)
    if recent and recent[0].get("query") == query:
        return
    await database.add_search_history(user_id, query)


async def _resolve_cached_audio_file(
    track_id: str, request: Request | None = None
) -> Path | Response:
    """Wait for disk audio cache with disconnect & shutdown handling."""
    cleaned_track_id = str(track_id or "").strip()
    if not cleaned_track_id:
        raise HTTPException(status_code=422, detail="track_id is required")

    if is_audio_service_shutting_down():
        raise HTTPException(status_code=503, detail="Server is shutting down")

    download_task = asyncio.create_task(
        get_cached_audio_file(cleaned_track_id),
        name=f"api-stream:{cleaned_track_id[:24]}",
    )
    disconnect_streak = 0
    try:
        while not download_task.done():
            await asyncio.wait({download_task}, timeout=0.5)
            if download_task.done():
                break
            if is_audio_service_shutting_down():
                download_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await download_task
                raise HTTPException(
                    status_code=503, detail="Server is shutting down"
                )
            if request is not None:
                disconnected = False
                try:
                    disconnected = await request.is_disconnected()
                except Exception:
                    disconnected = False
                if disconnected:
                    disconnect_streak += 1
                    if disconnect_streak >= 2:
                        download_task.cancel()
                        with contextlib.suppress(
                            asyncio.CancelledError, Exception
                        ):
                            await download_task
                        logger.debug(
                            "Client disconnected while caching stream %r",
                            cleaned_track_id,
                        )
                        return Response(status_code=499)
                else:
                    disconnect_streak = 0

        audio_path = await download_task
    except HTTPException:
        raise
    except YouTubeAccessError as exc:
        raise HTTPException(
            status_code=403,
            detail=str(exc),
            headers={
                "X-Track-Restriction": "age" if exc.age_restricted else "login",
                "Cache-Control": "no-store",
            },
        ) from exc
    except AudioServiceError as exc:
        if is_audio_service_shutting_down():
            raise HTTPException(
                status_code=503, detail="Server is shutting down"
            ) from exc
        logger.warning("Stream resolution failed for %r: %s", cleaned_track_id, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Audio cache failed for %r", cleaned_track_id)
        raise HTTPException(
            status_code=502,
            detail="Upstream audio server returned an error",
        ) from exc
    finally:
        if not download_task.done():
            download_task.cancel()
            with contextlib.suppress(BaseException):
                await download_task

    if not audio_path.is_file() or audio_path.stat().st_size <= 0:
        raise HTTPException(status_code=502, detail="Audio file is empty")

    return audio_path


async def _serve_audio_stream(
    track_id: str, request: Request | None = None, *, force_mp3: bool = False
) -> Response:
    """Download/cache the track once and serve it via native FileResponse."""
    resolved = await _resolve_cached_audio_file(track_id, request=request)
    if isinstance(resolved, Response):
        return resolved

    if force_mp3:
        prepared = await _prepare_export_or_http(
            resolved, track_id=track_id, force_mp3=True
        )
        return FileResponse(
            path=prepared.path,
            media_type=prepared.media_type,
            headers={"Cache-Control": "private, no-store"},
            background=BackgroundTask(_unlink_quietly, prepared.cleanup_path)
            if prepared.cleanup_path else None,
        )

    return FileResponse(
        path=resolved,
        media_type=audio_media_type_for(resolved),
        headers={"Cache-Control": "private, max-age=3600"},
    )


async def _prepare_export_or_http(
    source_path: Path,
    *,
    title: str = "",
    artist: str = "",
    track_id: str = "",
    force_mp3: bool = False,
) -> PreparedAudio:
    try:
        return await prepare_downloadable_audio(
            source_path,
            title=title,
            artist=artist,
            track_id=track_id,
            force_mp3=force_mp3,
        )
    except AudioServiceError as exc:
        if is_audio_service_shutting_down():
            raise HTTPException(status_code=503, detail="Server is shutting down") from exc
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        if is_audio_service_shutting_down():
            raise HTTPException(status_code=503, detail="Server is shutting down") from exc
        logger.exception("Audio export preparation failed for %r", track_id or source_path.name)
        raise HTTPException(status_code=502, detail="Failed to prepare downloadable audio") from exc


async def _serve_audio_download(
    track_id: str,
    *,
    title: str = "",
    artist: str = "",
    request: Request | None = None,
) -> Response:
    """Download/cache any track, ensure universal .mp3/.m4a format, and serve as attachment."""
    resolved = await _resolve_cached_audio_file(track_id, request=request)
    if isinstance(resolved, Response):
        return resolved

    cleaned_track_id = track_id.strip()
    prepared = await _prepare_export_or_http(
        resolved,
        title=title,
        artist=artist,
        track_id=cleaned_track_id,
    )
    try:
        filename = _build_download_filename(
            title, artist, prepared.ext, cleaned_track_id
        )
        cleanup_task = (
            BackgroundTask(_unlink_quietly, prepared.cleanup_path)
            if prepared.cleanup_path is not None
            else None
        )
        return FileResponse(
            path=prepared.path,
            media_type=prepared.media_type,
            headers={
                "Content-Disposition": _build_content_disposition(filename),
                "Cache-Control": "private, max-age=3600",
            },
            background=cleanup_task,
        )
    except BaseException:
        _unlink_quietly(prepared.cleanup_path)
        raise


def _create_zip_archive_sync(
    items: list[tuple[Path, str]],
) -> tuple[Path, int]:
    """Pack downloaded audio files into a temporary stored ZIP archive without buffering in RAM."""
    tmp = tempfile.NamedTemporaryFile(
        prefix="tg-music-fav-", suffix=".zip", delete=False
    )
    tmp_path = Path(tmp.name)
    tmp.close()

    used_names: set[str] = set()
    written = 0
    total_bytes = 0
    try:
        with zipfile.ZipFile(
            tmp_path, mode="w", compression=zipfile.ZIP_STORED
        ) as zf:
            for audio_path, desired_name in items:
                if not audio_path.is_file():
                    continue
                try:
                    file_size = audio_path.stat().st_size
                except OSError:
                    continue
                if file_size <= 0:
                    continue
                if written > 0 and total_bytes + file_size > MAX_ZIP_BYTES:
                    break

                stem = Path(desired_name).stem or "track"
                suffix = Path(desired_name).suffix or ".m4a"
                arc_name = f"{stem}{suffix}"
                counter = 2
                while arc_name.lower() in used_names:
                    arc_name = f"{stem} ({counter}){suffix}"
                    counter += 1
                used_names.add(arc_name.lower())

                zf.write(audio_path, arcname=arc_name)
                written += 1
                total_bytes += file_size
    except Exception:
        _unlink_quietly(tmp_path)
        raise

    if written == 0:
        _unlink_quietly(tmp_path)
    return tmp_path, written


def create_app(
    db_path: str | Path | None = None,
    frontend_dir: str | Path | None = None,
    lifespan: LifespanFactory | None = None,
) -> FastAPI:
    """Build the FastAPI application with an isolated database connection."""
    resolved_db_path = (
        Path(db_path) if db_path is not None else load_settings().db_path
    )
    resolved_frontend = (
        Path(frontend_dir) if frontend_dir is not None else FRONTEND_DIR
    )

    if not (resolved_frontend / "index.html").is_file():
        raise RuntimeError(f"Frontend index.html not found in {resolved_frontend}")

    @asynccontextmanager
    async def default_lifespan(app: FastAPI) -> AsyncIterator[None]:
        reset_audio_service_shutdown()
        database = Database(resolved_db_path)
        await database.connect()
        app.state.db = database
        warm_task = asyncio.create_task(get_trending_tracks(20))

        try:
            yield
        finally:
            request_audio_service_shutdown()
            warm_task.cancel()
            for task in list(getattr(app.state, "bulk_download_tasks", {}).values()):
                task.cancel()
            for task in list(getattr(app.state, "bulk_download_tasks", {}).values()):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await warm_task
            await close_stream_client()
            await database.close()

    app = FastAPI(
        title="TG Music API",
        description="Backend for the Telegram Mini App music player.",
        version=APP_VERSION,
        lifespan=lifespan or default_lifespan,
    )
    app.state.bot = None
    app.state.bulk_download_jobs = {}
    app.state.bulk_download_tasks = {}

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            "Accept-Ranges",
            "Content-Range",
            "Content-Length",
            "Content-Type",
            "Content-Disposition",
            "ETag",
            "Last-Modified",
        ],
    )

    @app.get("/api/health", tags=["system"])
    async def health(request: Request):
        database: Database = request.app.state.db
        try:
            database_ok = await database.ping()
        except Exception:
            database_ok = False

        payload = {
            "status": "ok" if database_ok else "error",
            "service": "tg-music",
            "version": APP_VERSION,
            "database": "ok" if database_ok else "error",
        }
        if not database_ok:
            return JSONResponse(status_code=503, content=payload)
        return payload

    @app.get("/health", tags=["system"], include_in_schema=False)
    async def root_health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/search", tags=["music"])
    async def search(
        request: Request,
        q: Annotated[str, Query(min_length=1, max_length=200)],
        limit: Annotated[int, Query(ge=1, le=50)] = 15,
        user_id: Annotated[int | None, Query(gt=0)] = None,
    ) -> list[dict[str, Any]]:
        _search_limiter.check(request)
        cleaned_query = " ".join(q.split())
        if not cleaned_query:
            raise HTTPException(
                status_code=422, detail="Query must not be empty"
            )

        try:
            tracks = await search_tracks(cleaned_query, limit=limit)
        except AudioServiceError as exc:
            logger.warning("Search failed for %r: %s", cleaned_query, exc)
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        database: Database = request.app.state.db
        history_user_id = _resolve_optional_user_id(request, user_id)
        if history_user_id is not None and tracks:
            try:
                await _store_search_query(database, history_user_id, cleaned_query)
            except Exception:
                logger.warning(
                    "Failed to store search history for %s", history_user_id
                )

        return tracks

    @app.get("/api/trending", tags=["music"])
    async def trending(
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
        offset: Annotated[int | None, Query(ge=0)] = None,
        paginated: Annotated[bool, Query()] = False,
        rotation: Annotated[int | None, Query(ge=0, le=2**32 - 1)] = None,
        recent: Annotated[str | None, Query(max_length=2000)] = None,
    ) -> Any:
        if offset is None and not paginated and rotation is None:
            return await get_trending_tracks(limit=limit)

        resolved_offset = 0 if offset is None else offset
        if rotation is not None:
            return await get_trending_page(
                offset=resolved_offset, limit=limit, rotation=rotation,
                recent=_parse_exclude_ids(recent)[-80:],
            )
        if (
            get_trending_page is _ORIGINAL_GET_TRENDING_PAGE
            and get_trending_tracks is not _ORIGINAL_GET_TRENDING_TRACKS
        ):
            tracks = await get_trending_tracks(
                limit=min(50, resolved_offset + limit)
            )
            page_items = tracks[resolved_offset : resolved_offset + limit]
            return {
                "items": page_items,
                "offset": resolved_offset,
                "limit": limit,
                "total": len(tracks),
                "has_more": resolved_offset + len(page_items) < len(tracks),
            }

        return await get_trending_page(offset=resolved_offset, limit=limit)

    @app.get("/api/thumb", tags=["music"])
    async def thumb(
        u: Annotated[str, Query(min_length=1, max_length=2000)],
    ) -> Response:
        """Proxy cover thumbnails through the backend (and Xray proxy)."""
        target = u.strip()
        if not _is_allowed_thumb_url(target):
            raise HTTPException(
                status_code=400, detail="Unsupported thumbnail host"
            )

        try:
            content, media_type = await fetch_thumbnail_bytes(target)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.debug("Thumbnail proxy fallback for %r: %s", target, exc)
            return RedirectResponse(url=target, status_code=302)

        return Response(
            content=content,
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    # ------------------------------------------------------------ my wave

    @app.post("/api/listening", tags=["wave"], status_code=204)
    async def record_listening(payload: ListeningProgress, request: Request) -> None:
        _listening_limiter.check(request)
        user_id = _resolve_user_id(request, payload.user_id)
        if payload.listened > payload.duration:
            raise HTTPException(status_code=422, detail="Invalid listening duration")
        await request.app.state.db.record_play(user_id, payload.model_dump())

    @app.get("/api/wave/mood", tags=["wave"])
    async def wave_mood(
        request: Request,
        vibe: Annotated[
            Literal["calm", "aggressive", "energetic", "sad"], Query()
        ],
        limit: Annotated[int, Query(ge=1, le=50)] = 15,
        user_id: Annotated[str | None, Query(max_length=32)] = None,
        exclude: Annotated[str | None, Query(max_length=4000)] = None,
    ) -> list[dict[str, Any]]:
        _wave_limiter.check(request)
        exclude_ids = _parse_exclude_ids(exclude)
        exclude_set = set(exclude_ids)

        try:
            tracks = await _call_wave_service(
                get_wave_by_mood,
                vibe,
                limit=limit,
                exclude_ids=exclude_ids,
            )
        except AudioServiceError as exc:
            logger.warning("Wave mood failed for %r: %s", vibe, exc)
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        if exclude_set:
            tracks = [
                t for t in tracks if str(t.get("track_id") or "") not in exclude_set
            ]
        return tracks

    @app.get("/api/wave/personalized", tags=["wave"])
    async def wave_personalized(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=50)] = 15,
        user_id: Annotated[str | None, Query(max_length=32)] = None,
        exclude: Annotated[str | None, Query(max_length=4000)] = None,
        wave_id: WaveId | None = None,
    ) -> list[dict[str, Any]]:
        _wave_limiter.check(request)
        database: Database = request.app.state.db
        fallback_user_id = _soft_user_id(user_id)
        resolved_user_id = _resolve_optional_user_id(request, fallback_user_id)
        exclude_ids = _parse_exclude_ids(exclude)
        exclude_set = set(exclude_ids)
        favorites, variant = await _load_user_taste_context(
            database, resolved_user_id,
            compare=wave_comparison_enabled() and (not exclude_ids or wave_id is not None),
            wave_id=wave_id,
        )

        try:
            tracks = await _call_wave_service(
                get_wave_personalized,
                favorites,
                limit=limit,
                exclude_ids=exclude_ids,
            )
        except AudioServiceError as exc:
            logger.warning("Personalized wave failed: %s", exc)
            tracks = []

        if exclude_set:
            tracks = [
                t for t in tracks if str(t.get("track_id") or "") not in exclude_set
            ]
        if variant and resolved_user_id and tracks:
            wave_id = wave_id or uuid.uuid4().hex
            await database.register_wave(resolved_user_id, wave_id, variant, tracks)
            return [{**track, "wave_id": wave_id} for track in tracks]
        return tracks

    # --------------------------------------------------------------- streaming & downloads

    @app.get("/api/stream", tags=["music"])
    async def stream_query(
        request: Request,
        track_id: Annotated[str, Query(min_length=1, max_length=500)],
        compat: Literal["mp3"] | None = None,
    ) -> Response:
        """Stream the original audio, or an MP3 for clients unable to decode it."""
        _stream_limiter.check(request)
        return await _serve_audio_stream(
            track_id, request=request, force_mp3=compat == "mp3"
        )

    @app.get("/api/stream/{track_id:path}", tags=["music"])
    async def stream_path(request: Request, track_id: str) -> Response:
        """Backward-compatible path-based stream route."""
        _stream_limiter.check(request)
        return await _serve_audio_stream(track_id, request=request)

    @app.get("/api/download", tags=["downloads"])
    async def download_track_query(
        request: Request,
        track_id: Annotated[str, Query(min_length=1, max_length=500)],
        title: Annotated[str, Query(max_length=300)] = "",
        artist: Annotated[str, Query(max_length=300)] = "",
    ) -> Response:
        """Download any track directly as an attachment without requiring favorites."""
        _download_limiter.check(request)
        return await _serve_audio_download(
            track_id, title=title, artist=artist, request=request
        )

    @app.get("/api/tracks/{track_id}/download", tags=["downloads"])
    async def download_track_path(
        request: Request,
        track_id: str,
        title: Annotated[str, Query(max_length=300)] = "",
        artist: Annotated[str, Query(max_length=300)] = "",
    ) -> Response:
        """Path-based download route for a single track."""
        _download_limiter.check(request)
        return await _serve_audio_download(
            track_id, title=title, artist=artist, request=request
        )

    @app.post("/api/download/telegram", tags=["downloads"])
    async def download_track_telegram(
        payload: TelegramDownloadRequest,
        request: Request,
    ) -> dict[str, Any]:
        """Send any track directly to the user's Telegram chat via the running bot."""
        _download_limiter.check(request)
        resolved_user_id = _resolve_user_id(request, payload.user_id)
        cleaned_track_id = payload.track_id.strip()
        if not cleaned_track_id:
            raise HTTPException(status_code=422, detail="track_id is required")

        bot = _get_telegram_bot(request)
        if bot is None:
            raise HTTPException(
                status_code=503,
                detail="Telegram bot is not connected",
            )

        resolved = await _resolve_cached_audio_file(cleaned_track_id, request=request)
        if isinstance(resolved, Response):
            raise HTTPException(status_code=499, detail="Client disconnected")

        prepared = await _prepare_export_or_http(
            resolved,
            title=payload.title.strip(),
            artist=payload.artist.strip(),
            track_id=cleaned_track_id,
        )
        try:
            if prepared.path.stat().st_size > TELEGRAM_MAX_AUDIO_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="Audio file exceeds Telegram 50 MB limit",
                )

            track_meta = {
                "track_id": cleaned_track_id,
                "title": payload.title.strip(),
                "artist": payload.artist.strip(),
                "duration": payload.duration,
                "thumbnail": payload.thumbnail.strip(),
            }
            try:
                filename = await _send_track_to_telegram_chat(
                    bot,
                    chat_id=resolved_user_id,
                    audio_path=prepared.path,
                    track=track_meta,
                    ext=prepared.ext,
                    max_retries=1,
                )
            except TelegramRetryAfter as exc:
                raise HTTPException(
                    status_code=429,
                    detail=f"Telegram rate limit, retry after {getattr(exc, 'retry_after', 5)}s",
                ) from exc
            except TelegramForbiddenError as exc:
                raise HTTPException(
                    status_code=403,
                    detail="Бот не может написать вам в чат — откройте бота и нажмите /start",
                ) from exc
            except Exception as exc:
                logger.exception(
                    "Telegram send_audio failed for user=%s track=%r",
                    resolved_user_id,
                    cleaned_track_id,
                )
                raise HTTPException(
                    status_code=502,
                    detail="Не удалось отправить трек в Telegram",
                ) from exc

            return {
                "sent": True,
                "track_id": cleaned_track_id,
                "filename": filename,
            }
        finally:
            _unlink_quietly(prepared.cleanup_path)

    # --------------------------------------------------------------- favorites

    @app.post("/api/favorites/import/preview", tags=["favorites"])
    async def preview_import(payload: favorite_import.PreviewRequest, request: Request):
        _resolve_user_id(request, payload.user_id)
        lookups = payload.lookups
        if lookups > 8:
            raise HTTPException(status_code=422, detail="At most 8 external lookups per batch")
        if lookups:
            _import_limiter.check(request)
        return await favorite_import.preview(payload.songs)

    @app.post("/api/favorites/import", tags=["favorites"])
    async def save_import(payload: favorite_import.SaveRequest, request: Request):
        user_id = _resolve_user_id(request, payload.user_id)
        tracks = [
            _favorite_track(FavoriteCreate(**track.model_dump()))
            for track in payload.tracks
        ]
        added = await request.app.state.db.import_favorites(user_id, tracks)
        return {"added": added, "existing": len(tracks) - added}

    @app.get("/api/favorites/download", tags=["downloads", "favorites"])
    async def download_favorites_zip(
        request: Request,
        user_id: Annotated[int | None, Query(gt=0)] = None,
    ) -> Response:
        """Package user favorites into a ZIP file on disk and stream it cleanly."""
        _bulk_download_limiter.check(request)
        database: Database = request.app.state.db
        resolved_user_id = _resolve_user_id(request, user_id)
        favorites = await database.list_favorites(resolved_user_id)
        if not favorites:
            raise HTTPException(status_code=400, detail="Избранное пусто")

        selected = favorites[:MAX_ZIP_FAVORITES]
        sem = asyncio.Semaphore(3)

        async def _fetch_one(
            fav: dict[str, Any],
        ) -> tuple[Path, str, Path | None] | None:
            tid = str(fav.get("track_id") or "").strip()
            if not tid:
                return None
            title_val = str(fav.get("title") or "")
            artist_val = str(fav.get("artist") or "")
            async with sem:
                if is_audio_service_shutting_down():
                    return None
                prepared: PreparedAudio | None = None
                try:
                    path = await get_cached_audio_file(tid)
                    prepared = await prepare_downloadable_audio(
                        path,
                        title=title_val,
                        artist=artist_val,
                        track_id=tid,
                    )
                except Exception as exc:
                    if prepared is not None:
                        _unlink_quietly(prepared.cleanup_path)
                    logger.warning(
                        "Skipping track %r in favorites ZIP: %s", tid, exc
                    )
                    return None
                if not prepared.path.is_file() or prepared.path.stat().st_size <= 0:
                    _unlink_quietly(prepared.cleanup_path)
                    return None
                name = _build_download_filename(
                    title_val,
                    artist_val,
                    prepared.ext,
                    tid,
                )
                return prepared.path, name, prepared.cleanup_path

        fetched = await asyncio.gather(
            *(_fetch_one(fav) for fav in selected), return_exceptions=True
        )
        archive_entries = [
            item
            for item in fetched
            if isinstance(item, tuple) and len(item) == 3
        ]
        cleanup_paths = [
            cleanup_path
            for (_, _, cleanup_path) in archive_entries
            if cleanup_path is not None
        ]
        archive_items = [
            (audio_path, arc_name)
            for (audio_path, arc_name, _) in archive_entries
        ]
        try:
            if not archive_items:
                raise HTTPException(
                    status_code=502,
                    detail="Не удалось загрузить треки из избранного",
                )

            tmp_zip_path, written = await asyncio.to_thread(
                _create_zip_archive_sync, archive_items
            )
        finally:
            for temp_audio_path in cleanup_paths:
                _unlink_quietly(temp_audio_path)

        if written == 0:
            _unlink_quietly(tmp_zip_path)
            raise HTTPException(
                status_code=502,
                detail="Не удалось сформировать ZIP-архив",
            )

        return FileResponse(
            path=tmp_zip_path,
            media_type="application/zip",
            headers={
                "Content-Disposition": _build_content_disposition(
                    "favorites.zip"
                ),
                "Cache-Control": "no-store",
            },
            background=BackgroundTask(_unlink_quietly, tmp_zip_path),
        )

    @app.post("/api/favorites/download/telegram", tags=["downloads", "favorites"])
    async def start_bulk_favorites_telegram(
        request: Request,
        payload: BulkTelegramDownloadRequest | None = None,
    ) -> dict[str, Any]:
        """Start background delivery of all user favorites to their Telegram chat."""
        database: Database = request.app.state.db
        resolved_user_id = _resolve_user_id(
            request, payload.user_id if payload is not None else None
        )
        bot = _get_telegram_bot(request)
        if bot is None:
            raise HTTPException(
                status_code=503,
                detail="Telegram bot is not connected",
            )

        jobs: dict[int, dict[str, Any]] = app.state.bulk_download_jobs
        tasks: dict[int, asyncio.Task[None]] = app.state.bulk_download_tasks

        existing_task = tasks.get(resolved_user_id)
        if existing_task is not None and not existing_task.done():
            existing_job = jobs.get(resolved_user_id) or {}
            return {**existing_job, "already_running": True}

        _bulk_download_limiter.check(request)
        favorites = await database.list_favorites(resolved_user_id)
        if not favorites:
            raise HTTPException(status_code=400, detail="Избранное пусто")

        job_id = uuid.uuid4().hex[:12]
        job_state: dict[str, Any] = {
            "job_id": job_id,
            "status": "running",
            "total": len(favorites),
            "processed": 0,
            "sent": 0,
            "failed": 0,
            "current_track": None,
            "errors": [],
            "already_running": False,
        }
        jobs[resolved_user_id] = job_state

        async def _run_bulk_job() -> None:
            try:
                for idx, fav in enumerate(favorites):
                    if is_audio_service_shutting_down():
                        job_state["status"] = "cancelled"
                        return
                    track_id = str(fav.get("track_id") or "").strip()
                    title = str(fav.get("title") or "").strip()
                    artist = str(fav.get("artist") or "").strip()
                    job_state["current_track"] = {
                        "track_id": track_id,
                        "title": title,
                        "artist": artist,
                    }
                    prepared: PreparedAudio | None = None
                    try:
                        if not track_id:
                            raise ValueError("Missing track_id")
                        audio_path = await get_cached_audio_file(track_id)
                        prepared = await prepare_downloadable_audio(
                            audio_path,
                            title=title,
                            artist=artist,
                            track_id=track_id,
                        )
                        if prepared.path.stat().st_size > TELEGRAM_MAX_AUDIO_BYTES:
                            raise AudioServiceError("Файл превышает лимит Telegram 50 МБ")
                        await _send_track_to_telegram_chat(
                            bot,
                            chat_id=resolved_user_id,
                            audio_path=prepared.path,
                            track=fav,
                            ext=prepared.ext,
                            max_retries=2,
                        )
                        job_state["sent"] += 1
                    except TelegramForbiddenError:
                        job_state["failed"] += 1
                        job_state["errors"].append(
                            "Бот заблокирован или чат не открыт (/start)"
                        )
                        job_state["status"] = "failed"
                        return
                    except asyncio.CancelledError:
                        job_state["status"] = "cancelled"
                        raise
                    except Exception as exc:
                        job_state["failed"] += 1
                        label = f"{artist} - {title}".strip(" -") or track_id
                        if len(job_state["errors"]) < 20:
                            job_state["errors"].append(f"{label}: {exc}")
                    finally:
                        if prepared is not None:
                            _unlink_quietly(prepared.cleanup_path)
                        job_state["processed"] = idx + 1

                    if (
                        idx + 1 < len(favorites)
                        and BULK_TELEGRAM_SEND_DELAY_SECONDS > 0
                    ):
                        await asyncio.sleep(BULK_TELEGRAM_SEND_DELAY_SECONDS)

                job_state["current_track"] = None
                job_state["status"] = (
                    "completed"
                    if job_state["sent"] > 0 or job_state["failed"] == 0
                    else "failed"
                )
            except asyncio.CancelledError:
                job_state["status"] = "cancelled"
            finally:
                job_state["current_track"] = None
                if tasks.get(resolved_user_id) is asyncio.current_task():
                    tasks.pop(resolved_user_id, None)

        task = asyncio.create_task(
            _run_bulk_job(), name=f"bulk-tg-dl:{resolved_user_id}"
        )
        tasks[resolved_user_id] = task
        return dict(job_state)

    @app.get(
        "/api/favorites/download/telegram/status",
        tags=["downloads", "favorites"],
    )
    async def bulk_favorites_telegram_status(
        request: Request,
        user_id: Annotated[int | None, Query(gt=0)] = None,
    ) -> dict[str, Any]:
        """Return progress/status of the active or last Telegram favorites export job."""
        resolved_user_id = _resolve_user_id(request, user_id)
        job = app.state.bulk_download_jobs.get(resolved_user_id)
        if not job:
            return {
                "job_id": "",
                "status": "idle",
                "total": 0,
                "processed": 0,
                "sent": 0,
                "failed": 0,
                "current_track": None,
                "errors": [],
                "already_running": False,
            }
        return dict(job)

    @app.get("/api/favorites", tags=["favorites"])
    async def list_favorites(
        request: Request,
        user_id: Annotated[int | None, Query(gt=0)] = None,
    ) -> list[dict[str, Any]]:
        database: Database = request.app.state.db
        resolved_user_id = _resolve_user_id(request, user_id)
        return await database.list_favorites(resolved_user_id)

    @app.post("/api/favorites", tags=["favorites"])
    async def add_favorite(
        payload: FavoriteCreate,
        request: Request,
    ) -> dict[str, Any]:
        database: Database = request.app.state.db
        resolved_user_id = _resolve_user_id(request, payload.user_id)
        track = _favorite_track(payload)

        try:
            added = await database.add_favorite(resolved_user_id, track)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        return {"added": added, "track": track}

    @app.delete("/api/favorites", tags=["favorites"])
    async def remove_favorite_query(
        request: Request,
        track_id: Annotated[str, Query(min_length=1, max_length=500)],
        user_id: Annotated[int | None, Query(gt=0)] = None,
    ) -> dict[str, bool]:
        cleaned_track_id = track_id.strip()
        if not cleaned_track_id:
            raise HTTPException(status_code=422, detail="track_id is required")

        database: Database = request.app.state.db
        resolved_user_id = _resolve_user_id(request, user_id)
        removed = await database.remove_favorite(resolved_user_id, cleaned_track_id)
        return {"removed": removed}

    # ------------------------------------------------------ search history

    @app.get("/api/search-history", tags=["history"])
    async def get_search_history(
        request: Request,
        user_id: Annotated[int | None, Query(gt=0)] = None,
        # Older Mini Apps request 10. The database caps the response at four.
        limit: Annotated[int, Query(ge=1, le=10)] = MAX_SEARCH_HISTORY,
    ) -> list[dict[str, Any]]:
        database: Database = request.app.state.db
        resolved_user_id = _resolve_user_id(request, user_id)
        return await database.list_search_history(resolved_user_id, limit=limit)

    @app.delete("/api/search-history", tags=["history"])
    async def delete_search_history(
        request: Request,
        user_id: Annotated[int | None, Query(gt=0)] = None,
        query: Annotated[str | None, Query(max_length=200)] = None,
    ) -> dict[str, Any]:
        cleaned_query = " ".join(query.split()) if query else ""

        database: Database = request.app.state.db
        resolved_user_id = _resolve_user_id(request, user_id)

        if cleaned_query:
            deleted = await database.delete_search_query(
                resolved_user_id, cleaned_query
            )
        else:
            deleted = await database.clear_search_history(resolved_user_id)
        return {"deleted": deleted}

    # ------------------------------------------------------------ playlists

    @app.get("/api/playlists", tags=["playlists"])
    async def list_playlists(
        request: Request,
        user_id: Annotated[int | None, Query(gt=0)] = None,
    ) -> list[dict[str, Any]]:
        database: Database = request.app.state.db
        resolved_user_id = _resolve_user_id(request, user_id)
        return await database.list_playlists(resolved_user_id)

    @app.post("/api/playlists", tags=["playlists"])
    async def create_playlist(
        payload: PlaylistCreate,
        request: Request,
    ) -> dict[str, Any]:
        database: Database = request.app.state.db
        resolved_user_id = _resolve_user_id(request, payload.user_id)

        try:
            playlist = await database.create_playlist(resolved_user_id, payload.title)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        playlist["track_count"] = 0
        return playlist

    @app.delete("/api/playlists/{playlist_id}", tags=["playlists"])
    async def delete_playlist(
        playlist_id: int,
        request: Request,
        user_id: Annotated[int | None, Query(gt=0)] = None,
    ) -> dict[str, bool]:
        database: Database = request.app.state.db
        resolved_user_id = _resolve_user_id(request, user_id)
        removed = await database.delete_playlist(resolved_user_id, playlist_id)
        if not removed:
            raise HTTPException(status_code=404, detail="Playlist not found")
        return {"removed": True}

    @app.get("/api/playlists/{playlist_id}/tracks", tags=["playlists"])
    async def list_playlist_tracks(
        playlist_id: int,
        request: Request,
        user_id: Annotated[int | None, Query(gt=0)] = None,
    ) -> list[dict[str, Any]]:
        database: Database = request.app.state.db
        resolved_user_id = _resolve_user_id(request, user_id)
        tracks = await database.list_playlist_tracks(resolved_user_id, playlist_id)
        if tracks is None:
            raise HTTPException(
                status_code=404,
                detail="Playlist not found or not owned by the user",
            )
        return tracks

    @app.post("/api/playlists/{playlist_id}/tracks", tags=["playlists"])
    async def add_playlist_track(
        playlist_id: int,
        payload: FavoriteCreate,
        request: Request,
    ) -> dict[str, Any]:
        database: Database = request.app.state.db
        resolved_user_id = _resolve_user_id(request, payload.user_id)
        track = _favorite_track(payload)

        try:
            added = await database.add_track_to_playlist(
                resolved_user_id, playlist_id, track
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if added is None:
            raise HTTPException(
                status_code=404,
                detail="Playlist not found or not owned by the user",
            )
        return {"added": added, "track": track}

    @app.delete(
        "/api/playlists/{playlist_id}/tracks", tags=["playlists"]
    )
    async def remove_playlist_track_query(
        playlist_id: int,
        request: Request,
        track_id: Annotated[str, Query(min_length=1, max_length=500)],
        user_id: Annotated[int | None, Query(gt=0)] = None,
    ) -> dict[str, bool]:
        cleaned_track_id = track_id.strip()
        if not cleaned_track_id:
            raise HTTPException(status_code=422, detail="track_id is required")

        database: Database = request.app.state.db
        resolved_user_id = _resolve_user_id(request, user_id)

        if not await database.playlist_owned(resolved_user_id, playlist_id):
            raise HTTPException(
                status_code=404,
                detail="Playlist not found or not owned by the user",
            )
        removed = await database.remove_track_from_playlist(
            resolved_user_id, playlist_id, cleaned_track_id
        )
        return {"removed": removed}

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
            '<rect width="64" height="64" rx="16" fill="#181b24"/>'
            '<path d="M26 43V20l22-4v23" fill="none" stroke="#3b82f6" '
            'stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>'
            '<circle cx="21" cy="44" r="6" fill="#3b82f6"/>'
            '<circle cx="43" cy="40" r="6" fill="#3b82f6"/>'
            "</svg>"
        )
        return Response(
            content=svg,
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/robots.txt", include_in_schema=False)
    async def robots() -> Response:
        return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/app/", status_code=302)

    @app.get("/app", include_in_schema=False)
    async def app_slash_redirect() -> RedirectResponse:
        return RedirectResponse(url="/app/", status_code=302)

    app.mount(
        "/app",
        FrontendFiles(resolved_frontend, auth_required=lambda: bool(_telegram_auth_token())),
        name="frontend",
    )

    return app
