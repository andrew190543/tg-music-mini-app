"""Async YouTube Music / yt-dlp wrapper, audio disk-cache, and HTTP stream/thumbnail proxy."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
import contextlib
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import functools
import hashlib
import importlib.util
import inspect
import ipaddress
import json
import logging
import os
from pathlib import Path
import random
import re
import socket
import tempfile
import threading
import time
from typing import Any, Generic, TypeVar
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
import uuid
import weakref

from dotenv import load_dotenv
import httpx
import yt_dlp

import config as _app_config
from config import (
    get_ytmusic_chart_country,
    get_ytmusic_language,
    read_explicit_proxy_env,
)

try:
    import requests
except ImportError:  # pragma: no cover - optional runtime dependency
    requests = None  # type: ignore[assignment]

try:
    from ytmusicapi import YTMusic
    from ytmusicapi.helpers import (
        SUPPORTED_LOCATIONS as _YTMUSIC_SUPPORTED_LOCATIONS,
    )
except ImportError:  # pragma: no cover - optional runtime dependency
    YTMusic = None  # type: ignore[assignment, misc]
    _YTMUSIC_SUPPORTED_LOCATIONS = None  # type: ignore[assignment]

load_dotenv()

logger = logging.getLogger(__name__)

MAX_SEARCH_RESULTS = 50
MIN_TRACK_SECONDS = 45
MAX_TRACK_SECONDS = 900
SEARCH_POOL_SIZE = 30
CHUNK_SIZE = 64 * 1024

SEARCH_TIMEOUT_SECONDS = 40.0
YTMUSIC_SEARCH_TIMEOUT_SECONDS = 12.0
STREAM_RESOLVE_TIMEOUT_SECONDS = 45.0
YTDLP_CONCURRENCY_LIMIT = 6
YTDLP_INTERACTIVE_CONCURRENCY_LIMIT = 4
YTDLP_BACKGROUND_CONCURRENCY_LIMIT = YTDLP_CONCURRENCY_LIMIT
YTMUSIC_CONCURRENCY_LIMIT = 6
FILE_IO_WORKERS = 4
DEEZER_CONCURRENCY_LIMIT = 6
THUMB_CONCURRENCY_LIMIT = 8

YTMUSIC_CHART_FALLBACK_COUNTRY = "ZZ"
YTMUSIC_WAVE_REGIONS_DEFAULT: tuple[str, ...] = ("RU", "BY", "US")
YTMUSIC_MOOD_CATEGORIES_TTL_SECONDS = 6 * 60 * 60

TRENDING_MIN_TRACK_SECONDS = 90
TRENDING_MAX_TRACK_SECONDS = 360
TRENDING_CACHE_TTL_SECONDS = 30 * 60
TRENDING_CACHE_POOL_SIZE = 30
TRENDING_ROTATE_INTERVAL_SECONDS = 30 * 60
TRENDING_CHART_TIMEOUT_SECONDS = 18.0
TRENDING_DEEZER_CHART_TIMEOUT_SECONDS = 12.0
TRENDING_COLD_WAIT_SECONDS = 25.0
TRENDING_EMPTY_RETRY_COOLDOWN_SECONDS = 15.0
TRENDING_SNAPSHOT_FILENAME = "trending_snapshot.json"

DEEZER_YT_DURATION_TOLERANCE_SECONDS = 20

TRENDING_CACHE_LOCK = asyncio.Lock()
TRENDING_CACHE: dict[str, Any] = {
    "tracks": [],
    "updated_at": 0.0,
    "empty_at": 0.0,
    "target_limit": 0,
}
TRENDING_REFRESH_TASK: asyncio.Task[list[dict[str, Any]]] | None = None

TITLE_EXCLUDE_RE = re.compile(
    r"(?:\(\s*live\s*\)|\[\s*live\s*\])"
    r"|\b(?:"
    r"billboard|top\s*100|top\s*50|top\s*20|top\s*10|charts?|countdown|"
    r"compilations?|mixes|mixtape|mashups?|medleys?|playlists?|"
    r"(?<!\boriginal\s)(?<!\bclub\s)(?<!\bextended\s)(?<!\bradio\s)mix|"
    r"full\s+album|1\s*hour|one\s+hour|non[-\s]stop|"
    r"live\s+(?:at|in|from|session|concert|performance|version)|"
    r"обзор|почему|что\s+не\s+так|где\s+слушать|интервью|подкаст|"
    r"реакция|разбор|плейлист|сборник|микс|чарт|топ\s*\d+"
    r")\b",
    re.IGNORECASE,
)

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
STREAM_TIMEOUT = httpx.Timeout(connect=12.0, read=60.0, write=12.0, pool=12.0)
_THUMB_TIMEOUT = httpx.Timeout(connect=6.0, read=12.0, write=6.0, pool=12.0)

_K = TypeVar("_K")
_V = TypeVar("_V")
_T = TypeVar("_T")


class AudioServiceError(RuntimeError):
    """Raised when the audio service cannot search, resolve, or stream audio."""


class _TTLLRUCache(Generic[_K, _V]):
    """Thread-safe bounded LRU cache with optional per-entry TTL."""

    def __init__(self, maxsize: int, ttl: float | None = None) -> None:
        self._maxsize = max(1, int(maxsize))
        self._ttl = ttl
        self._data: OrderedDict[_K, tuple[_V, float]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: _K) -> _V | None:
        now = time.monotonic()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            value, expires_at = entry
            if self._ttl is not None and now >= expires_at:
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)
            return value

    def set(self, key: _K, value: _V) -> None:
        expires_at = (
            time.monotonic() + self._ttl
            if self._ttl is not None
            else float("inf")
        )
        with self._lock:
            self._data[key] = (value, expires_at)
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)

    def invalidate(self, key: _K) -> None:
        with self._lock:
            self._data.pop(key, None)

    def invalidate_where(self, predicate: Callable[[_K, _V], bool]) -> None:
        with self._lock:
            to_delete = [
                k for k, (v, _) in self._data.items() if predicate(k, v)
            ]
            for k in to_delete:
                self._data.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


# ---------------------------------------------- URL safety validation (target)


_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata.google.internal",
        "metadata",
    }
)
_BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".home.arpa",
)


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        if _is_blocked_ip(ip.ipv4_mapped):
            return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _parse_ip_literal(
    hostname: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    stripped = hostname.strip("[]").split("%", 1)[0]
    try:
        return ipaddress.ip_address(stripped)
    except ValueError:
        pass

    # Catch non-canonical numeric IPv4 literals (e.g. 127.1, 2130706433, 0x7f000001)
    parts = stripped.split(".")
    if 1 <= len(parts) <= 4 and all(
        part
        and (
            part.isdigit()
            or (
                part.lower().startswith("0x")
                and len(part) > 2
                and all(ch in "0123456789abcdefABCDEF" for ch in part[2:])
            )
        )
        for part in parts
    ):
        try:
            packed = socket.inet_aton(stripped)
            return ipaddress.IPv4Address(packed)
        except OSError:
            pass
    return None


def _validate_public_http_url(
    url: str, *, allow_private_host: bool = False
) -> str:
    """Validate that a target URL uses http(s) and does not point to local/private hosts.

    This validates only the target URL and never interferes with connecting through a
    local proxy inbound (e.g. 127.0.0.1:10808/10809).
    """
    target = str(url or "").strip()
    if not target:
        raise ValueError("URL is empty")

    parsed = urlsplit(target)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {scheme!r}")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("URL hostname is missing")

    if not allow_private_host:
        if hostname in _BLOCKED_HOSTNAMES or any(
            hostname.endswith(suffix) for suffix in _BLOCKED_HOST_SUFFIXES
        ):
            raise ValueError(f"Blocked local/private target host: {hostname!r}")

        ip_obj = _parse_ip_literal(hostname)
        if ip_obj is not None and _is_blocked_ip(ip_obj):
            raise ValueError(f"Blocked private/local target IP: {hostname!r}")

    return target


def _is_googlevideo_host(url: str) -> bool:
    host = (urlsplit(url).hostname or "").strip().lower().rstrip(".")
    return host == "googlevideo.com" or host.endswith(".googlevideo.com")


# ---------------------------------------------- executors & concurrency pools


_executor_lock = threading.Lock()
_shutting_down = False
_ytdlp_interactive_executor: ThreadPoolExecutor | None = None
_ytdlp_background_executor: ThreadPoolExecutor | None = None
_ytmusic_executor: ThreadPoolExecutor | None = None
_io_executor: ThreadPoolExecutor | None = None
_active_ytdlp_cancel_events: set[threading.Event] = set()

_loop_sync_lock = threading.Lock()
_trending_cache_locks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Lock
] = weakref.WeakKeyDictionary()
_stream_client_locks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Lock
] = weakref.WeakKeyDictionary()

_ytdlp_interactive_semaphores: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()
_ytdlp_background_semaphores: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()
_ytmusic_semaphores: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()
_deezer_semaphores: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()
_thumb_semaphores: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()


def _is_shutting_down() -> bool:
    return _shutting_down


def is_audio_service_shutting_down() -> bool:
    """Return True once shutdown has been requested for the audio service."""
    return _shutting_down


def reset_audio_service_shutdown() -> None:
    """Clear the shutdown flag before starting or restarting an application."""
    global _shutting_down
    _shutting_down = False


def _cancel_task_from_any_thread(task: asyncio.Task[Any] | None) -> None:
    """Safely cancel an asyncio.Task from any thread or signal handler."""
    if task is None or task.done():
        return
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    task_loop = task.get_loop()
    if task_loop is running_loop:
        task.cancel()
    elif not task_loop.is_closed():
        with contextlib.suppress(RuntimeError):
            task_loop.call_soon_threadsafe(task.cancel)


def request_audio_service_shutdown() -> None:
    """Signal active downloads and tasks to abort immediately for fast graceful shutdown.

    Safe to invoke from a Python signal handler on the main thread: uses
    non-blocking lock acquisition so interrupting a thread that already holds a
    state lock cannot deadlock, scheduling a retry on the running loop instead.
    """
    global _shutting_down
    _shutting_down = True

    def _try_collect(
        lock: threading.Lock, action: Callable[[], None]
    ) -> bool:
        if not lock.acquire(blocking=False):
            return False
        try:
            action()
        finally:
            lock.release()
        return True

    cancel_events: list[threading.Event] = []
    contended = not _try_collect(
        _executor_lock,
        lambda: cancel_events.extend(_active_ytdlp_cancel_events),
    )
    for cancel_event in cancel_events:
        cancel_event.set()

    flights: list[_AudioDownloadFlight] = []

    def _collect_flights() -> None:
        flights.extend(_audio_download_inflight.values())
        _audio_download_inflight.clear()
        for flight in flights:
            flight.cancelled = True

    if not _try_collect(_audio_download_lock, _collect_flights):
        contended = True
    for flight in flights:
        _cancel_task_from_any_thread(flight.task)

    resolve_tasks: list[asyncio.Task[Any]] = []

    def _collect_resolves() -> None:
        resolve_tasks.extend(_stream_resolve_inflight.values())
        _stream_resolve_inflight.clear()

    if not _try_collect(_stream_resolve_lock, _collect_resolves):
        contended = True
    for resolve_task in resolve_tasks:
        _cancel_task_from_any_thread(resolve_task)

    thumb_tasks: list[asyncio.Task[Any]] = []

    def _collect_thumbs() -> None:
        thumb_tasks.extend(_thumb_inflight.values())
        _thumb_inflight.clear()

    if not _try_collect(_thumb_cache_lock, _collect_thumbs):
        contended = True
    for thumb_task in thumb_tasks:
        _cancel_task_from_any_thread(thumb_task)

    _cancel_task_from_any_thread(TRENDING_REFRESH_TASK)

    if contended:
        try:
            running_loop = asyncio.get_running_loop()
            if not running_loop.is_closed():
                running_loop.call_soon_threadsafe(request_audio_service_shutdown)
        except RuntimeError:
            pass


def _is_task_active_on_loop(
    task: asyncio.Task[Any] | None, loop: asyncio.AbstractEventLoop
) -> bool:
    return task is not None and not task.done() and task.get_loop() is loop


def _cancel_task_safely(
    task: asyncio.Task[Any], current_loop: asyncio.AbstractEventLoop
) -> bool:
    """Cancel a task on its owning loop. Return True if awaitable on current_loop."""
    if task.done():
        return False
    task_loop = task.get_loop()
    if task_loop is current_loop:
        task.cancel()
        return True
    if not task_loop.is_closed():
        try:
            task_loop.call_soon_threadsafe(task.cancel)
        except RuntimeError:
            pass
    return False


def _get_trending_cache_lock() -> asyncio.Lock:
    global TRENDING_CACHE_LOCK
    loop = asyncio.get_running_loop()
    with _loop_sync_lock:
        lock = _trending_cache_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _trending_cache_locks[loop] = lock
        TRENDING_CACHE_LOCK = lock
        return lock


def _get_stream_client_lock() -> asyncio.Lock:
    global _stream_client_lock
    loop = asyncio.get_running_loop()
    with _loop_sync_lock:
        lock = _stream_client_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _stream_client_locks[loop] = lock
        _stream_client_lock = lock
        return lock


def _get_loop_semaphore(
    store: weakref.WeakKeyDictionary[
        asyncio.AbstractEventLoop, asyncio.Semaphore
    ],
    limit: int,
) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    with _loop_sync_lock:
        sem = store.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(limit)
            store[loop] = sem
        return sem


def _get_ytdlp_interactive_semaphore() -> asyncio.Semaphore:
    return _get_loop_semaphore(
        _ytdlp_interactive_semaphores, YTDLP_INTERACTIVE_CONCURRENCY_LIMIT
    )


def _get_ytdlp_background_semaphore() -> asyncio.Semaphore:
    return _get_loop_semaphore(
        _ytdlp_background_semaphores, YTDLP_BACKGROUND_CONCURRENCY_LIMIT
    )


def _get_ytmusic_semaphore() -> asyncio.Semaphore:
    return _get_loop_semaphore(_ytmusic_semaphores, YTMUSIC_CONCURRENCY_LIMIT)


def _get_deezer_semaphore() -> asyncio.Semaphore:
    return _get_loop_semaphore(_deezer_semaphores, DEEZER_CONCURRENCY_LIMIT)


def _get_thumb_semaphore() -> asyncio.Semaphore:
    return _get_loop_semaphore(_thumb_semaphores, THUMB_CONCURRENCY_LIMIT)


def _get_ytdlp_interactive_executor() -> ThreadPoolExecutor:
    global _ytdlp_interactive_executor
    with _executor_lock:
        if _shutting_down:
            raise RuntimeError("Audio service is shutting down")
        if _ytdlp_interactive_executor is None:
            _ytdlp_interactive_executor = ThreadPoolExecutor(
                max_workers=YTDLP_INTERACTIVE_CONCURRENCY_LIMIT,
                thread_name_prefix="audio-ytdlp-play",
            )
        return _ytdlp_interactive_executor


def _get_ytdlp_background_executor() -> ThreadPoolExecutor:
    global _ytdlp_background_executor
    with _executor_lock:
        if _shutting_down:
            raise RuntimeError("Audio service is shutting down")
        if _ytdlp_background_executor is None:
            _ytdlp_background_executor = ThreadPoolExecutor(
                max_workers=YTDLP_BACKGROUND_CONCURRENCY_LIMIT,
                thread_name_prefix="audio-ytdlp-bg",
            )
        return _ytdlp_background_executor


def _get_ytmusic_executor() -> ThreadPoolExecutor:
    global _ytmusic_executor
    with _executor_lock:
        if _shutting_down:
            raise RuntimeError("Audio service is shutting down")
        if _ytmusic_executor is None:
            _ytmusic_executor = ThreadPoolExecutor(
                max_workers=YTMUSIC_CONCURRENCY_LIMIT,
                thread_name_prefix="audio-ytmusic",
            )
        return _ytmusic_executor


def _get_io_executor() -> ThreadPoolExecutor:
    global _io_executor
    with _executor_lock:
        if _shutting_down:
            raise RuntimeError("Audio service is shutting down")
        if _io_executor is None:
            _io_executor = ThreadPoolExecutor(
                max_workers=FILE_IO_WORKERS,
                thread_name_prefix="audio-io",
            )
        return _io_executor


async def _run_in_io_pool(
    func: Callable[..., _T], /, *args: Any, **kwargs: Any
) -> _T:
    loop = asyncio.get_running_loop()
    call = functools.partial(func, *args, **kwargs)
    return await loop.run_in_executor(_get_io_executor(), call)


async def _run_in_bounded_pool(
    get_executor: Callable[[], ThreadPoolExecutor],
    get_semaphore: Callable[[], asyncio.Semaphore],
    func: Callable[..., _T],
    /,
    *args: Any,
    **kwargs: Any,
) -> _T:
    """Run blocking work in a bounded pool without leaking semaphore slots on cancel/timeout."""
    if _is_shutting_down():
        raise RuntimeError("Audio service is shutting down")

    loop = asyncio.get_running_loop()
    sem = get_semaphore()
    await sem.acquire()

    release_lock = threading.Lock()
    released = False
    started = False

    def _release_from_worker() -> None:
        nonlocal released
        with release_lock:
            if released:
                return
            released = True
        try:
            if not loop.is_closed():
                loop.call_soon_threadsafe(sem.release)
        except RuntimeError:
            pass

    def _release_on_loop() -> None:
        nonlocal released
        with release_lock:
            if released:
                return
            released = True
        sem.release()

    def _worker() -> _T:
        nonlocal started
        with release_lock:
            if released:
                raise asyncio.CancelledError()
            started = True
        try:
            return func(*args, **kwargs)
        finally:
            _release_from_worker()

    try:
        executor = get_executor()
        future = loop.run_in_executor(executor, _worker)
    except BaseException:
        _release_on_loop()
        raise

    try:
        return await future
    except asyncio.CancelledError:
        future.cancel()
        should_release_now = False
        with release_lock:
            if not started and not released:
                released = True
                should_release_now = True
        if should_release_now:
            sem.release()
        raise


async def _run_in_ytdlp_interactive_pool(
    func: Callable[..., _T], /, *args: Any, **kwargs: Any
) -> _T:
    return await _run_in_bounded_pool(
        _get_ytdlp_interactive_executor,
        _get_ytdlp_interactive_semaphore,
        func,
        *args,
        **kwargs,
    )


async def _run_in_ytdlp_background_pool(
    func: Callable[..., _T], /, *args: Any, **kwargs: Any
) -> _T:
    return await _run_in_bounded_pool(
        _get_ytdlp_background_executor,
        _get_ytdlp_background_semaphore,
        func,
        *args,
        **kwargs,
    )


async def _run_in_ytmusic_pool(
    func: Callable[..., _T], /, *args: Any, **kwargs: Any
) -> _T:
    return await _run_in_bounded_pool(
        _get_ytmusic_executor,
        _get_ytmusic_semaphore,
        func,
        *args,
        **kwargs,
    )


# ------------------------------------------------------- proxy & HTTP clients


_HAS_SOCKSIO = importlib.util.find_spec("socksio") is not None
_socksio_usable = _HAS_SOCKSIO
_HAS_PYSOCKS = importlib.util.find_spec("socks") is not None
_pysocks_usable = _HAS_PYSOCKS

_STALE_CLIENT_GRACE_SECONDS = 1.5
_STALE_CLIENT_FORCE_CLOSE_TIMEOUT_SECONDS = 60.0

_SOCKSIO_MISSING_EXPLICIT_ERROR = (
    "Настроен SOCKS-прокси, но пакет socksio не установлен и локальный "
    "HTTP-прокси (127.0.0.1:10809) недоступен. Установите socksio "
    "(pip install 'httpx[socks]') или укажите HTTP-прокси."
)
_YTMUSIC_DEFAULT_REQUEST_TIMEOUT = (10.0, 20.0)

_stream_client: httpx.AsyncClient | None = None
_stream_client_proxy: str | None = None
_stream_client_loop: asyncio.AbstractEventLoop | None = None
_stream_client_lock = asyncio.Lock()
_client_state_lock = threading.Lock()
_stale_stream_clients: set[httpx.AsyncClient] = set()
_stale_client_close_tasks: set[asyncio.Task[None]] = set()
_client_active_uses: dict[httpx.AsyncClient, int] = {}
_stale_client_idle_events: dict[httpx.AsyncClient, asyncio.Event] = {}
_client_loops: weakref.WeakKeyDictionary[
    httpx.AsyncClient, asyncio.AbstractEventLoop
] = weakref.WeakKeyDictionary()

_proxy_lock = threading.Lock()
_PROXY_CACHE_TTL_SECONDS = 30.0
_detected_proxy_cache: str | None = None
_detected_proxy_checked_at: float = 0.0
_detected_httpx_proxy_cache: tuple[str, tuple[str | None, str | None]] | None = (
    None
)
_detected_httpx_proxy_checked_at: float = 0.0
_logged_socks_no_socksio = False

_ytmusic_lock = threading.Lock()
_ytmusic_clients: dict[tuple[int, str], tuple[Any, Any, str | None, str]] = {}
_ytmusic_client: Any = None
_ytmusic_session: Any = None
_ytmusic_proxy: str | None = None
_ytmusic_unavailable_logged = False

_THUMB_CACHE_MAX_ITEMS = 256
_THUMB_CACHE_MAX_BYTES = 32 * 1024 * 1024
_THUMB_MAX_FILE_BYTES = 5 * 1024 * 1024
_THUMB_MAX_REDIRECTS = 5
_THUMB_GOOGLE_TARGET_SIZE = 1200
_THUMB_GOOGLE_FALLBACK_SIZE = 544
_THUMB_DEEZER_TARGET_SIZE = 1000
_THUMB_DEEZER_FALLBACK_SIZE = 500
_AUDIO_MAX_REDIRECTS = 5
_thumb_cache_lock = threading.Lock()
_thumb_cache: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
_thumb_cache_bytes: int = 0
_thumb_inflight: dict[str, asyncio.Task[tuple[bytes, str]]] = {}

_DEEZER_TO_YT_CACHE_MAX_ITEMS = 2048
_DEEZER_TO_YT_CACHE_TTL_SECONDS = 24 * 60 * 60
_deezer_to_yt_cache: _TTLLRUCache[str, str] = _TTLLRUCache(
    maxsize=_DEEZER_TO_YT_CACHE_MAX_ITEMS,
    ttl=_DEEZER_TO_YT_CACHE_TTL_SECONDS,
)

_STREAM_INFO_CACHE_MAX_ITEMS = 512
_STREAM_INFO_CACHE_TTL_SECONDS = 35 * 60
_stream_info_cache: _TTLLRUCache[str, ResolvedStreamInfo] = _TTLLRUCache(
    maxsize=_STREAM_INFO_CACHE_MAX_ITEMS,
    ttl=_STREAM_INFO_CACHE_TTL_SECONDS,
)
_stream_resolve_lock = threading.Lock()
_stream_resolve_inflight: dict[
    tuple[str, bool], asyncio.Task[ResolvedStreamInfo]
] = {}


@dataclass(slots=True)
class ResolvedStreamInfo:
    """Direct media URL plus session headers needed by upstream CDNs."""

    url: str
    headers: dict[str, str] = field(default_factory=dict)
    yt_id: str | None = None
    is_preview: bool = False


def _acquire_client_use(client: httpx.AsyncClient) -> None:
    with _client_state_lock:
        _client_active_uses[client] = _client_active_uses.get(client, 0) + 1


def _release_client_use(client: httpx.AsyncClient) -> None:
    idle_event: asyncio.Event | None = None
    event_loop: asyncio.AbstractEventLoop | None = None
    with _client_state_lock:
        remaining = _client_active_uses.get(client, 0) - 1
        if remaining <= 0:
            _client_active_uses.pop(client, None)
            idle_event = _stale_client_idle_events.get(client)
            event_loop = _client_loops.get(client)
        else:
            _client_active_uses[client] = remaining

    if idle_event is not None:
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if event_loop is None or event_loop is running_loop:
            idle_event.set()
        elif not event_loop.is_closed():
            try:
                event_loop.call_soon_threadsafe(idle_event.set)
            except RuntimeError:
                pass


@asynccontextmanager
async def _use_http_client(
    client: httpx.AsyncClient | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    active = await _get_stream_client() if client is None else client
    _acquire_client_use(active)
    try:
        yield active
    finally:
        _release_client_use(active)


def _is_local_port_open(host: str, port: int) -> bool:
    """Check if a local proxy port (e.g. Xray/Happ 10809/10808) is listening."""
    try:
        with socket.create_connection((host, port), timeout=0.25):
            return True
    except OSError:
        return False


def _invalidate_proxy_cache() -> None:
    global _detected_proxy_cache, _detected_proxy_checked_at
    global _detected_httpx_proxy_cache, _detected_httpx_proxy_checked_at
    with _proxy_lock:
        _detected_proxy_cache = None
        _detected_proxy_checked_at = 0.0
        _detected_httpx_proxy_cache = None
        _detected_httpx_proxy_checked_at = 0.0


def _read_explicit_proxy_env() -> tuple[bool, str]:
    """Return ``(is_set, proxy_url)`` from environment variables or ``.env``."""
    return read_explicit_proxy_env()


def _is_socks_proxy(proxy_url: str | None) -> bool:
    if not proxy_url:
        return False
    return proxy_url.lower().startswith(
        ("socks5://", "socks5h://", "socks4://", "socks4a://")
    )


def _is_local_10808_proxy(proxy_url: str) -> bool:
    parsed = urlsplit(proxy_url)
    host = (parsed.hostname or "").strip().lower()
    return (
        host in ("127.0.0.1", "localhost")
        and parsed.port == 10808
        and parsed.username is None
        and parsed.password is None
    )


def _probe_local_http_fallback(proxy_url: str | None = None) -> str | None:
    """Probe local HTTP proxy inbounds that can replace SOCKS when extras are missing."""
    candidates: list[tuple[str, int]] = [("127.0.0.1", 10809)]
    if proxy_url and urlsplit(proxy_url).port == 1080:
        candidates.append(("127.0.0.1", 2080))
    for host, port in candidates:
        if _is_local_port_open(host, port):
            return f"http://{host}:{port}"
    return None


def _normalize_proxy_scheme(
    proxy_url: str, *, prefer_remote_dns: bool
) -> str:
    lowered = proxy_url.lower()
    if prefer_remote_dns and lowered.startswith("socks5://"):
        return "socks5h://" + proxy_url[len("socks5://") :]
    if not prefer_remote_dns and lowered.startswith("socks5h://"):
        return "socks5://" + proxy_url[len("socks5h://") :]
    return proxy_url


def _detect_proxy_url() -> str:
    """Detect explicit proxy from env or auto-detect local Happ/Xray inbound.

    Prefers an HTTP inbound when available so yt-dlp, httpx, and ytmusicapi stay
    strictly aligned on the same egress IP without requiring SOCKS extras.
    """
    global _detected_proxy_cache, _detected_proxy_checked_at
    global _detected_httpx_proxy_cache, _detected_httpx_proxy_checked_at
    global _logged_socks_no_socksio

    is_explicit, explicit_url = _read_explicit_proxy_env()
    if is_explicit:
        return explicit_url

    now = time.monotonic()
    with _proxy_lock:
        if (
            _detected_proxy_cache is not None
            and (now - _detected_proxy_checked_at) < _PROXY_CACHE_TTL_SECONDS
        ):
            return _detected_proxy_cache

    # Perform local socket probes strictly outside _proxy_lock.
    # Prefer local HTTP inbounds first for universal compatibility across httpx/requests/yt-dlp.
    found = ""
    if _socksio_usable:
        probes = (
            ("127.0.0.1", 10809, "http"),
            ("127.0.0.1", 10808, "socks5h"),
            ("127.0.0.1", 2080, "http"),
            ("127.0.0.1", 1080, "socks5h"),
        )
    else:
        probes = (
            ("127.0.0.1", 10809, "http"),
            ("127.0.0.1", 2080, "http"),
        )

    for host, port, scheme in probes:
        if _is_local_port_open(host, port):
            found = f"{scheme}://{host}:{port}"
            break

    if not found and not _socksio_usable and not _logged_socks_no_socksio:
        if _is_local_port_open("127.0.0.1", 10808) or _is_local_port_open(
            "127.0.0.1", 1080
        ):
            _logged_socks_no_socksio = True
            logger.warning(
                "Обнаружен локальный SOCKS-прокси, но пакет socksio не установлен "
                "и HTTP-прокси (10809/2080) недоступен; используется единое прямое "
                "соединение для yt-dlp и httpx во избежание 403 на googlevideo.com"
            )

    checked_at = time.monotonic()
    with _proxy_lock:
        previous = _detected_proxy_cache
        _detected_proxy_cache = found
        _detected_proxy_checked_at = checked_at
        if previous != found:
            _detected_httpx_proxy_cache = None
            _detected_httpx_proxy_checked_at = 0.0

    if found and previous != found:
        logger.info(
            "Автоматически подключен локальный прокси для YouTube: %s",
            found,
        )
    return found


def _resolve_httpx_proxy_candidates_sync() -> tuple[str | None, str | None]:
    """Resolve ``(primary_proxy, fallback_http_proxy)`` off the event loop."""
    global _detected_httpx_proxy_cache, _detected_httpx_proxy_checked_at

    proxy = _detect_proxy_url()
    if not proxy:
        with _proxy_lock:
            _detected_httpx_proxy_cache = ("", (None, None))
            _detected_httpx_proxy_checked_at = time.monotonic()
        return None, None

    now = time.monotonic()
    with _proxy_lock:
        if (
            _detected_httpx_proxy_cache is not None
            and _detected_httpx_proxy_cache[0] == proxy
            and (now - _detected_httpx_proxy_checked_at)
            < _PROXY_CACHE_TTL_SECONDS
        ):
            return _detected_httpx_proxy_cache[1]

    primary: str = proxy
    if _is_local_10808_proxy(proxy) and _is_local_port_open("127.0.0.1", 10809):
        primary = "http://127.0.0.1:10809"

    primary = _normalize_proxy_scheme(primary, prefer_remote_dns=False)

    fallback_http: str | None = None
    if _is_socks_proxy(primary):
        fallback_http = _probe_local_http_fallback(primary)

    result = (primary, fallback_http)
    with _proxy_lock:
        _detected_httpx_proxy_cache = (proxy, result)
        _detected_httpx_proxy_checked_at = time.monotonic()
    return result


def _resolve_usable_httpx_proxy(
    primary_proxy: str | None,
    fallback_http: str | None,
    *,
    log_fallback: bool = False,
    cause: BaseException | None = None,
) -> str | None:
    """Single source of truth for SOCKS-to-HTTP/direct fallback across httpx and yt-dlp."""
    if not primary_proxy:
        return None
    if _is_socks_proxy(primary_proxy) and not _socksio_usable:
        if fallback_http:
            if log_fallback:
                logger.warning(
                    "Пакет socksio не установлен; переключаем httpx и yt-dlp на "
                    "единый HTTP-прокси %s",
                    fallback_http,
                )
            return fallback_http
        is_explicit, _ = _read_explicit_proxy_env()
        if is_explicit:
            if cause is not None:
                raise AudioServiceError(_SOCKSIO_MISSING_EXPLICIT_ERROR) from cause
            raise AudioServiceError(_SOCKSIO_MISSING_EXPLICIT_ERROR)
        if log_fallback:
            logger.warning(
                "Пакет socksio не установлен; переводим httpx и yt-dlp на прямое "
                "соединение во избежание рассинхронизации IP"
            )
        return None
    return primary_proxy


def _desired_httpx_proxy(
    primary_proxy: str | None, fallback_http: str | None
) -> str | None:
    return _resolve_usable_httpx_proxy(primary_proxy, fallback_http)


def _effective_ytdlp_proxy_sync() -> str:
    """Return a yt-dlp proxy URL guaranteed to match httpx's egress IP."""
    primary, fallback_http = _resolve_httpx_proxy_candidates_sync()
    resolved = _resolve_usable_httpx_proxy(primary, fallback_http)
    if not resolved:
        return ""
    return _normalize_proxy_scheme(resolved, prefer_remote_dns=True)


async def _resolve_httpx_proxy_candidates_async() -> (
    tuple[str | None, str | None]
):
    """Return cached httpx proxy pair or probe in the I/O thread pool."""
    is_explicit, explicit_url = _read_explicit_proxy_env()
    now = time.monotonic()
    if not is_explicit:
        with _proxy_lock:
            if (
                _detected_proxy_cache is not None
                and _detected_httpx_proxy_cache is not None
                and _detected_httpx_proxy_cache[0] == _detected_proxy_cache
                and (now - _detected_proxy_checked_at)
                < _PROXY_CACHE_TTL_SECONDS
                and (now - _detected_httpx_proxy_checked_at)
                < _PROXY_CACHE_TTL_SECONDS
            ):
                return _detected_httpx_proxy_cache[1]
    elif not explicit_url:
        return None, None
    elif not _is_socks_proxy(explicit_url) and not _is_local_10808_proxy(
        explicit_url
    ):
        return explicit_url, None
    else:
        with _proxy_lock:
            if (
                _detected_httpx_proxy_cache is not None
                and _detected_httpx_proxy_cache[0] == explicit_url
                and (now - _detected_httpx_proxy_checked_at)
                < _PROXY_CACHE_TTL_SECONDS
            ):
                return _detected_httpx_proxy_cache[1]

    return await _run_in_io_pool(_resolve_httpx_proxy_candidates_sync)


def _build_async_http_client(proxy: str | None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        follow_redirects=False,
        timeout=STREAM_TIMEOUT,
        proxy=proxy,
        trust_env=False,
    )


def _create_async_http_client(
    primary_proxy: str | None, fallback_http: str | None
) -> tuple[httpx.AsyncClient, str | None]:
    """Instantiate httpx.AsyncClient keeping egress proxy aligned with yt-dlp."""
    global _socksio_usable

    resolved_proxy = _resolve_usable_httpx_proxy(
        primary_proxy, fallback_http, log_fallback=True
    )
    try:
        return _build_async_http_client(resolved_proxy), resolved_proxy
    except ImportError as exc:
        _socksio_usable = False
        _invalidate_proxy_cache()
        fallback_proxy = _resolve_usable_httpx_proxy(
            primary_proxy, fallback_http, log_fallback=True, cause=exc
        )
        return _build_async_http_client(fallback_proxy), fallback_proxy


def _schedule_stale_client_close(client: httpx.AsyncClient) -> None:
    """Close a replaced HTTP client once active streams on it finish (with safety timeout)."""
    if client.is_closed:
        return

    current_loop = asyncio.get_running_loop()
    with _client_state_lock:
        owner_loop = _client_loops.get(client)
        if owner_loop is not None and owner_loop is not current_loop:
            if owner_loop.is_closed():
                _stale_stream_clients.discard(client)
                _stale_client_idle_events.pop(client, None)
                _client_active_uses.pop(client, None)
                return
            try:
                owner_loop.call_soon_threadsafe(
                    _schedule_stale_client_close, client
                )
            except RuntimeError:
                _stale_stream_clients.discard(client)
                _stale_client_idle_events.pop(client, None)
                _client_active_uses.pop(client, None)
            return

        if client in _stale_stream_clients:
            return
        _stale_stream_clients.add(client)
        _client_loops[client] = current_loop
        idle_event = asyncio.Event()
        _stale_client_idle_events[client] = idle_event
        if _client_active_uses.get(client, 0) <= 0:
            idle_event.set()

    async def _wait_and_close() -> None:
        deadline = time.monotonic() + _STALE_CLIENT_FORCE_CLOSE_TIMEOUT_SECONDS
        try:
            await asyncio.sleep(_STALE_CLIENT_GRACE_SECONDS)
            while True:
                with _client_state_lock:
                    active_uses = _client_active_uses.get(client, 0)
                    if active_uses <= 0:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        logger.warning(
                            "Принудительное закрытие устаревшего HTTP-клиента по "
                            "таймауту (активных запросов/стримов: %d)",
                            active_uses,
                        )
                        break
                    idle_event.clear()

                try:
                    await asyncio.wait_for(idle_event.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    with _client_state_lock:
                        active_uses = _client_active_uses.get(client, 0)
                    if active_uses > 0:
                        logger.warning(
                            "Принудительное закрытие устаревшего HTTP-клиента по "
                            "таймауту (активных запросов/стримов: %d)",
                            active_uses,
                        )
                    break

            try:
                if not client.is_closed:
                    await client.aclose()
            except Exception:
                logger.debug(
                    "Ошибка при отложенном закрытии устаревшего HTTP-клиента",
                    exc_info=True,
                )
        except asyncio.CancelledError:
            raise
        finally:
            with _client_state_lock:
                _stale_stream_clients.discard(client)
                _stale_client_idle_events.pop(client, None)
                _client_active_uses.pop(client, None)

    task = asyncio.create_task(
        _wait_and_close(),
        name=f"close-stale-client:{id(client):x}",
    )

    def _cleanup_stale_task(done_task: asyncio.Task[None]) -> None:
        with _client_state_lock:
            _stale_client_close_tasks.discard(done_task)
        if not done_task.cancelled():
            done_task.exception()

    with _client_state_lock:
        _stale_client_close_tasks.add(task)
    task.add_done_callback(_cleanup_stale_task)


async def _get_stream_client() -> httpx.AsyncClient:
    """Return the shared async httpx client, recreating it on proxy or event-loop change."""
    global _stream_client, _stream_client_proxy, _stream_client_loop

    loop = asyncio.get_running_loop()
    primary_proxy, fallback_http = await _resolve_httpx_proxy_candidates_async()
    desired_proxy = _desired_httpx_proxy(primary_proxy, fallback_http)

    async with _get_stream_client_lock():
        needs_recreate = (
            _stream_client is None
            or _stream_client.is_closed
            or _stream_client_proxy != desired_proxy
            or _stream_client_loop is not loop
        )
        if needs_recreate:
            new_client, actual_proxy = _create_async_http_client(
                primary_proxy, fallback_http
            )
            if (
                _stream_client is not None
                and not _stream_client.is_closed
                and _stream_client_proxy == actual_proxy
                and _stream_client_loop is loop
            ):
                await new_client.aclose()
            else:
                old_client = _stream_client
                old_loop = _stream_client_loop
                previous_proxy = _stream_client_proxy
                _stream_client = new_client
                _stream_client_proxy = actual_proxy
                _stream_client_loop = loop
                with _client_state_lock:
                    _client_loops[new_client] = loop

                if old_client is not None:
                    if previous_proxy != actual_proxy:
                        _stream_info_cache.clear()
                        logger.info(
                            "HTTP-клиент пересоздан с новым прокси (%s); "
                            "кэш прямых ссылок очищен",
                            actual_proxy or "прямое соединение",
                        )
                    elif old_loop is not loop:
                        logger.info(
                            "HTTP-клиент пересоздан для нового event loop (%s)",
                            actual_proxy or "прямое соединение",
                        )
                    else:
                        logger.info(
                            "HTTP-клиент пересоздан с актуальным прокси: %s",
                            actual_proxy or "прямое соединение",
                        )
                    if not old_client.is_closed:
                        _schedule_stale_client_close(old_client)
        client = _stream_client
        assert client is not None

    return client


async def _send_with_safe_redirects(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: Mapping[str, str],
    allow_private_host: bool = False,
    max_redirects: int = _AUDIO_MAX_REDIRECTS,
    timeout: httpx.Timeout | float | None = None,
) -> tuple[httpx.Response, str]:
    """Send a streaming GET with manual redirect handling and SSRF validation per hop."""
    current_url = _validate_public_http_url(
        url, allow_private_host=allow_private_host
    )
    req_headers = dict(headers)

    for _ in range(max_redirects + 1):
        build_kwargs: dict[str, Any] = {"headers": req_headers}
        if timeout is not None:
            build_kwargs["timeout"] = timeout
        request = client.build_request("GET", current_url, **build_kwargs)
        response = await client.send(
            request,
            stream=True,
            follow_redirects=False,
        )
        if response.status_code in (301, 302, 303, 307, 308):
            location = (response.headers.get("location") or "").strip()
            await response.aclose()
            if not location:
                raise AudioServiceError(
                    f"Upstream вернул HTTP {response.status_code} без заголовка Location"
                )
            next_url = urljoin(current_url, location)
            current_url = _validate_public_http_url(
                next_url, allow_private_host=allow_private_host
            )
            continue
        return response, current_url

    raise AudioServiceError(
        f"Превышен лимит редиректов ({max_redirects}) для {url!r}"
    )


# ------------------------------------------------------------ YTMusic client


def _resolve_ytmusic_proxy_sync() -> str | None:
    """Resolve proxy for requests.Session used by YTMusic, aligned with httpx/yt-dlp."""
    primary, fallback_http = _resolve_httpx_proxy_candidates_sync()
    try:
        aligned = _resolve_usable_httpx_proxy(primary, fallback_http)
    except AudioServiceError:
        aligned = primary

    if not aligned:
        return None
    if _is_socks_proxy(aligned):
        if _pysocks_usable:
            return _normalize_proxy_scheme(aligned, prefer_remote_dns=True)
        if fallback_http:
            return fallback_http
        logger.warning(
            "PySocks не установлен и локальный HTTP-прокси недоступен; "
            "YTMusic будет работать без прокси"
        )
        return None
    return aligned


def _new_ytmusic_session(proxy: str | None) -> Any:
    session = requests.Session()
    session.trust_env = False
    session.headers.update({"User-Agent": BROWSER_USER_AGENT})
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}

    original_request = session.request

    def _request_with_default_timeout(
        method: str, url: str, *args: Any, **kwargs: Any
    ) -> Any:
        kwargs.setdefault("timeout", _YTMUSIC_DEFAULT_REQUEST_TIMEOUT)
        return original_request(method, url, *args, **kwargs)

    session.request = _request_with_default_timeout  # type: ignore[method-assign]
    return session


def _get_ytmusic_language() -> str:
    return get_ytmusic_language()


def _get_ytmusic_chart_country() -> str:
    return get_ytmusic_chart_country()


def _read_config_env_value(key: str) -> str:
    reread = getattr(_app_config, "_reread_env_value", None)
    if callable(reread):
        return str(reread(key, "") or "").strip()
    return str(os.environ.get(key, "") or "").strip()


def _normalize_ytmusic_location(location: str | None) -> str:
    code = str(location or "").strip().strip("\"'").upper()
    if not code or len(code) != 2 or not code.isalpha():
        return ""
    if (
        _YTMUSIC_SUPPORTED_LOCATIONS is not None
        and code not in _YTMUSIC_SUPPORTED_LOCATIONS
    ):
        return ""
    return code


def _get_wave_regions() -> tuple[str, ...]:
    """Return prioritized ISO 3166-1 Alpha-2 regions for waves (RU -> BY -> US)."""
    raw_list = _read_config_env_value("YTMUSIC_WAVE_REGIONS")
    if raw_list:
        explicit_regions: list[str] = []
        for token in re.split(r"[,;\s]+", raw_list):
            code = _normalize_ytmusic_location(token)
            if code and code not in explicit_regions:
                explicit_regions.append(code)
        if explicit_regions:
            return tuple(explicit_regions)

    for key in (
        "YTMUSIC_WAVE_COUNTRY",
        "YTMUSIC_MOOD_COUNTRY",
        "YTMUSIC_LOCATION",
    ):
        code = _normalize_ytmusic_location(_read_config_env_value(key))
        if code:
            ordered = [code]
            for fallback in YTMUSIC_WAVE_REGIONS_DEFAULT:
                if fallback not in ordered:
                    ordered.append(fallback)
            return tuple(ordered)

    return YTMUSIC_WAVE_REGIONS_DEFAULT


def _build_ytmusic_client(
    session: Any,
    language: str,
    location: str,
) -> Any:
    assert YTMusic is not None
    kwargs: dict[str, Any] = {
        "requests_session": session,
        "language": language,
    }
    if location:
        kwargs["location"] = location
    try:
        return YTMusic(**kwargs)
    except TypeError as exc:
        if location and "location" in str(exc):
            kwargs.pop("location", None)
            return YTMusic(**kwargs)
        raise


def _get_ytmusic_sync(location: str | None = None) -> Any | None:
    """Return a thread- and region-local unauthenticated YTMusic instance with proxy-aware Session."""
    global _ytmusic_client, _ytmusic_session, _ytmusic_proxy
    global _ytmusic_unavailable_logged, _pysocks_usable

    if YTMusic is None or requests is None:
        if not _ytmusic_unavailable_logged:
            _ytmusic_unavailable_logged = True
            logger.warning(
                "Библиотека ytmusicapi не установлена; используются фоллбэки yt-dlp и Deezer"
            )
        return None

    desired_proxy = _resolve_ytmusic_proxy_sync()
    language = _get_ytmusic_language()
    normalized_location = _normalize_ytmusic_location(location)
    tid = threading.get_ident()
    cache_key = (tid, normalized_location)

    with _ytmusic_lock:
        existing = _ytmusic_clients.get(cache_key)
        if (
            existing is not None
            and existing[2] == desired_proxy
            and existing[3] == language
        ):
            return existing[0]

    old_session = existing[1] if existing is not None else None
    session = _new_ytmusic_session(desired_proxy)

    try:
        client = _build_ytmusic_client(session, language, normalized_location)
    except Exception as exc:
        session.close()
        if _is_socks_proxy(desired_proxy) and "pysocks" in str(exc).lower():
            _pysocks_usable = False
            fallback_proxy = _probe_local_http_fallback(desired_proxy)
            retry_session = _new_ytmusic_session(fallback_proxy)
            try:
                client = _build_ytmusic_client(
                    retry_session, language, normalized_location
                )
                session = retry_session
                desired_proxy = fallback_proxy
            except Exception:
                retry_session.close()
                logger.debug(
                    "Не удалось инициализировать YTMusic после фоллбэка прокси",
                    exc_info=True,
                )
                return None
        else:
            logger.debug(
                "Не удалось инициализировать YTMusic (location=%r)",
                normalized_location or "default",
                exc_info=True,
            )
            return None

    with _ytmusic_lock:
        previous_for_key = _ytmusic_clients.get(cache_key)
        if previous_for_key is not None and previous_for_key[1] is not old_session:
            # Another assignment happened concurrently on this key; close the older one too.
            if old_session is not None:
                try:
                    old_session.close()
                except Exception:
                    pass
            old_session = previous_for_key[1]
        _ytmusic_clients[cache_key] = (client, session, desired_proxy, language)
        _ytmusic_client = client
        _ytmusic_session = session
        _ytmusic_proxy = desired_proxy

    if old_session is not None:
        try:
            old_session.close()
        except Exception:
            logger.debug("Ошибка при закрытии старой сессии YTMusic", exc_info=True)

    return client


def _call_get_ytmusic_sync(location: str | None = None) -> Any | None:
    if not location:
        return _get_ytmusic_sync()
    try:
        sig = inspect.signature(_get_ytmusic_sync)
        accepts_location = (
            "location" in sig.parameters
            or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            )
        )
    except (TypeError, ValueError):
        accepts_location = False
    if accepts_location:
        return _get_ytmusic_sync(location=location)
    return _get_ytmusic_sync()


def _ytmusic_call_sync(method_name: str, *args: Any, **kwargs: Any) -> Any:
    """Invoke a YTMusic method and invalidate proxy cache on transport errors."""
    global _pysocks_usable
    location = kwargs.pop("location", None)
    ytm = _call_get_ytmusic_sync(location)
    if ytm is None:
        return None
    try:
        return getattr(ytm, method_name)(*args, **kwargs)
    except Exception as exc:
        err_lower = str(exc).lower()
        if "pysocks" in err_lower or "socks support" in err_lower:
            proxy_now = _resolve_ytmusic_proxy_sync()
            if _pysocks_usable and _is_socks_proxy(proxy_now):
                _pysocks_usable = False
                _invalidate_proxy_cache()
            retry_ytm = _call_get_ytmusic_sync(location)
            if retry_ytm is not None and retry_ytm is not ytm:
                try:
                    return getattr(retry_ytm, method_name)(*args, **kwargs)
                except Exception as retry_exc:
                    if _is_transport_error(retry_exc):
                        _invalidate_proxy_cache()
                    raise
        if _is_transport_error(exc):
            _invalidate_proxy_cache()
        raise


def _close_ytmusic_sync() -> None:
    global _ytmusic_client, _ytmusic_session, _ytmusic_proxy
    sessions_to_close: list[Any] = []
    with _ytmusic_lock:
        for entry in _ytmusic_clients.values():
            sess = (
                entry[1]
                if isinstance(entry, tuple) and len(entry) >= 2
                else None
            )
            if sess is not None and sess not in sessions_to_close:
                sessions_to_close.append(sess)
        _ytmusic_clients.clear()
        if (
            _ytmusic_session is not None
            and _ytmusic_session not in sessions_to_close
        ):
            sessions_to_close.append(_ytmusic_session)
        _ytmusic_client = None
        _ytmusic_session = None
        _ytmusic_proxy = None
    for session in sessions_to_close:
        try:
            session.close()
        except Exception:
            logger.debug("Ошибка при закрытии сессии YTMusic", exc_info=True)


async def _deezer_get_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = 8.0,
) -> Mapping[str, Any]:
    """Perform a concurrency-limited async GET to Deezer API via shared client."""
    headers = {
        "Accept": "application/json",
        "User-Agent": BROWSER_USER_AGENT,
    }
    payload: Any = None
    async with _get_deezer_semaphore():
        for attempt in (1, 2):
            try:
                async with _use_http_client() as client:
                    response = await client.get(
                        url,
                        params=params,
                        headers=headers,
                        timeout=timeout,
                        follow_redirects=True,
                    )
                    response.raise_for_status()
                    payload = response.json()
                break
            except httpx.TransportError:
                _invalidate_proxy_cache()
                if attempt == 2:
                    raise

    if not isinstance(payload, Mapping):
        return {}

    error_obj = payload.get("error")
    if error_obj:
        if isinstance(error_obj, Mapping):
            err_code = error_obj.get("code")
            err_type = error_obj.get("type") or "DeezerError"
            err_msg = error_obj.get("message") or str(error_obj)
            raise AudioServiceError(
                f"Deezer API вернул ошибку ({err_type}, code={err_code}): {err_msg}"
            )
        raise AudioServiceError(f"Deezer API вернул ошибку: {error_obj}")

    return payload


# ------------------------------------------------ thumbnail normalization/cache


_GOOGLE_THUMB_WH_RE = re.compile(r"(^|-)w(\d+)-h(\d+)(?=-|$)")
_GOOGLE_THUMB_S_RE = re.compile(r"(^|-)s(\d+)(?=-|$)")
_GOOGLE_THUMB_L_RE = re.compile(r"(^|-)l(\d+)(?=-|$)")

_YTIMG_PATH_RE = re.compile(
    r"^/(?:vi|vi_webp)/([A-Za-z0-9_-]{11})/([A-Za-z0-9_]+)\.(?:jpg|jpeg|webp)$",
    re.IGNORECASE,
)
_YTIMG_STANDARD_NAMES = frozenset(
    {
        "default",
        "mqdefault",
        "hqdefault",
        "sddefault",
        "hq720",
        "maxresdefault",
        "0",
    }
)
_YTIMG_ESTIMATED_AREAS: dict[str, int] = {
    "maxresdefault": 1280 * 720,
    "hq720": 1280 * 720,
    "sddefault": 640 * 480,
    "hqdefault": 480 * 360,
    "0": 480 * 360,
    "mqdefault": 320 * 180,
    "default": 120 * 90,
}

_DEEZER_THUMB_SIZE_RE = re.compile(
    r"/(\d{2,4})x(\d{2,4})(-[^/?#]+\.(?:jpg|jpeg|png|webp))$",
    re.IGNORECASE,
)


def _is_google_image_host(hostname: str) -> bool:
    return (
        hostname == "googleusercontent.com"
        or hostname.endswith(".googleusercontent.com")
        or hostname == "ggpht.com"
        or hostname.endswith(".ggpht.com")
    )


def _is_ytimg_host(hostname: str) -> bool:
    return (
        hostname == "img.youtube.com"
        or hostname == "ytimg.com"
        or hostname.endswith(".ytimg.com")
    )


def _is_deezer_image_host(hostname: str) -> bool:
    return hostname == "dzcdn.net" or hostname.endswith(".dzcdn.net")


def _rewrite_google_thumb_size(
    url: str,
    target_size: int,
    *,
    allow_downscale: bool = False,
) -> str:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not _is_google_image_host(host):
        return url

    base_path, sep, params_part = parsed.path.rpartition("=")
    if not sep or not params_part:
        return url

    updated = params_part
    changed = False

    wh_match = _GOOGLE_THUMB_WH_RE.search(updated)
    if wh_match:
        prefix, raw_w, raw_h = wh_match.groups()
        w = int(raw_w)
        h = int(raw_h)
        max_dim = max(w, h)
        if w > 0 and h > 0 and (
            max_dim < target_size
            or (allow_downscale and max_dim > target_size)
        ):
            if w == h:
                new_w = target_size
                new_h = target_size
            else:
                scale = target_size / float(max_dim)
                new_w = max(1, int(round(w * scale)))
                new_h = max(1, int(round(h * scale)))
            updated = (
                updated[: wh_match.start()]
                + f"{prefix}w{new_w}-h{new_h}"
                + updated[wh_match.end() :]
            )
            changed = True
    else:
        s_match = _GOOGLE_THUMB_S_RE.search(updated)
        if s_match:
            prefix, raw_s = s_match.groups()
            size = int(raw_s)
            if size > 0 and (
                size < target_size or (allow_downscale and size > target_size)
            ):
                updated = (
                    updated[: s_match.start()]
                    + f"{prefix}s{target_size}"
                    + updated[s_match.end() :]
                )
                changed = True

    l_match = _GOOGLE_THUMB_L_RE.search(updated)
    if l_match:
        prefix, raw_q = l_match.groups()
        if int(raw_q) < 90:
            updated = (
                updated[: l_match.start()]
                + f"{prefix}l90"
                + updated[l_match.end() :]
            )
            changed = True

    if not changed and parsed.scheme.lower() == "https" and not parsed.fragment:
        return url

    scheme = "https" if parsed.scheme.lower() in ("http", "https") else parsed.scheme
    new_path = f"{base_path}={updated}"
    return urlunsplit((scheme, parsed.netloc, new_path, parsed.query, ""))


def _rewrite_deezer_thumb_size(
    url: str,
    target_size: int,
    *,
    allow_downscale: bool = False,
) -> str:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not _is_deezer_image_host(host):
        return url

    match = _DEEZER_THUMB_SIZE_RE.search(parsed.path)
    if not match:
        return url

    w = int(match.group(1))
    h = int(match.group(2))
    tail = match.group(3)
    if w <= 0 or h <= 0 or w != h:
        return url
    if not (w < target_size or (allow_downscale and w > target_size)):
        if parsed.scheme.lower() == "https" and not parsed.fragment:
            return url
        return urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, ""))

    new_path = (
        parsed.path[: match.start()]
        + f"/{target_size}x{target_size}{tail}"
    )
    return urlunsplit(("https", parsed.netloc, new_path, parsed.query, ""))


def _normalize_thumbnail_url(url: str) -> str:
    """Normalize thumbnail URL to a single canonical high-resolution URL per asset."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = f"https:{raw}"

    try:
        parsed = urlsplit(raw)
    except ValueError:
        return raw

    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if scheme not in ("http", "https") or not host:
        return raw

    if _is_google_image_host(host):
        return _rewrite_google_thumb_size(raw, _THUMB_GOOGLE_TARGET_SIZE)

    if _is_ytimg_host(host):
        yt_match = _YTIMG_PATH_RE.match(parsed.path)
        if yt_match and yt_match.group(2).lower() in _YTIMG_STANDARD_NAMES:
            video_id = yt_match.group(1)
            return f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg"
        return raw

    if _is_deezer_image_host(host):
        return _rewrite_deezer_thumb_size(raw, _THUMB_DEEZER_TARGET_SIZE)

    return raw


def _thumbnail_fallback_urls(
    canonical_url: str, original_url: str
) -> list[str]:
    """Build ordered fallback URLs when canonical high-res thumbnail is unavailable."""
    candidates: list[str] = [canonical_url]
    parsed = urlsplit(canonical_url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")

    if _is_ytimg_host(host):
        yt_match = _YTIMG_PATH_RE.match(parsed.path)
        if yt_match and yt_match.group(2).lower() == "maxresdefault":
            video_id = yt_match.group(1)
            candidates.append(
                f"https://i.ytimg.com/vi/{video_id}/sddefault.jpg"
            )
            candidates.append(
                f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
            )
    elif _is_google_image_host(host) and canonical_url != original_url:
        mid_google = _rewrite_google_thumb_size(
            canonical_url, _THUMB_GOOGLE_FALLBACK_SIZE, allow_downscale=True
        )
        candidates.append(mid_google)
    elif _is_deezer_image_host(host) and canonical_url != original_url:
        mid_deezer = _rewrite_deezer_thumb_size(
            canonical_url, _THUMB_DEEZER_FALLBACK_SIZE, allow_downscale=True
        )
        candidates.append(mid_deezer)

    if original_url:
        candidates.append(original_url)

    unique: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in unique:
            unique.append(candidate)
    return unique


def _thumbnail_source_priority(url: str) -> int:
    host = (urlsplit(url).hostname or "").strip().lower().rstrip(".")
    if (
        host == "googleusercontent.com"
        or host.endswith(".googleusercontent.com")
        or _is_deezer_image_host(host)
    ):
        return 2
    return 1


def _estimate_thumbnail_area(url: str) -> int:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if _is_google_image_host(host):
        _, sep, params_part = parsed.path.rpartition("=")
        if sep and params_part:
            wh = _GOOGLE_THUMB_WH_RE.search(params_part)
            if wh:
                return int(wh.group(2)) * int(wh.group(3))
            sm = _GOOGLE_THUMB_S_RE.search(params_part)
            if sm:
                side = int(sm.group(2))
                return side * side
    elif _is_ytimg_host(host):
        yt_match = _YTIMG_PATH_RE.match(parsed.path)
        if yt_match:
            return _YTIMG_ESTIMATED_AREAS.get(yt_match.group(2).lower(), 0)
    elif _is_deezer_image_host(host):
        dz = _DEEZER_THUMB_SIZE_RE.search(parsed.path)
        if dz:
            return int(dz.group(1)) * int(dz.group(2))
    return 0


def _thumb_cache_put(target: str, value: tuple[bytes, str]) -> None:
    global _thumb_cache_bytes

    payload_size = len(value[0])
    if payload_size > _THUMB_CACHE_MAX_BYTES:
        return

    with _thumb_cache_lock:
        existing = _thumb_cache.pop(target, None)
        if existing is not None:
            _thumb_cache_bytes = max(0, _thumb_cache_bytes - len(existing[0]))

        _thumb_cache[target] = value
        _thumb_cache_bytes += payload_size

        while (
            len(_thumb_cache) > _THUMB_CACHE_MAX_ITEMS
            or _thumb_cache_bytes > _THUMB_CACHE_MAX_BYTES
        ):
            _, evicted = _thumb_cache.popitem(last=False)
            _thumb_cache_bytes = max(0, _thumb_cache_bytes - len(evicted[0]))


async def _stream_thumbnail_once(
    client: httpx.AsyncClient, url: str
) -> tuple[int, bytes, str]:
    """Fetch an image URL with redirect validation, MIME check, and size limit."""
    headers = {"User-Agent": BROWSER_USER_AGENT, "Accept": "image/*,*/*;q=0.8"}
    current_url = _validate_public_http_url(url)

    for _ in range(_THUMB_MAX_REDIRECTS + 1):
        request = client.build_request(
            "GET", current_url, headers=headers, timeout=_THUMB_TIMEOUT
        )
        response = await client.send(
            request,
            stream=True,
            follow_redirects=False,
        )
        try:
            if response.status_code in (301, 302, 303, 307, 308):
                location = (response.headers.get("location") or "").strip()
                if not location:
                    response.raise_for_status()
                next_url = urljoin(current_url, location)
                current_url = _validate_public_http_url(next_url)
                continue

            if response.status_code in (403, 404):
                return response.status_code, b"", ""

            response.raise_for_status()

            raw_ct = response.headers.get("content-type", "")
            media_type = raw_ct.split(";", 1)[0].strip().lower()
            if not media_type.startswith("image/"):
                raise ValueError(
                    f"Thumbnail response is not an image: {media_type or 'unknown'!r}"
                )

            cl_header = (response.headers.get("content-length") or "").strip()
            if cl_header.isdigit() and int(cl_header) > _THUMB_MAX_FILE_BYTES:
                raise ValueError(
                    f"Thumbnail exceeds size limit ({int(cl_header)} bytes)"
                )

            buf = bytearray()
            async for chunk in response.aiter_bytes(CHUNK_SIZE):
                if not chunk:
                    continue
                if len(buf) + len(chunk) > _THUMB_MAX_FILE_BYTES:
                    raise ValueError("Thumbnail exceeds size limit")
                buf.extend(chunk)

            if not buf:
                raise ValueError("Thumbnail response body is empty")

            return response.status_code, bytes(buf), media_type
        finally:
            await response.aclose()

    raise ValueError("Too many redirects while fetching thumbnail")


async def _fetch_thumbnail_uncached(
    canonical_target: str, original_target: str
) -> tuple[bytes, str]:
    candidates = _thumbnail_fallback_urls(canonical_target, original_target)
    last_status = 404
    last_exc: Exception | None = None

    async with _get_thumb_semaphore():
        for index, candidate in enumerate(candidates):
            has_more = index < len(candidates) - 1
            for attempt in (1, 2):
                try:
                    async with _use_http_client() as client:
                        status_code, data, media_type = await asyncio.wait_for(
                            _stream_thumbnail_once(client, candidate),
                            timeout=_THUMB_TIMEOUT.read,
                        )
                except (httpx.TransportError, asyncio.TimeoutError) as exc:
                    last_exc = exc
                    _invalidate_proxy_cache()
                    if attempt == 1:
                        continue
                    if has_more:
                        logger.debug(
                            "Сетевой сбой загрузки обложки %r (%s), пробую фоллбэк",
                            candidate,
                            exc,
                        )
                        break
                    raise
                except (ValueError, httpx.HTTPStatusError) as exc:
                    last_exc = exc
                    if has_more:
                        logger.debug(
                            "Обложка %r недоступна (%s), пробую следующий фоллбэк",
                            candidate,
                            exc,
                        )
                        break
                    raise

                if status_code < 400 and data:
                    result = (data, media_type or "image/jpeg")
                    _thumb_cache_put(canonical_target, result)
                    return result

                last_status = status_code
                if has_more:
                    logger.debug(
                        "Обложка %r вернула HTTP %d, пробую следующий фоллбэк",
                        candidate,
                        status_code,
                    )
                break

    if last_exc is not None:
        raise last_exc
    raise httpx.HTTPStatusError(
        f"Thumbnail request failed with HTTP {last_status}",
        request=httpx.Request("GET", canonical_target),
        response=httpx.Response(last_status),
    )


async def fetch_thumbnail_bytes(url: str) -> tuple[bytes, str]:
    """Fetch thumbnail image through shared HTTP client with byte-bounded LRU and coalescing."""
    try:
        raw_target = _validate_public_http_url(url)
    except ValueError as exc:
        raise ValueError(f"Invalid thumbnail URL: {exc}") from exc

    normalized = _normalize_thumbnail_url(raw_target)
    try:
        target = _validate_public_http_url(normalized)
    except ValueError:
        target = raw_target

    loop = asyncio.get_running_loop()
    with _thumb_cache_lock:
        cached = _thumb_cache.get(target)
        if cached is not None:
            _thumb_cache.move_to_end(target)
            return cached

        task = _thumb_inflight.get(target)
        if not _is_task_active_on_loop(task, loop):
            task = asyncio.create_task(
                _fetch_thumbnail_uncached(target, raw_target),
                name=f"thumb-fetch:{hashlib.md5(target.encode('utf-8')).hexdigest()[:8]}",
            )
            _thumb_inflight[target] = task

            def _cleanup(
                done_task: asyncio.Task[tuple[bytes, str]], key: str = target
            ) -> None:
                with _thumb_cache_lock:
                    if _thumb_inflight.get(key) is done_task:
                        _thumb_inflight.pop(key, None)
                if not done_task.cancelled():
                    done_task.exception()

            task.add_done_callback(_cleanup)

    assert task is not None
    return await asyncio.shield(task)


def _yt_dlp_base_params() -> dict[str, Any]:
    """Return base yt-dlp options tuned for VPN/TUN stability and proxy alignment."""
    return {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 20,
        "retries": 3,
        "extractor_retries": 2,
        # Empty string explicitly disables env proxy inheritance to stay aligned with httpx.
        "proxy": _effective_ytdlp_proxy_sync(),
    }


_TRANSPORT_ERROR_MARKERS = (
    "timed out",
    "timeout",
    "tls handshake",
    "unexpected tls packet",
    "ssl:",
    "connection reset",
    "connection refused",
    "connection aborted",
    "remote end closed connection",
    "broken pipe",
    "network is unreachable",
    "temporary failure in name resolution",
    "name or service not known",
    "getaddrinfo failed",
    "cannot connect to proxy",
    "proxyerror",
)


def _is_transport_error(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in text for marker in _TRANSPORT_ERROR_MARKERS)


def _ydl_extract_info(
    url: str, params: dict[str, Any]
) -> Mapping[str, Any] | None:
    """Run ``extract_info`` with one extra retry on transport errors."""
    attempts = 2
    last_exc: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            with yt_dlp.YoutubeDL(params) as ydl:
                return ydl.extract_info(url, download=False)
        except Exception as exc:
            last_exc = exc
            if attempt >= attempts or not _is_transport_error(exc):
                break
            logger.warning(
                "yt-dlp network failure for %r (попытка %d), повторяю: %s",
                url,
                attempt,
                exc,
            )
            _invalidate_proxy_cache()
            refreshed = _effective_ytdlp_proxy_sync()
            if refreshed != params.get("proxy", ""):
                new_params = dict(params)
                new_params["proxy"] = refreshed
                params = new_params
    raise last_exc  # type: ignore[misc]


async def close_stream_client() -> None:
    """Close shared HTTP/YTMusic clients, tasks, and thread pools. Safe to call repeatedly."""
    global _stream_client, _stream_client_proxy, _stream_client_loop
    global TRENDING_REFRESH_TASK, _shutting_down
    global _ytdlp_interactive_executor, _ytdlp_background_executor
    global _ytmusic_executor, _io_executor

    loop = asyncio.get_running_loop()

    with _executor_lock:
        _shutting_down = True
        cancel_events = list(_active_ytdlp_cancel_events)

    for cancel_event in cancel_events:
        cancel_event.set()

    try:
        pending_tasks: list[asyncio.Task[Any]] = []

        with _audio_download_lock:
            flights = list(_audio_download_inflight.values())
            _audio_download_inflight.clear()
            for flight in flights:
                flight.cancelled = True
        for flight in flights:
            if _cancel_task_safely(flight.task, loop):
                pending_tasks.append(flight.task)

        async with _get_trending_cache_lock():
            if TRENDING_REFRESH_TASK is not None:
                if _cancel_task_safely(TRENDING_REFRESH_TASK, loop):
                    pending_tasks.append(TRENDING_REFRESH_TASK)
            TRENDING_REFRESH_TASK = None

        with _thumb_cache_lock:
            thumb_tasks = list(_thumb_inflight.values())
            _thumb_inflight.clear()
        for thumb_task in thumb_tasks:
            if _cancel_task_safely(thumb_task, loop):
                pending_tasks.append(thumb_task)

        with _stream_resolve_lock:
            resolve_tasks = list(_stream_resolve_inflight.values())
            _stream_resolve_inflight.clear()
        for resolve_task in resolve_tasks:
            if _cancel_task_safely(resolve_task, loop):
                pending_tasks.append(resolve_task)

        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)

        clients_to_close: list[
            tuple[httpx.AsyncClient, asyncio.AbstractEventLoop | None]
        ] = []
        stale_tasks: list[asyncio.Task[Any]] = []
        async with _get_stream_client_lock():
            if _stream_client is not None and not _stream_client.is_closed:
                clients_to_close.append((_stream_client, _stream_client_loop))
            _stream_client = None
            _stream_client_proxy = None
            _stream_client_loop = None

            with _client_state_lock:
                raw_stale_tasks = list(_stale_client_close_tasks)
                _stale_client_close_tasks.clear()
                raw_stale_clients = [
                    (stale_client, _client_loops.get(stale_client))
                    for stale_client in _stale_stream_clients
                    if not stale_client.is_closed
                ]
                _stale_stream_clients.clear()
                _stale_client_idle_events.clear()
                _client_active_uses.clear()

            for stale_task in raw_stale_tasks:
                if _cancel_task_safely(stale_task, loop):
                    stale_tasks.append(stale_task)
            clients_to_close.extend(raw_stale_clients)

        if stale_tasks:
            await asyncio.gather(*stale_tasks, return_exceptions=True)

        seen_client_ids: set[int] = set()
        for client_to_close, owner_loop in clients_to_close:
            if id(client_to_close) in seen_client_ids or client_to_close.is_closed:
                continue
            seen_client_ids.add(id(client_to_close))
            if owner_loop is not None and owner_loop is not loop:
                if not owner_loop.is_closed():
                    try:
                        owner_loop.call_soon_threadsafe(
                            lambda c=client_to_close: asyncio.create_task(
                                c.aclose()
                            )
                        )
                    except RuntimeError:
                        pass
                continue
            try:
                await client_to_close.aclose()
            except Exception:
                logger.debug("Ошибка при закрытии HTTP-клиента", exc_info=True)

        _close_ytmusic_sync()

        with _executor_lock:
            ytdlp_play_exec = _ytdlp_interactive_executor
            ytdlp_bg_exec = _ytdlp_background_executor
            ytmusic_exec = _ytmusic_executor
            io_exec = _io_executor
            _ytdlp_interactive_executor = None
            _ytdlp_background_executor = None
            _ytmusic_executor = None
            _io_executor = None

        for executor in (ytdlp_play_exec, ytdlp_bg_exec, ytmusic_exec, io_exec):
            if executor is not None:
                executor.shutdown(wait=False, cancel_futures=True)
    finally:
        # Allow clean restart of the service (e.g. in tests or app reloads)
        with _executor_lock:
            _shutting_down = False


# ------------------------------------------------------ metadata & formatting


_TOPIC_SUFFIX_RE = re.compile(r"\s*-\s*Topic\s*$", re.IGNORECASE)


def _strip_topic_suffix(name: str) -> str:
    return _TOPIC_SUFFIX_RE.sub("", name).strip()


def _extract_yt_artist(entry: Mapping[str, Any]) -> str:
    """Extract artist from YouTube/yt-dlp metadata, preferring artist/creator over uploader."""
    artists_list = entry.get("artists")
    if isinstance(artists_list, list):
        names: list[str] = []
        for item in artists_list:
            if isinstance(item, Mapping):
                val = _strip_topic_suffix(str(item.get("name") or "").strip())
            else:
                val = _strip_topic_suffix(str(item or "").strip())
            if val and val not in names:
                names.append(val)
        if names:
            return ", ".join(names)

    for key in ("artist", "creator", "uploader", "channel"):
        raw = str(entry.get(key) or "").strip()
        if raw:
            cleaned = _strip_topic_suffix(raw)
            if cleaned:
                return cleaned
    return ""


def _coerce_duration(value: Any) -> int:
    if isinstance(value, str) and ":" in value:
        parts = [p.strip() for p in value.split(":")]
        if all(p.isdigit() for p in parts) and 2 <= len(parts) <= 3:
            total = 0
            for part in parts:
                total = total * 60 + int(part)
            return max(0, total)
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        return 0
    return max(0, seconds)


def _parse_ytmusic_duration(item: Mapping[str, Any]) -> int:
    for key in ("duration_seconds", "duration", "length"):
        val = item.get(key)
        if val is not None:
            parsed = _coerce_duration(val)
            if parsed > 0:
                return parsed
    return 0


def _best_thumbnail(entry: Mapping[str, Any]) -> str:
    """Pick the highest-quality artwork from entry metadata and normalize it to a canonical URL."""
    candidates: list[tuple[int, int, int, str]] = []
    idx = 0

    def _add_candidate(
        raw_url: Any, width: Any = None, height: Any = None
    ) -> None:
        nonlocal idx
        url = str(raw_url or "").strip()
        if not url:
            return
        if url.startswith("//"):
            url = f"https:{url}"
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return
        w = _coerce_duration(width)
        h = _coerce_duration(height)
        area = w * h if (w > 0 and h > 0) else _estimate_thumbnail_area(url)
        priority = _thumbnail_source_priority(url)
        candidates.append((priority, area, idx, url))
        idx += 1

    def _add_thumbnail_list(items: Any) -> None:
        if not isinstance(items, list):
            return
        for thumbnail in items:
            if isinstance(thumbnail, Mapping):
                _add_candidate(
                    thumbnail.get("url"),
                    thumbnail.get("width"),
                    thumbnail.get("height"),
                )
            elif isinstance(thumbnail, str) and thumbnail.strip():
                _add_candidate(thumbnail)

    _add_thumbnail_list(entry.get("thumbnails"))

    direct = entry.get("thumbnail")
    if isinstance(direct, list):
        _add_thumbnail_list(direct)
    elif isinstance(direct, str) and direct.strip():
        _add_candidate(direct)

    if not candidates:
        return ""

    best_url = max(candidates, key=lambda item: (item[0], item[1], item[2]))[3]
    return _normalize_thumbnail_url(best_url)


def _ytmusic_item_to_track(
    item: Mapping[str, Any],
    *,
    min_seconds: int = MIN_TRACK_SECONDS,
    max_seconds: int = MAX_TRACK_SECONDS,
    allow_missing_duration: bool = False,
) -> dict[str, Any] | None:
    if (
        item.get("podcast")
        or item.get("videoType") == "MUSIC_VIDEO_TYPE_PODCAST_EPISODE"
    ):
        return None
    video_id = str(item.get("videoId") or "").strip()
    title = str(item.get("title") or "").strip()
    if not video_id or not title:
        return None
    if TITLE_EXCLUDE_RE.search(title):
        return None

    duration = _parse_ytmusic_duration(item)
    if duration > 0:
        if not (min_seconds <= duration <= max_seconds):
            return None
    elif not allow_missing_duration:
        return None

    artist = _extract_yt_artist(item)
    if not artist:
        author = item.get("author")
        if isinstance(author, Mapping):
            artist = _strip_topic_suffix(str(author.get("name") or "").strip())
        elif isinstance(author, str):
            artist = _strip_topic_suffix(author.strip())

    return {
        "track_id": video_id,
        "title": title,
        "artist": artist,
        "duration": duration,
        "thumbnail": _best_thumbnail(item),
    }


def _deezer_item_to_track(
    item: Mapping[str, Any],
    *,
    min_seconds: int = MIN_TRACK_SECONDS,
    max_seconds: int = MAX_TRACK_SECONDS,
) -> dict[str, Any] | None:
    deezer_id = item.get("id")
    title = str(item.get("title") or "").strip()
    if not deezer_id or not title or TITLE_EXCLUDE_RE.search(title):
        return None
    artist_obj = item.get("artist")
    artist = (
        str(artist_obj.get("name") or "").strip()
        if isinstance(artist_obj, Mapping)
        else ""
    )
    album_obj = item.get("album")
    thumbnail = ""
    if isinstance(album_obj, Mapping):
        raw_cover = str(
            album_obj.get("cover_xl")
            or album_obj.get("cover_big")
            or album_obj.get("cover_medium")
            or album_obj.get("cover")
            or album_obj.get("cover_small")
            or ""
        ).strip()
        thumbnail = _normalize_thumbnail_url(raw_cover)
    duration = _coerce_duration(item.get("duration"))
    if duration > 0 and not (min_seconds <= duration <= max_seconds):
        return None
    return {
        "track_id": f"deezer:{deezer_id}",
        "title": title,
        "artist": artist,
        "duration": duration or 180,
        "thumbnail": thumbnail,
    }


def _refine_search_query(query: str) -> str:
    lowered = query.lower()
    if "official audio" in lowered or "lyrics" in lowered:
        return query
    if re.search(r"\baudio\b", lowered):
        return query
    return f"{query} audio"


def _entry_duration(entry: Mapping[str, Any]) -> int | None:
    raw = entry.get("duration")
    if raw is None:
        return None
    seconds = _coerce_duration(raw)
    return seconds if seconds > 0 else None


def _is_music_track(entry: Mapping[str, Any]) -> bool:
    if entry.get("live_status") == "is_live" or entry.get("is_live"):
        return False

    title = str(entry.get("title") or "").strip()
    if TITLE_EXCLUDE_RE.search(title):
        return False

    duration = _entry_duration(entry)
    if duration is None:
        return False
    return MIN_TRACK_SECONDS <= duration <= MAX_TRACK_SECONDS


# ----------------------------------------------------------- search ranking


_SEARCH_NOISE_RE = re.compile(
    r"(?:\(|\[)\s*(?:official\s+(?:audio|video|music\s+video|lyric\s+video|visualizer)|"
    r"lyrics?|lyric\s+video|audio|visualizer|hd|hq|4k)\s*(?:\)|\])"
    r"|\b(?:official\s+(?:audio|video|music\s+video|lyric\s+video|visualizer)|"
    r"lyric\s+video|vevo)\b|\s*-\s*topic\b",
    re.IGNORECASE,
)

_SEARCH_VARIANT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "remix",
        re.compile(
            r"\b(?:remix|rmx|rework|bootleg|vip\s+mix|flip|club\s+mix|"
            r"dub\s+mix|ремикс)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "edit",
        re.compile(
            r"\b(?:edit|radio\s+edit|extended(?:\s+(?:mix|version))?|"
            r"mashup|эдит|мэшап)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "live",
        re.compile(
            r"\b(?:live|concert|unplugged|session|концерт|лайв)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cover",
        re.compile(
            r"\b(?:cover|tribute|кавер)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "speed",
        re.compile(
            r"\b(?:slowed|sped\s*up|speed\s*up|nightcore|daycore|reverb|"
            r"8d(?:\s+audio)?|bass\s*boost(?:ed)?|pitched|chopped|screwed|"
            r"замедлен\w*|ускорен\w*|реверб)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "instrumental",
        re.compile(
            r"\b(?:instrumental|karaoke|backing\s+track|"
            r"инструментал\w*|караоке|минус(?:овка)?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "acoustic",
        re.compile(
            r"\b(?:acoustic|piano\s+version|orchestral\s+version|"
            r"акустич\w*|акустик\w*)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "demo",
        re.compile(
            r"\b(?:demo|snippet|teaser|демо|сниппет)\b",
            re.IGNORECASE,
        ),
    ),
)


def _normalize_search_text(text: Any) -> str:
    cleaned = re.sub(r"[\u200b-\u200f\uFEFF]", "", str(text or ""))
    cleaned = cleaned.lower().replace("ё", "е")
    tokens = re.findall(r"[\w\d]+", cleaned, flags=re.UNICODE)
    return " ".join(tokens)


def _detect_track_variants(text: Any) -> set[str]:
    raw = str(text or "")
    if not raw:
        return set()
    matched: set[str] = set()
    for name, pattern in _SEARCH_VARIANT_PATTERNS:
        if pattern.search(raw):
            matched.add(name)
    return matched


def _strip_search_noise(text: Any) -> str:
    cleaned = _SEARCH_NOISE_RE.sub(" ", str(text or ""))
    return " ".join(cleaned.split()).strip(" -–—")


def _token_overlap_score(
    query_tokens: list[str], candidate_tokens: set[str]
) -> float:
    if not query_tokens or not candidate_tokens:
        return 0.0

    score = 0.0
    for q_tok in query_tokens:
        if q_tok in candidate_tokens:
            score += 1.0
            continue
        if len(q_tok) < 3:
            continue
        best_partial = 0.0
        for c_tok in candidate_tokens:
            if len(c_tok) < 3:
                continue
            if c_tok.startswith(q_tok) or q_tok.startswith(c_tok):
                ratio = min(len(q_tok), len(c_tok)) / float(
                    max(len(q_tok), len(c_tok))
                )
                if ratio >= 0.6:
                    best_partial = max(best_partial, 0.75 * ratio)
                    continue
            if abs(len(q_tok) - len(c_tok)) <= 2:
                seq_ratio = SequenceMatcher(None, q_tok, c_tok).ratio()
                if seq_ratio >= 0.8:
                    best_partial = max(best_partial, 0.65 * seq_ratio)
        score += best_partial

    return score / float(len(query_tokens))


def _score_search_track(
    track: Mapping[str, Any],
    *,
    query_norm: str,
    query_tokens: list[str],
    query_variants: set[str],
    provider_index: int,
) -> float:
    raw_title = str(track.get("title") or "").strip()
    raw_artist = str(track.get("artist") or "").strip()

    clean_title = _strip_search_noise(raw_title)
    clean_artist = _strip_search_noise(raw_artist)

    title_norm = _normalize_search_text(clean_title)
    artist_norm = _normalize_search_text(clean_artist)
    combined_norm = " ".join(part for part in (artist_norm, title_norm) if part)
    reversed_norm = " ".join(part for part in (title_norm, artist_norm) if part)

    # Also evaluate split "Artist - Title" when yt-dlp embeds artist inside title
    parsed_title_norm = title_norm
    if " - " in clean_title or " – " in clean_title or " — " in clean_title:
        parts = re.split(r"\s+[-–—]\s+", clean_title, maxsplit=1)
        if len(parts) == 2 and parts[1].strip():
            right_norm = _normalize_search_text(parts[1])
            if right_norm:
                parsed_title_norm = right_norm

    title_tokens = set(title_norm.split()) if title_norm else set()
    artist_tokens = set(artist_norm.split()) if artist_norm else set()
    combined_tokens = title_tokens | artist_tokens

    # 1. Word coverage across title + artist (main signal pushing unrelated tracks down)
    token_recall = _token_overlap_score(query_tokens, combined_tokens)
    title_recall = _token_overlap_score(query_tokens, title_tokens)
    artist_recall = _token_overlap_score(query_tokens, artist_tokens)

    score = token_recall * 5.0 + title_recall * 0.6

    if len(query_tokens) >= 2 and title_recall > 0.0 and artist_recall > 0.0:
        score += 0.8

    # 2. Exact / substring / sequence similarity to the user query
    candidate_strings = [
        s
        for s in (
            title_norm,
            parsed_title_norm,
            artist_norm,
            combined_norm,
            reversed_norm,
        )
        if s
    ]
    if query_norm:
        if query_norm == title_norm or query_norm == parsed_title_norm:
            score += 1.8
        elif query_norm == combined_norm or query_norm == reversed_norm:
            score += 2.0
        elif query_norm == artist_norm:
            score += 1.0
        elif len(query_norm) >= 3 and (
            query_norm in title_norm
            or query_norm in combined_norm
            or query_norm in reversed_norm
        ):
            score += 0.7

        if candidate_strings:
            best_ratio = max(
                SequenceMatcher(None, query_norm, cand).ratio()
                for cand in candidate_strings
            )
            score += best_ratio * 2.0
    else:
        best_ratio = 0.0

    # 3. Gentle preference for original tracks without dropping remixes/variants
    is_relevant = token_recall > 0.0 or best_ratio >= 0.45
    if is_relevant:
        track_variants = _detect_track_variants(raw_title)
        unrequested_variants = track_variants - query_variants
        requested_hits = track_variants & query_variants
        if not unrequested_variants:
            score += 0.75
            if requested_hits:
                score += 0.25
        else:
            score -= 0.25 * min(len(unrequested_variants), 2)

    # 4. Mild provider popularity tie-breaker
    score += 0.45 / (1.0 + 0.25 * provider_index)
    return score


def _rank_search_tracks(
    tracks: list[dict[str, Any]], query: str
) -> list[dict[str, Any]]:
    """Softly re-rank search candidates by query similarity and original-track preference."""
    if len(tracks) <= 1:
        return list(tracks)

    query_norm = _normalize_search_text(query)
    query_tokens = query_norm.split() if query_norm else []
    if not query_tokens:
        return list(tracks)

    query_variants = _detect_track_variants(query)
    scored: list[tuple[float, int, dict[str, Any]]] = []
    for idx, track in enumerate(tracks):
        track_score = _score_search_track(
            track,
            query_norm=query_norm,
            query_tokens=query_tokens,
            query_variants=query_variants,
            provider_index=idx,
        )
        scored.append((track_score, idx, track))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored]


# --------------------------------------------------------------------- search


def _ytmusic_search_songs_sync(query: str, limit: int) -> list[dict[str, Any]]:
    candidate_limit = min(MAX_SEARCH_RESULTS, max(limit * 2, 25))
    raw_items = _ytmusic_call_sync(
        "search", query, filter="songs", limit=candidate_limit
    )
    if not isinstance(raw_items, list):
        return []

    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        track = _ytmusic_item_to_track(item, allow_missing_duration=False)
        if not track or track["track_id"] in seen_ids:
            continue
        seen_ids.add(track["track_id"])
        results.append(track)
        if len(results) >= candidate_limit:
            break

    return _rank_search_tracks(results, query)[:limit]


async def _deezer_search_tracks(
    query: str, limit: int
) -> list[dict[str, Any]]:
    cleaned = re.sub(r"(?i)\bofficial\s+audio\b|\baudio\b", "", query).strip()
    if not cleaned:
        cleaned = query.strip()
    candidate_limit = min(MAX_SEARCH_RESULTS, max(limit * 2, 25))
    try:
        payload = await _deezer_get_json(
            "https://api.deezer.com/search",
            params={"q": cleaned, "limit": candidate_limit},
            timeout=8.0,
        )
        data = payload.get("data") or []
    except Exception:
        logger.debug("Deezer fallback search failed: %r", cleaned, exc_info=True)
        return []

    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in data:
        if not isinstance(item, Mapping):
            continue
        track = _deezer_item_to_track(item)
        if not track or track["track_id"] in seen_ids:
            continue
        seen_ids.add(track["track_id"])
        results.append(track)
        if len(results) >= candidate_limit:
            break

    return _rank_search_tracks(results, cleaned)[:limit]


def _search_yt_tracks_sync(
    query: str, limit: int, *, pool_size: int | None = None
) -> list[dict[str, Any]]:
    params = {
        **_yt_dlp_base_params(),
        "extract_flat": True,
    }

    is_direct_url = "://" in query
    if is_direct_url:
        extract_target = _validate_public_http_url(query)
        log_target = extract_target
    else:
        search_query = _refine_search_query(query)
        resolved_pool = (
            pool_size
            if pool_size is not None
            else min(MAX_SEARCH_RESULTS, max(SEARCH_POOL_SIZE, limit * 2))
        )
        extract_target = f"ytsearch{resolved_pool}:{search_query}"
        log_target = search_query

    info = _ydl_extract_info(extract_target, params)
    if not info:
        return []

    entries = info.get("entries")
    if entries is None and info.get("id"):
        entries = [info]
    entries = entries or []

    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    skipped = 0
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if not is_direct_url and not _is_music_track(entry):
            skipped += 1
            continue

        track_id = str(entry.get("id") or "").strip()
        if not track_id or track_id in seen_ids:
            skipped += 1
            continue

        seen_ids.add(track_id)
        results.append(
            {
                "track_id": track_id,
                "title": str(entry.get("title") or "Unknown title").strip(),
                "artist": _extract_yt_artist(entry),
                "duration": _coerce_duration(entry.get("duration")),
                "thumbnail": _best_thumbnail(entry),
            }
        )
        if is_direct_url and len(results) >= limit:
            break

    if not is_direct_url:
        results = _rank_search_tracks(results, query)[:limit]

    logger.debug(
        "Search %r -> %r: kept %d, skipped %d of %d",
        query,
        log_target,
        len(results),
        skipped,
        len(entries),
    )
    return results


async def search_tracks(
    query: str, limit: int = 15, *, pool_size: int | None = None
) -> list[dict[str, Any]]:
    """Search for tracks using YT Music API primarily, with yt-dlp and Deezer fallbacks."""
    cleaned_query = " ".join(str(query or "").split())
    if not cleaned_query:
        return []

    try:
        safe_limit = int(limit)
    except (TypeError, ValueError):
        safe_limit = 15
    safe_limit = max(1, min(safe_limit, MAX_SEARCH_RESULTS))

    is_direct_url = "://" in cleaned_query
    if is_direct_url:
        try:
            cleaned_query = _validate_public_http_url(cleaned_query)
        except ValueError as exc:
            raise AudioServiceError(
                f"Недопустимый URL для поиска: {cleaned_query!r}"
            ) from exc

    logger.debug("Searching tracks: query=%r limit=%d", cleaned_query, safe_limit)

    # 1. Fast primary path for text queries: live YouTube Music API
    if not is_direct_url:
        try:
            ytm_results = await asyncio.wait_for(
                _run_in_ytmusic_pool(
                    _ytmusic_search_songs_sync, cleaned_query, safe_limit
                ),
                timeout=YTMUSIC_SEARCH_TIMEOUT_SECONDS,
            )
            if ytm_results:
                return ytm_results
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug(
                "YTMusic search failed or timed out for %r, falling back to yt-dlp",
                cleaned_query,
                exc_info=True,
            )

    # 2. Direct URLs or fallback path: yt-dlp
    yt_error: Exception | None = None
    yt_timed_out = False
    results: list[dict[str, Any]] = []
    try:
        results = await asyncio.wait_for(
            _run_in_ytdlp_background_pool(
                _search_yt_tracks_sync,
                cleaned_query,
                safe_limit,
                pool_size=pool_size,
            ),
            timeout=SEARCH_TIMEOUT_SECONDS,
        )
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError as exc:
        yt_error = exc
        yt_timed_out = True
        logger.warning(
            "yt-dlp search timed out for %r, trying Deezer fallback",
            cleaned_query,
        )
    except Exception as exc:
        yt_error = exc
        logger.debug(
            "yt-dlp search failed for %r, trying Deezer fallback",
            cleaned_query,
            exc_info=True,
        )

    if results:
        return results

    # 3. Last fallback for text queries: Deezer API
    if not is_direct_url:
        deezer_results = await _deezer_search_tracks(cleaned_query, safe_limit)
        if deezer_results:
            return deezer_results

    if yt_error is not None:
        if yt_timed_out:
            raise AudioServiceError(
                f"Поиск занял слишком много времени и был прерван: "
                f"{cleaned_query!r}"
            ) from yt_error
        raise AudioServiceError(
            f"Не удалось выполнить поиск: {cleaned_query!r}"
        ) from yt_error

    return []


# ------------------------------------------------------------------ trending


def _trending_snapshot_path() -> Path:
    return _audio_cache_dir() / TRENDING_SNAPSHOT_FILENAME


def _save_trending_snapshot_sync(tracks: list[dict[str, Any]]) -> None:
    if not tracks:
        return
    target = _trending_snapshot_path()
    tmp_path = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        payload = json.dumps(tracks, ensure_ascii=False)
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, target)
    except OSError:
        logger.debug(
            "Не удалось сохранить снимок трендов в %s", target, exc_info=True
        )
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _load_trending_snapshot_sync() -> list[dict[str, Any]]:
    target = _trending_snapshot_path()
    if not target.is_file():
        return []
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.debug(
            "Не удалось прочитать снимок трендов из %s", target, exc_info=True
        )
        return []

    if not isinstance(raw, list):
        return []

    tracks: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        track_id = str(item.get("track_id") or "").strip()
        title = str(item.get("title") or "").strip()
        if not track_id or not title:
            continue
        tracks.append(
            {
                "track_id": track_id,
                "title": title,
                "artist": str(item.get("artist") or "").strip(),
                "duration": _coerce_duration(item.get("duration")),
                "thumbnail": _normalize_thumbnail_url(
                    str(item.get("thumbnail") or "").strip()
                ),
            }
        )
    return tracks


def _extract_chart_section_items(section: Any) -> list[Mapping[str, Any]]:
    if isinstance(section, list):
        return [x for x in section if isinstance(x, Mapping)]
    if isinstance(section, Mapping):
        items = section.get("items")
        if isinstance(items, list):
            return [x for x in items if isinstance(x, Mapping)]
    return []


def _fetch_ytmusic_charts_sync(limit: int) -> list[dict[str, Any]]:
    primary_country = _get_ytmusic_chart_country()
    countries: list[str] = [primary_country]
    if primary_country != YTMUSIC_CHART_FALLBACK_COUNTRY:
        countries.append(YTMUSIC_CHART_FALLBACK_COUNTRY)

    tracks: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    chart_playlist_ids: list[str] = []

    def _collect_items(raw_items: Iterable[Mapping[str, Any]]) -> bool:
        for item in raw_items:
            if item.get("videoId"):
                track = _ytmusic_item_to_track(
                    item,
                    min_seconds=TRENDING_MIN_TRACK_SECONDS,
                    max_seconds=TRENDING_MAX_TRACK_SECONDS,
                    allow_missing_duration=True,
                )
                if not track or track["track_id"] in seen_ids:
                    continue
                seen_ids.add(track["track_id"])
                tracks.append(track)
                if len(tracks) >= limit:
                    return True
            else:
                pid = str(item.get("playlistId") or "").strip()
                if pid and pid not in chart_playlist_ids:
                    chart_playlist_ids.append(pid)
        return False

    for country in countries:
        try:
            charts = _ytmusic_call_sync("get_charts", country=country)
        except Exception:
            logger.debug(
                "YTMusic get_charts(country=%r) завершился с ошибкой",
                country,
                exc_info=True,
            )
            continue

        if not isinstance(charts, Mapping):
            continue

        for section_key in (
            "songs",
            "trending",
            "videos",
            "daily",
            "weekly",
            "genres",
        ):
            raw_items = _extract_chart_section_items(charts.get(section_key))
            if _collect_items(raw_items):
                return tracks

        if len(tracks) >= limit:
            break

    # ytmusicapi >= 1.9 returns chart playlists (playlistId) instead of raw tracks
    for pid in chart_playlist_ids[:3]:
        if len(tracks) >= limit:
            break
        try:
            pl = _ytmusic_call_sync(
                "get_playlist", pid, limit=max(limit * 2, 40)
            )
        except Exception:
            logger.debug(
                "YTMusic get_playlist(chart=%r) завершился с ошибкой",
                pid,
                exc_info=True,
            )
            continue
        if isinstance(pl, Mapping):
            pl_tracks = pl.get("tracks")
            if isinstance(pl_tracks, list) and _collect_items(
                x for x in pl_tracks if isinstance(x, Mapping)
            ):
                return tracks

    if len(tracks) < limit:
        try:
            explore = _ytmusic_call_sync("get_explore")
        except Exception:
            logger.debug(
                "YTMusic get_explore() завершился с ошибкой", exc_info=True
            )
            explore = None
        if isinstance(explore, Mapping):
            for section_key in ("top_songs", "trending"):
                raw_items = _extract_chart_section_items(
                    explore.get(section_key)
                )
                if _collect_items(raw_items):
                    return tracks

    return tracks


async def _fetch_deezer_chart_tracks(limit: int) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    try:
        payload = await _deezer_get_json(
            "https://api.deezer.com/chart",
            params={"limit": max(limit * 2, 40)},
            timeout=TRENDING_DEEZER_CHART_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.debug("Deezer live chart fetch failed", exc_info=True)
        return []

    tracks_section = payload.get("tracks")
    raw_items: Any = (
        tracks_section.get("data")
        if isinstance(tracks_section, Mapping)
        else payload.get("data")
    )
    if not isinstance(raw_items, list):
        return []

    results: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        track = _deezer_item_to_track(
            item,
            min_seconds=TRENDING_MIN_TRACK_SECONDS,
            max_seconds=TRENDING_MAX_TRACK_SECONDS,
        )
        if track:
            results.append(track)
            if len(results) >= limit:
                break
    return results


def _normalized_artist_title_key(track: Mapping[str, Any]) -> tuple[str, str]:
    parsed = _parse_favorite_item(track)
    artist_norm = _normalize_song_title(parsed["artist"] or track.get("artist"))
    title_norm = _normalize_song_title(parsed["title"] or track.get("title"))
    return artist_norm, title_norm


def _merge_by_track_id(
    tracks: list[dict[str, Any]], extra: list[dict[str, Any]], limit: int
) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()
    artist_counts: dict[str, int] = {}
    merged: list[dict[str, Any]] = []

    for track in [*tracks, *extra]:
        if not isinstance(track, Mapping):
            continue
        track_id = str(track.get("track_id") or "").strip()
        if not track_id or track_id in seen_ids:
            continue

        pair = _normalized_artist_title_key(track)
        if pair[1] and pair in seen_pairs:
            continue

        parsed_artist = _parse_favorite_item(track)["artist"]
        artist_key = (
            (parsed_artist or str(track.get("artist") or "")).strip().lower()
        )
        if artist_key and artist_counts.get(artist_key, 0) >= 2:
            continue

        seen_ids.add(track_id)
        if pair[1]:
            seen_pairs.add(pair)
        if artist_key:
            artist_counts[artist_key] = artist_counts.get(artist_key, 0) + 1
        merged.append(
            {
                "track_id": track_id,
                "title": str(track.get("title") or "").strip(),
                "artist": str(track.get("artist") or "").strip(),
                "duration": _coerce_duration(track.get("duration")),
                "thumbnail": _normalize_thumbnail_url(
                    str(track.get("thumbnail") or "").strip()
                ),
            }
        )
        if len(merged) >= limit:
            break

    return merged


async def _refresh_trending_cache(limit: int) -> list[dict[str, Any]]:
    """Fetch live trending tracks from YT Music charts + Deezer chart with disk snapshot fallback."""
    fetch_limit = min(MAX_SEARCH_RESULTS, max(limit, TRENDING_CACHE_POOL_SIZE))
    tracks: list[dict[str, Any]] = []

    # 1. Primary live charts: YouTube Music
    try:
        ytm_tracks = await asyncio.wait_for(
            _run_in_ytmusic_pool(_fetch_ytmusic_charts_sync, fetch_limit),
            timeout=TRENDING_CHART_TIMEOUT_SECONDS,
        )
        tracks = _merge_by_track_id(tracks, ytm_tracks, fetch_limit)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug(
            "YTMusic charts failed or timed out, trying Deezer live chart",
            exc_info=True,
        )

    # 2. Supplement / fallback: dynamic Deezer chart
    if len(tracks) < fetch_limit:
        try:
            deezer_tracks = await asyncio.wait_for(
                _fetch_deezer_chart_tracks(fetch_limit),
                timeout=TRENDING_DEEZER_CHART_TIMEOUT_SECONDS,
            )
            tracks = _merge_by_track_id(tracks, deezer_tracks, fetch_limit)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Deezer live chart stage failed", exc_info=True)

    # 3. Persist successful live snapshot, or load last successful snapshot on outage
    if tracks:
        try:
            await _run_in_io_pool(_save_trending_snapshot_sync, tracks)
        except Exception:
            logger.debug("Не удалось асинхронно сохранить снимок трендов", exc_info=True)
    else:
        logger.warning(
            "Живые источники трендов недоступны; загружаю сохранённый снимок с диска"
        )
        try:
            snapshot_tracks = await _run_in_io_pool(_load_trending_snapshot_sync)
            tracks = _merge_by_track_id([], snapshot_tracks, fetch_limit)
        except Exception:
            logger.debug("Не удалось загрузить снимок трендов", exc_info=True)

    if not tracks:
        logger.warning("Trending sources did not return any tracks")
        async with _get_trending_cache_lock():
            TRENDING_CACHE["empty_at"] = time.monotonic()
        return []

    async with _get_trending_cache_lock():
        TRENDING_CACHE["tracks"] = list(tracks)
        TRENDING_CACHE["updated_at"] = time.monotonic()
        TRENDING_CACHE["empty_at"] = 0.0
        TRENDING_CACHE["target_limit"] = fetch_limit
    logger.info("Trending cache updated: %d tracks", len(tracks))
    return tracks


def _on_trending_refresh_done(
    done_task: asyncio.Task[list[dict[str, Any]]]
) -> None:
    if done_task.cancelled():
        return
    exc = done_task.exception()
    if exc is not None:
        logger.exception(
            "Фоновое обновление кэша трендов завершилось с ошибкой",
            exc_info=exc,
        )


def _start_trending_refresh_locked(
    limit: int,
) -> asyncio.Task[list[dict[str, Any]]]:
    fetch_limit = min(MAX_SEARCH_RESULTS, max(limit, TRENDING_CACHE_POOL_SIZE))
    task = asyncio.create_task(
        _refresh_trending_cache(fetch_limit), name="trending-refresh"
    )
    task.add_done_callback(_on_trending_refresh_done)
    global TRENDING_REFRESH_TASK
    TRENDING_REFRESH_TASK = task
    return task


def _rotate_cached_tracks(tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(tracks) < 2:
        return list(tracks)
    bucket = int(time.time() // TRENDING_ROTATE_INTERVAL_SECONDS)
    rotated = list(tracks)
    random.Random(bucket).shuffle(rotated)
    return rotated


async def get_trending_tracks(limit: int = 20) -> list[dict[str, Any]]:
    """Return the trending list using stale-while-revalidate."""
    try:
        safe_limit = int(limit)
    except (TypeError, ValueError):
        safe_limit = 20

    safe_limit = max(1, min(safe_limit, MAX_SEARCH_RESULTS))
    fetch_limit = min(
        MAX_SEARCH_RESULTS, max(safe_limit, TRENDING_CACHE_POOL_SIZE)
    )
    global TRENDING_REFRESH_TASK
    loop = asyncio.get_running_loop()

    async with _get_trending_cache_lock():
        cached = list(TRENDING_CACHE["tracks"])
        cache_age = time.monotonic() - TRENDING_CACHE["updated_at"]
        cached_target = int(TRENDING_CACHE.get("target_limit") or 0)

        task = TRENDING_REFRESH_TASK
        if not _is_task_active_on_loop(task, loop):
            if task is not None and not task.done():
                _cancel_task_safely(task, loop)
            TRENDING_REFRESH_TASK = None
            task = None

        if task is None:
            empty_age = time.monotonic() - TRENDING_CACHE["empty_at"]
            recently_empty = (
                TRENDING_CACHE["empty_at"] > 0
                and empty_age < TRENDING_EMPTY_RETRY_COOLDOWN_SECONDS
            )
            cache_sufficient = (
                bool(cached)
                and cache_age <= TRENDING_CACHE_TTL_SECONDS
                and (len(cached) >= safe_limit or cached_target >= fetch_limit)
            )
            if cache_sufficient or recently_empty:
                return _rotate_cached_tracks(cached)[:safe_limit]
            task = _start_trending_refresh_locked(fetch_limit)

    if cached:
        return _rotate_cached_tracks(cached)[:safe_limit]

    try:
        tracks = await asyncio.wait_for(
            asyncio.shield(task), timeout=TRENDING_COLD_WAIT_SECONDS
        )
    except asyncio.CancelledError:
        if task.cancelled():
            return cached[:safe_limit]
        raise
    except asyncio.TimeoutError:
        logger.warning(
            "Cold trending refresh did not finish in %.0fs; "
            "it continues in the background",
            TRENDING_COLD_WAIT_SECONDS,
        )
        return cached[:safe_limit]
    except Exception:
        logger.exception("Trending refresh task failed unexpectedly")
        return cached[:safe_limit]

    return list(tracks)[:safe_limit]


# ---------------------------------------------------------------------- wave

WAVE_MIN_TRACK_SECONDS = 60
WAVE_MAX_TRACK_SECONDS = 480
WAVE_MAX_TRACKS_PER_ARTIST = 2
WAVE_TOTAL_TIMEOUT_SECONDS = 45.0
WAVE_CALL_TIMEOUT_SECONDS = 12.0
WAVE_CONCURRENCY_LIMIT = 4

TASTE_QUERY_SUFFIXES = ("official audio", "track", "популярные треки")

_DUPLICATE_SUBSTRING_MIN_LEN = 12
_DUPLICATE_LENGTH_RATIO_MIN = 0.6

_SUPPORTED_WAVE_MOODS = frozenset({"calm", "energetic", "aggressive", "sad"})

# Keywords used to dynamically map wave moods to live YT Music mood/genre categories
# and Deezer live radio stations.
_MOOD_CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "calm": (
        "chill",
        "focus",
        "sleep",
        "relax",
        "ambient",
        "lo-fi",
        "lofi",
        "acoustic",
        "classical",
        "piano",
        "jazz",
        "feel good",
        "спокой",
        "чилл",
        "фокус",
        "концентр",
        "сон",
        "для сна",
        "расслаб",
        "отдых",
        "медитац",
        "акуст",
        "классик",
        "джаз",
    ),
    "energetic": (
        "energy",
        "energ",
        "party",
        "workout",
        "dance",
        "electronic",
        "feel good",
        "pop",
        "funk",
        "disco",
        "hits",
        "энерг",
        "бодр",
        "вечерин",
        "трениров",
        "фитнес",
        "танц",
        "электрон",
        "поп",
        "хиты",
        "диско",
    ),
    "aggressive": (
        "metal",
        "hard rock",
        "punk",
        "rock",
        "hip-hop",
        "hip hop",
        "rap",
        "workout",
        "phonk",
        "trap",
        "electronic",
        "метал",
        "рок",
        "панк",
        "хип-хоп",
        "рэп",
        "фонк",
        "трэп",
        "трениров",
    ),
    "sad": (
        "sad",
        "melanchol",
        "indie",
        "alternative",
        "blues",
        "soul",
        "romance",
        "r&b",
        "folk",
        "груст",
        "меланхол",
        "романт",
        "инди",
        "альтернатив",
        "блюз",
        "соул",
        "фолк",
    ),
}

_mood_categories_cache: _TTLLRUCache[str, list[dict[str, str]]] = _TTLLRUCache(
    maxsize=16, ttl=YTMUSIC_MOOD_CATEGORIES_TTL_SECONDS
)

_AGGREGATOR_ARTIST_RE = re.compile(
    r"\b(?:various\s+artists?|music|records?|recordings?|official|audio|"
    r"lyrics?|channel|tv|media|mix(?:es)?|radio|playlist|hits?|tracks?|"
    r"музыка|хиты|треки|сборник|канал)\b",
    re.IGNORECASE,
)

_EDITION_SUFFIX_RE = re.compile(
    r"^(?:remaster(?:ed)?|remix|acoustic|live|slowed|sped\s+up|nightcore|"
    r"radio\s+(?:edit|mix)|original\s+mix|club\s+mix|extended\s+(?:mix|version)|"
    r"instrumental|karaoke|demo|version|edit|explicit|clean|bonus\s+track|"
    r"deluxe|mono|stereo|unplugged|feat\.?|ft\.?|prod\.?)\b",
    re.IGNORECASE,
)


def _clean_favorite_text(value: Any) -> str:
    text = re.sub(r"[\u200b-\u200f\uFEFF]", "", str(value or ""))
    text = re.sub(
        r"(?i)\s*-\s*Topic\b|\bVEVO\b|\bOfficial\s+(?:Audio|Video|Music\s+Video)\b|\bLyrics?\b|\bLyric\s+Video\b",
        "",
        text,
    )
    text = re.sub(r"\([^)]*\)|\[[^\]]*\]", "", text)
    return " ".join(re.sub(r"\*+", " ", text).split()).strip(" -–—")


def _looks_like_aggregator_artist(artist: str) -> bool:
    if not artist:
        return True
    if _AGGREGATOR_ARTIST_RE.search(artist):
        return True
    return False


def _parse_favorite_item(fav: Mapping[str, Any]) -> dict[str, Any]:
    raw_title = str(fav.get("title") or "")
    raw_artist = str(fav.get("artist") or "")
    title = _clean_favorite_text(raw_title)
    artist = _clean_favorite_text(raw_artist)

    real_artist = artist
    clean_title = title

    if _looks_like_aggregator_artist(artist):
        parts = re.split(r"\s+[-–—]\s+", title, maxsplit=1)
        if len(parts) == 2:
            left = " ".join(parts[0].split())
            right = " ".join(parts[1].split())
            if left and right and not _EDITION_SUFFIX_RE.search(right):
                real_artist = left
                clean_title = right

    return {
        "artist": real_artist,
        "title": clean_title,
    }


def _normalize_song_title(title: Any) -> str:
    cleaned = _clean_favorite_text(title).lower().replace("ё", "е")
    return "".join(re.findall(r"[\w\d]", cleaned, flags=re.UNICODE))


def _tokenize_music_text(text: Any) -> set[str]:
    cleaned = _clean_favorite_text(text).lower().replace("ё", "е")
    tokens = re.findall(r"[\w\d]+", cleaned, flags=re.UNICODE)
    return {t for t in tokens if len(t) >= 2 or t.isdigit()}


def build_taste_profile(
    favorites: list[dict[str, Any]] | None,
    max_artists: int = 8,
    sample_size: int | None = None,
) -> list[str]:
    """Build ranked artist search queries from favorites (kept for backward compatibility)."""
    counts: dict[str, dict[str, int]] = {}
    order: dict[str, str] = {}

    for favorite in favorites or []:
        if not isinstance(favorite, Mapping):
            continue
        parsed = _parse_favorite_item(favorite)
        artist = " ".join((parsed["artist"] or parsed["title"]).split())
        if not artist or len(artist) > 80:
            continue
        key = artist.lower()
        bucket = counts.get(key)
        if bucket is None:
            counts[key] = {"count": 1, "length": len(artist)}
            order[key] = artist
        else:
            bucket["count"] = bucket["count"] + 1

    ranked = sorted(
        counts.items(), key=lambda item: (-item[1]["count"], item[1]["length"])
    )
    ranked = ranked[:max_artists]
    artist_names = [order[key] for key, _ in ranked]

    if sample_size is not None and len(artist_names) > sample_size:
        artist_names = random.sample(list(artist_names), sample_size)

    profile: list[str] = []
    for index, artist in enumerate(artist_names):
        suffix = (
            TASTE_QUERY_SUFFIXES[index % len(TASTE_QUERY_SUFFIXES)]
            if sample_size is not None
            else "official audio"
        )
        profile.append(f"{artist} {suffix}")

    if sample_size is not None:
        random.shuffle(profile)
    return profile


def _is_wave_track(
    track: Mapping[str, Any], *, allow_unknown_duration: bool = False
) -> bool:
    title = str(track.get("title") or "").strip()
    if not title or TITLE_EXCLUDE_RE.search(title):
        return False
    duration = _coerce_duration(track.get("duration"))
    if duration <= 0:
        return allow_unknown_duration
    return WAVE_MIN_TRACK_SECONDS <= duration <= WAVE_MAX_TRACK_SECONDS


def _song_title_key(track: Mapping[str, Any]) -> str:
    parsed_title = _parse_favorite_item(track)["title"]
    return _normalize_song_title(parsed_title) or _normalize_song_title(
        track.get("title")
    )


def _is_duplicate_title(key: str, seen_titles: set[str]) -> bool:
    if not key:
        return False
    if key in seen_titles:
        return True
    key_len = len(key)
    if key_len < _DUPLICATE_SUBSTRING_MIN_LEN:
        return False
    for existing in seen_titles:
        existing_len = len(existing)
        if existing_len < _DUPLICATE_SUBSTRING_MIN_LEN:
            continue
        shorter = min(key_len, existing_len)
        longer = max(key_len, existing_len)
        if shorter / longer < _DUPLICATE_LENGTH_RATIO_MIN:
            continue
        if key in existing or existing in key:
            return True
    return False


class _WaveCollector:
    """Collects wave tracks across multiple batches while preserving dedup and artist caps."""

    __slots__ = (
        "limit",
        "seen_ids",
        "seen_titles",
        "artist_counts",
        "tracks",
    )

    def __init__(
        self,
        limit: int,
        *,
        favorite_ids: set[str] | None = None,
        favorite_titles: set[str] | None = None,
    ) -> None:
        self.limit = max(0, limit)
        self.seen_ids: set[str] = set(favorite_ids or ())
        self.seen_titles: set[str] = set(favorite_titles or ())
        self.artist_counts: dict[str, int] = {}
        self.tracks: list[dict[str, Any]] = []

    @property
    def is_full(self) -> bool:
        return len(self.tracks) >= self.limit

    @property
    def remaining(self) -> int:
        return max(0, self.limit - len(self.tracks))

    def add_batch(
        self,
        candidates: Iterable[Any],
        *,
        allow_unknown_duration: bool = False,
    ) -> int:
        added = 0
        if self.is_full:
            return 0
        for track in candidates:
            if not isinstance(track, Mapping):
                continue
            track_id = str(track.get("track_id") or "").strip()
            if not track_id or track_id in self.seen_ids:
                continue
            key = _song_title_key(track)
            if _is_duplicate_title(key, self.seen_titles):
                continue
            if not _is_wave_track(
                track, allow_unknown_duration=allow_unknown_duration
            ):
                continue
            parsed_artist = _parse_favorite_item(track)["artist"]
            artist_key = (
                (parsed_artist or str(track.get("artist") or "")).strip().lower()
            )
            if (
                artist_key
                and self.artist_counts.get(artist_key, 0)
                >= WAVE_MAX_TRACKS_PER_ARTIST
            ):
                continue
            if artist_key:
                self.artist_counts[artist_key] = (
                    self.artist_counts.get(artist_key, 0) + 1
                )
            self.seen_ids.add(track_id)
            if key:
                self.seen_titles.add(key)
            self.tracks.append(
                {
                    "track_id": track_id,
                    "title": str(track.get("title") or "").strip(),
                    "artist": str(track.get("artist") or "").strip(),
                    "duration": _coerce_duration(track.get("duration")),
                    "thumbnail": _normalize_thumbnail_url(
                        str(track.get("thumbnail") or "").strip()
                    ),
                }
            )
            added += 1
            if self.is_full:
                break
        return added


def _get_mood_categories_sync(
    location: str | None = None,
) -> list[dict[str, str]]:
    loc = _normalize_ytmusic_location(location)
    language = _get_ytmusic_language()
    cache_key = f"{language}:{loc}" if loc else language
    cached = _mood_categories_cache.get(cache_key)
    if cached is not None:
        return list(cached)

    call_kwargs: dict[str, Any] = {}
    if loc:
        call_kwargs["location"] = loc
    raw = _ytmusic_call_sync("get_mood_categories", **call_kwargs)
    if not isinstance(raw, Mapping):
        return []

    flattened: list[dict[str, str]] = []
    seen_params: set[str] = set()
    for section_items in raw.values():
        if not isinstance(section_items, list):
            continue
        for entry in section_items:
            if not isinstance(entry, Mapping):
                continue
            title = str(entry.get("title") or "").strip()
            params = str(entry.get("params") or "").strip()
            if not title or not params or params in seen_params:
                continue
            seen_params.add(params)
            flattened.append({"title": title, "params": params})

    if flattened:
        _mood_categories_cache.set(cache_key, flattened)
    return list(flattened)


def _keyword_matches_category_title(keyword: str, title_lower: str) -> bool:
    if len(keyword) <= 3:
        return bool(
            re.search(
                rf"(?<!\w){re.escape(keyword)}(?!\w)",
                title_lower,
                flags=re.UNICODE,
            )
        )
    return keyword in title_lower


def _match_mood_categories(
    categories: list[dict[str, str]],
    vibe: str,
    *,
    allow_random_fallback: bool = True,
) -> list[dict[str, str]]:
    keywords = _MOOD_CATEGORY_KEYWORDS.get(vibe) or ()
    scored: list[tuple[int, float, dict[str, str]]] = []

    for cat in categories:
        title_lower = str(cat.get("title") or "").lower().replace("ё", "е")
        if not title_lower:
            continue
        best_rank: int | None = None
        for idx, kw in enumerate(keywords):
            if _keyword_matches_category_title(kw, title_lower):
                best_rank = idx
                break
        if best_rank is not None:
            scored.append((best_rank, random.random(), cat))

    scored.sort(key=lambda item: (item[0], item[1]))
    matched = [item[2] for item in scored]
    if matched:
        return matched
    if allow_random_fallback and categories:
        shuffled = list(categories)
        random.shuffle(shuffled)
        return shuffled[:3]
    return []


def _fetch_ytmusic_mood_playlists_sync(
    params: str, location: str | None = None
) -> list[str]:
    call_kwargs: dict[str, Any] = {}
    loc = _normalize_ytmusic_location(location)
    if loc:
        call_kwargs["location"] = loc
    raw = _ytmusic_call_sync("get_mood_playlists", params, **call_kwargs)
    if not isinstance(raw, list):
        return []
    playlist_ids: list[str] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        pid = str(item.get("playlistId") or "").strip()
        if pid and pid not in playlist_ids:
            playlist_ids.append(pid)
    random.shuffle(playlist_ids)
    return playlist_ids


def _parse_ytmusic_playlist_tracks(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return []
    raw_tracks = payload.get("tracks")
    if not isinstance(raw_tracks, list):
        return []

    tracks: list[dict[str, Any]] = []
    for item in raw_tracks:
        if not isinstance(item, Mapping):
            continue
        track = _ytmusic_item_to_track(
            item,
            min_seconds=WAVE_MIN_TRACK_SECONDS,
            max_seconds=WAVE_MAX_TRACK_SECONDS,
            allow_missing_duration=True,
        )
        if track:
            tracks.append(track)
    random.shuffle(tracks)
    return tracks


def _fetch_ytmusic_playlist_tracks_sync(
    playlist_id: str, limit: int = 40, location: str | None = None
) -> list[dict[str, Any]]:
    loc = _normalize_ytmusic_location(location)
    if loc:
        payload = _ytmusic_call_sync(
            "get_playlist", playlist_id, limit=limit, location=loc
        )
        return _parse_ytmusic_playlist_tracks(payload)

    for region in _get_wave_regions():
        if _is_shutting_down():
            break
        try:
            payload = _ytmusic_call_sync(
                "get_playlist", playlist_id, limit=limit, location=region
            )
        except Exception:
            logger.debug(
                "YTMusic get_playlist(%r, location=%r) failed",
                playlist_id,
                region,
                exc_info=True,
            )
            continue
        tracks = _parse_ytmusic_playlist_tracks(payload)
        if tracks:
            return tracks
    return []


async def _fetch_deezer_mood_radio_tracks(
    vibe: str, limit: int, timeout: float
) -> list[dict[str, Any]]:
    if limit <= 0 or timeout <= 0 or _is_shutting_down():
        return []
    deadline = time.monotonic() + timeout
    try:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return []
        payload = await asyncio.wait_for(
            _deezer_get_json(
                "https://api.deezer.com/radio",
                timeout=min(8.0, rem),
            ),
            timeout=min(10.0, rem),
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("Deezer radio list fetch failed", exc_info=True)
        return []

    stations = payload.get("data")
    if not isinstance(stations, list) or not stations:
        return []

    keywords = _MOOD_CATEGORY_KEYWORDS.get(vibe) or ()
    matched_ids: list[tuple[int, float, int]] = []
    fallback_ids: list[int] = []

    for station in stations:
        if not isinstance(station, Mapping):
            continue
        raw_id = station.get("id")
        try:
            radio_id = int(raw_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        fallback_ids.append(radio_id)
        title_lower = str(station.get("title") or "").lower().replace("ё", "е")
        for idx, kw in enumerate(keywords):
            if _keyword_matches_category_title(kw, title_lower):
                matched_ids.append((idx, random.random(), radio_id))
                break

    matched_ids.sort(key=lambda item: (item[0], item[1]))
    chosen_ids = [item[2] for item in matched_ids[:4]]
    if not chosen_ids and fallback_ids:
        random.shuffle(fallback_ids)
        chosen_ids = fallback_ids[:3]

    async def _fetch_station(radio_id: int) -> list[dict[str, Any]]:
        rem = deadline - time.monotonic()
        if rem <= 0 or _is_shutting_down():
            return []
        try:
            res = await _deezer_get_json(
                f"https://api.deezer.com/radio/{radio_id}/tracks",
                params={"limit": max(limit * 2, 30)},
                timeout=min(8.0, rem),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            return []
        data = res.get("data")
        if not isinstance(data, list):
            return []
        out: list[dict[str, Any]] = []
        for item in data:
            if not isinstance(item, Mapping):
                continue
            track = _deezer_item_to_track(
                item,
                min_seconds=WAVE_MIN_TRACK_SECONDS,
                max_seconds=WAVE_MAX_TRACK_SECONDS,
            )
            if track:
                out.append(track)
        return out

    rem = deadline - time.monotonic()
    if rem <= 0 or _is_shutting_down():
        return []
    try:
        batches = await asyncio.wait_for(
            asyncio.gather(
                *(_fetch_station(rid) for rid in chosen_ids),
                return_exceptions=True,
            ),
            timeout=rem,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        return []

    tracks: list[dict[str, Any]] = []
    for batch in batches:
        if isinstance(batch, asyncio.CancelledError):
            raise batch
        if isinstance(batch, list):
            tracks.extend(batch)
    random.shuffle(tracks)
    return tracks


async def _collect_ytmusic_mood_tracks_for_region(
    region: str,
    matched_cats: list[dict[str, str]],
    collector: _WaveCollector,
    seen_playlist_ids: set[str],
    remaining_budget: Callable[[], float],
) -> None:
    playlist_ids: list[str] = []

    for cat in matched_cats[:4]:
        rem = remaining_budget()
        if rem <= 2.0 or len(playlist_ids) >= 8 or _is_shutting_down():
            break
        try:
            pids = await asyncio.wait_for(
                _run_in_ytmusic_pool(
                    _fetch_ytmusic_mood_playlists_sync,
                    cat["params"],
                    region,
                ),
                timeout=min(WAVE_CALL_TIMEOUT_SECONDS, rem),
            )
            for pid in pids:
                if pid not in seen_playlist_ids and pid not in playlist_ids:
                    playlist_ids.append(pid)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug(
                "Не удалось получить плейлисты настроения %r (region=%s)",
                cat.get("title"),
                region,
                exc_info=True,
            )

    if not playlist_ids or _is_shutting_down():
        return

    random.shuffle(playlist_ids)
    sem = asyncio.Semaphore(WAVE_CONCURRENCY_LIMIT)

    async def _load_playlist(pid: str) -> list[dict[str, Any]]:
        async with sem:
            rem = remaining_budget()
            if rem <= 0 or _is_shutting_down():
                return []
            return await asyncio.wait_for(
                _run_in_ytmusic_pool(
                    _fetch_ytmusic_playlist_tracks_sync, pid, 40, region
                ),
                timeout=min(WAVE_CALL_TIMEOUT_SECONDS, rem),
            )

    for start in range(0, min(len(playlist_ids), 8), 3):
        if (
            collector.is_full
            or _is_shutting_down()
            or remaining_budget() <= 2.0
        ):
            break
        chunk = playlist_ids[start : start + 3]
        seen_playlist_ids.update(chunk)
        batches = await asyncio.gather(
            *(_load_playlist(pid) for pid in chunk),
            return_exceptions=True,
        )
        for batch in batches:
            if isinstance(batch, asyncio.CancelledError):
                raise batch
            if isinstance(batch, list):
                collector.add_batch(batch, allow_unknown_duration=True)
                if collector.is_full:
                    break


async def get_wave_by_mood(vibe: str, limit: int = 15) -> list[dict[str, Any]]:
    """Build a mood wave dynamically from YT Music mood playlists (RU -> BY -> US) with Deezer radio fallback."""
    cleaned_vibe = str(vibe or "").strip().lower()
    if cleaned_vibe not in _SUPPORTED_WAVE_MOODS:
        raise AudioServiceError(f"Неизвестный вайб волны: {vibe!r}")

    if _is_shutting_down():
        raise AudioServiceError("Сервис аудио завершает работу")

    try:
        safe_limit = int(limit)
    except (TypeError, ValueError):
        safe_limit = 15
    safe_limit = max(1, min(safe_limit, MAX_SEARCH_RESULTS))

    deadline = time.monotonic() + WAVE_TOTAL_TIMEOUT_SECONDS

    def _remaining_budget() -> float:
        return deadline - time.monotonic()

    collector = _WaveCollector(safe_limit)
    regions = _get_wave_regions()
    seen_playlist_ids: set[str] = set()
    matched_any_region = False
    unmatched_regions: list[tuple[str, list[dict[str, str]]]] = []

    # 1. Primary source: live YT Music mood categories -> playlists -> tracks (RU -> BY -> US)
    for region in regions:
        rem = _remaining_budget()
        if collector.is_full or _is_shutting_down() or rem <= 2.0:
            break
        try:
            categories = await asyncio.wait_for(
                _run_in_ytmusic_pool(_get_mood_categories_sync, region),
                timeout=min(WAVE_CALL_TIMEOUT_SECONDS, rem),
            )
            matched_cats = _match_mood_categories(
                categories, cleaned_vibe, allow_random_fallback=False
            )
            if not matched_cats:
                if categories:
                    unmatched_regions.append((region, categories))
                continue
            matched_any_region = True
            await _collect_ytmusic_mood_tracks_for_region(
                region,
                matched_cats,
                collector,
                seen_playlist_ids,
                _remaining_budget,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug(
                "YTMusic mood wave %r failed for region %s, trying next region",
                cleaned_vibe,
                region,
                exc_info=True,
            )

    # 2. Fallback / top-up: live Deezer radio stations
    rem = _remaining_budget()
    if not collector.is_full and not _is_shutting_down() and rem > 1.5:
        try:
            deezer_tracks = await asyncio.wait_for(
                _fetch_deezer_mood_radio_tracks(
                    cleaned_vibe,
                    collector.remaining + 10,
                    timeout=rem,
                ),
                timeout=rem,
            )
            collector.add_batch(deezer_tracks)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug(
                "Deezer mood radio fallback failed for %r",
                cleaned_vibe,
                exc_info=True,
            )

    # 3. Last-resort random category fallback only when no region had any vibe match
    # and neither matched YTMusic categories nor Deezer produced tracks.
    if (
        not matched_any_region
        and not collector.tracks
        and unmatched_regions
        and not _is_shutting_down()
        and _remaining_budget() > 2.0
    ):
        for region, categories in unmatched_regions:
            if (
                collector.is_full
                or _is_shutting_down()
                or _remaining_budget() <= 2.0
            ):
                break
            fallback_cats = _match_mood_categories(
                categories, cleaned_vibe, allow_random_fallback=True
            )
            if not fallback_cats:
                continue
            try:
                await _collect_ytmusic_mood_tracks_for_region(
                    region,
                    fallback_cats,
                    collector,
                    seen_playlist_ids,
                    _remaining_budget,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug(
                    "YTMusic random category fallback failed for %r (region=%s)",
                    cleaned_vibe,
                    region,
                    exc_info=True,
                )

    if not collector.tracks:
        raise AudioServiceError(
            f"Не удалось собрать волну для вайба {cleaned_vibe!r}"
        )

    tracks = list(collector.tracks)
    random.shuffle(tracks)
    return tracks


def _fetch_ytmusic_watch_radio_sync(
    video_id: str, limit: int = 25, location: str | None = None
) -> tuple[list[dict[str, Any]], str | None]:
    explicit_loc = _normalize_ytmusic_location(location)
    regions = (explicit_loc,) if explicit_loc else _get_wave_regions()

    for region in regions:
        if _is_shutting_down():
            break
        try:
            payload = _ytmusic_call_sync(
                "get_watch_playlist",
                videoId=video_id,
                radio=True,
                limit=limit,
                location=region,
            )
        except Exception:
            logger.debug(
                "YTMusic get_watch_playlist(%r, location=%r) failed",
                video_id,
                region,
                exc_info=True,
            )
            continue
        if not isinstance(payload, Mapping):
            continue

        raw_tracks = payload.get("tracks")
        tracks: list[dict[str, Any]] = []
        if isinstance(raw_tracks, list):
            for item in raw_tracks:
                if not isinstance(item, Mapping):
                    continue
                track = _ytmusic_item_to_track(
                    item,
                    min_seconds=WAVE_MIN_TRACK_SECONDS,
                    max_seconds=WAVE_MAX_TRACK_SECONDS,
                    allow_missing_duration=True,
                )
                if track and track["track_id"] != video_id:
                    tracks.append(track)

        related_browse_id = payload.get("related")
        related_str = (
            str(related_browse_id).strip()
            if isinstance(related_browse_id, str)
            and related_browse_id.strip()
            else None
        )
        if tracks or related_str:
            return tracks, related_str

    return [], None


def _fetch_ytmusic_song_related_sync(
    browse_id: str, location: str | None = None
) -> tuple[list[dict[str, Any]], list[str]]:
    explicit_loc = _normalize_ytmusic_location(location)
    regions = (explicit_loc,) if explicit_loc else _get_wave_regions()

    for region in regions:
        if _is_shutting_down():
            break
        try:
            sections = _ytmusic_call_sync(
                "get_song_related", browse_id, location=region
            )
        except Exception:
            logger.debug(
                "YTMusic get_song_related(%r, location=%r) failed",
                browse_id,
                region,
                exc_info=True,
            )
            continue
        if not isinstance(sections, list):
            continue

        tracks: list[dict[str, Any]] = []
        playlist_ids: list[str] = []
        for section in sections:
            if not isinstance(section, Mapping):
                continue
            contents = section.get("contents")
            if not isinstance(contents, list):
                continue
            for item in contents:
                if not isinstance(item, Mapping):
                    continue
                if item.get("videoId"):
                    track = _ytmusic_item_to_track(
                        item,
                        min_seconds=WAVE_MIN_TRACK_SECONDS,
                        max_seconds=WAVE_MAX_TRACK_SECONDS,
                        allow_missing_duration=True,
                    )
                    if track:
                        tracks.append(track)
                elif item.get("playlistId"):
                    pid = str(item.get("playlistId") or "").strip()
                    if pid and pid not in playlist_ids:
                        playlist_ids.append(pid)

        if tracks or playlist_ids:
            random.shuffle(tracks)
            random.shuffle(playlist_ids)
            return tracks, playlist_ids

    return [], []


def _select_weighted_favorite_seeds(
    favorites: list[Mapping[str, Any]], max_seeds: int = 5
) -> list[dict[str, Any]]:
    """Select seed favorites weighted by how frequently their artist appears in favorites."""
    artist_freq: dict[str, int] = {}
    parsed_items: list[dict[str, Any]] = []

    for fav in favorites:
        track_id = str(fav.get("track_id") or "").strip()
        if not track_id or "://" in track_id:
            continue
        parsed = _parse_favorite_item(fav)
        artist_key = parsed["artist"].lower()
        if artist_key:
            artist_freq[artist_key] = artist_freq.get(artist_key, 0) + 1
        parsed_items.append(
            {
                "track_id": track_id,
                "artist": parsed["artist"],
                "title": parsed["title"],
                "duration": _coerce_duration(fav.get("duration")),
                "artist_key": artist_key,
            }
        )

    if not parsed_items:
        return []

    pool = list(parsed_items)
    selected: list[dict[str, Any]] = []
    used_artists: set[str] = set()

    while pool and len(selected) < max_seeds:
        weights: list[float] = []
        for item in pool:
            base_weight = float(1 + artist_freq.get(item["artist_key"], 0))
            if item["artist_key"] and item["artist_key"] in used_artists:
                base_weight *= 0.35
            weights.append(base_weight)
        chosen = random.choices(pool, weights=weights, k=1)[0]
        pool.remove(chosen)
        selected.append(chosen)
        if chosen["artist_key"]:
            used_artists.add(chosen["artist_key"])

    return selected


async def _fetch_deezer_artist_radio_tracks(
    artists: list[str], limit: int, timeout: float
) -> list[dict[str, Any]]:
    """Fallback personalized recommendations via Deezer /artist/{id}/radio."""
    if not artists or limit <= 0 or timeout <= 0 or _is_shutting_down():
        return []
    deadline = time.monotonic() + timeout

    async def _find_artist_id(artist_name: str) -> int | None:
        rem = deadline - time.monotonic()
        if rem <= 0 or _is_shutting_down():
            return None
        try:
            payload = await _deezer_get_json(
                "https://api.deezer.com/search/artist",
                params={"q": artist_name, "limit": 1},
                timeout=min(8.0, rem),
            )
            found = payload.get("data") or []
            if found and isinstance(found[0], Mapping) and found[0].get("id"):
                return int(found[0]["id"])
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        return None

    async def _fetch_radio(artist_id: int) -> list[dict[str, Any]]:
        rem = deadline - time.monotonic()
        if rem <= 0 or _is_shutting_down():
            return []
        try:
            payload = await _deezer_get_json(
                f"https://api.deezer.com/artist/{artist_id}/radio",
                params={"limit": max(limit, 25)},
                timeout=min(8.0, rem),
            )
            data = payload.get("data") or []
            out: list[dict[str, Any]] = []
            for item in data:
                if not isinstance(item, Mapping):
                    continue
                track = _deezer_item_to_track(
                    item,
                    min_seconds=WAVE_MIN_TRACK_SECONDS,
                    max_seconds=WAVE_MAX_TRACK_SECONDS,
                )
                if track:
                    out.append(track)
            return out
        except asyncio.CancelledError:
            raise
        except Exception:
            return []

    rem = deadline - time.monotonic()
    if rem <= 0 or _is_shutting_down():
        return []
    try:
        artist_ids_raw = await asyncio.wait_for(
            asyncio.gather(*(_find_artist_id(name) for name in artists[:5])),
            timeout=min(10.0, rem),
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        return []

    artist_ids = list(
        dict.fromkeys(aid for aid in artist_ids_raw if aid is not None)
    )
    rem = deadline - time.monotonic()
    if not artist_ids or rem <= 0 or _is_shutting_down():
        return []

    try:
        radio_batches = await asyncio.wait_for(
            asyncio.gather(*(_fetch_radio(aid) for aid in artist_ids)),
            timeout=min(10.0, rem),
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        return []

    tracks: list[dict[str, Any]] = []
    for batch in radio_batches:
        tracks.extend(batch)
    random.shuffle(tracks)
    return tracks


async def get_wave_personalized(
    favorites: list[dict[str, Any]] | None, limit: int = 15
) -> list[dict[str, Any]]:
    """Build a personalized wave via YT Music radio/related, Deezer artist radio, and live top-up."""
    if _is_shutting_down():
        raise AudioServiceError("Сервис аудио завершает работу")

    try:
        safe_limit = int(limit)
    except (TypeError, ValueError):
        safe_limit = 15
    safe_limit = max(1, min(safe_limit, MAX_SEARCH_RESULTS))

    deadline = time.monotonic() + WAVE_TOTAL_TIMEOUT_SECONDS

    def _remaining_budget() -> float:
        return deadline - time.monotonic()

    fav_list = [f for f in (favorites or []) if isinstance(f, Mapping)]
    parsed = [_parse_favorite_item(f) for f in fav_list]

    artist_freq: dict[str, int] = {}
    artist_display: dict[str, str] = {}
    for p in parsed:
        name = p["artist"]
        if not name:
            continue
        key = name.lower()
        artist_freq[key] = artist_freq.get(key, 0) + 1
        artist_display.setdefault(key, name)

    ranked_artists = [
        artist_display[k]
        for k, _ in sorted(
            artist_freq.items(), key=lambda item: -item[1]
        )
    ]

    favorite_titles = {
        _normalize_song_title(p["title"]) for p in parsed if p["title"]
    }
    favorite_titles.update(
        _normalize_song_title(f.get("title")) for f in fav_list
    )
    favorite_titles.discard("")

    favorite_ids = {
        str(f.get("track_id") or "").strip()
        for f in fav_list
        if f.get("track_id")
    }

    collector = _WaveCollector(
        safe_limit,
        favorite_ids=favorite_ids,
        favorite_titles=favorite_titles,
    )

    history_tracks: list[dict[str, Any]] = []
    if fav_list and not _is_shutting_down() and _remaining_budget() > 2.0:
        seed_candidates = _select_weighted_favorite_seeds(fav_list, max_seeds=6)
        yt_seed_ids: list[str] = []

        for seed in seed_candidates:
            if (
                len(yt_seed_ids) >= 4
                or _is_shutting_down()
                or _remaining_budget() <= 5.0
            ):
                break
            tid = seed["track_id"]
            if tid.startswith("deezer:"):
                raw_deezer_id = tid.split(":", 1)[1].strip()
                cached_yt = _deezer_to_yt_cache.get(raw_deezer_id)
                if cached_yt:
                    if cached_yt not in yt_seed_ids:
                        yt_seed_ids.append(cached_yt)
                    continue
                try:
                    resolved_yt, _ = await asyncio.wait_for(
                        _resolve_deezer_to_youtube_id(
                            raw_deezer_id,
                            hint_artist=seed["artist"],
                            hint_title=seed["title"],
                            hint_duration=seed["duration"],
                        ),
                        timeout=min(8.0, _remaining_budget()),
                    )
                    if resolved_yt and resolved_yt not in yt_seed_ids:
                        yt_seed_ids.append(resolved_yt)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    continue
            else:
                if tid not in yt_seed_ids:
                    yt_seed_ids.append(tid)

        history_queries: list[str] = []
        for fav in fav_list:
            if str(fav.get("track_id") or "").strip():
                continue
            raw_q = " ".join(
                part
                for part in (
                    str(fav.get("artist") or "").strip(),
                    str(fav.get("title") or "").strip(),
                )
                if part
            )
            if raw_q and raw_q not in history_queries:
                history_queries.append(raw_q)

        if (
            history_queries
            and len(yt_seed_ids) < 4
            and not _is_shutting_down()
            and _remaining_budget() > 3.0
        ):
            async def _resolve_history_query(query: str) -> list[dict[str, Any]]:
                rem = _remaining_budget()
                if rem <= 1.0 or _is_shutting_down():
                    return []
                try:
                    return await asyncio.wait_for(
                        search_tracks(query, limit=4),
                        timeout=min(10.0, rem),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    return []

            hist_batches = await asyncio.gather(
                *(_resolve_history_query(q) for q in history_queries[:3]),
                return_exceptions=True,
            )
            known_artist_keys = {a.lower() for a in ranked_artists}
            for batch in hist_batches:
                if isinstance(batch, asyncio.CancelledError):
                    raise batch
                if not isinstance(batch, list):
                    continue
                for track in batch:
                    if not isinstance(track, Mapping):
                        continue
                    history_tracks.append(dict(track))
                    tid = str(track.get("track_id") or "").strip()
                    if (
                        tid
                        and not tid.startswith("deezer:")
                        and tid not in yt_seed_ids
                        and len(yt_seed_ids) < 4
                    ):
                        yt_seed_ids.append(tid)
                    artist_name = (
                        _parse_favorite_item(track)["artist"]
                        or str(track.get("artist") or "").strip()
                    )
                    if artist_name:
                        akey = artist_name.lower()
                        if akey not in known_artist_keys:
                            known_artist_keys.add(akey)
                            ranked_artists.append(artist_name)

        related_browse_ids: list[str] = []
        if yt_seed_ids and not _is_shutting_down() and _remaining_budget() > 2.0:
            sem = asyncio.Semaphore(WAVE_CONCURRENCY_LIMIT)

            async def _run_watch_radio(
                vid: str,
            ) -> tuple[list[dict[str, Any]], str | None]:
                async with sem:
                    rem = _remaining_budget()
                    if rem <= 0 or _is_shutting_down():
                        return [], None
                    return await asyncio.wait_for(
                        _run_in_ytmusic_pool(
                            _fetch_ytmusic_watch_radio_sync, vid, 25
                        ),
                        timeout=min(WAVE_CALL_TIMEOUT_SECONDS, rem),
                    )

            radio_results = await asyncio.gather(
                *(_run_watch_radio(vid) for vid in yt_seed_ids),
                return_exceptions=True,
            )
            for res in radio_results:
                if isinstance(res, asyncio.CancelledError):
                    raise res
                if isinstance(res, tuple):
                    radio_tracks, related_id = res
                    collector.add_batch(
                        radio_tracks, allow_unknown_duration=True
                    )
                    if related_id and related_id not in related_browse_ids:
                        related_browse_ids.append(related_id)

        if (
            not collector.is_full
            and related_browse_ids
            and not _is_shutting_down()
            and _remaining_budget() > 2.0
        ):
            async def _run_related(
                bid: str,
            ) -> tuple[list[dict[str, Any]], list[str]]:
                rem = _remaining_budget()
                if rem <= 0 or _is_shutting_down():
                    return [], []
                return await asyncio.wait_for(
                    _run_in_ytmusic_pool(_fetch_ytmusic_song_related_sync, bid),
                    timeout=min(WAVE_CALL_TIMEOUT_SECONDS, rem),
                )

            related_results = await asyncio.gather(
                *(_run_related(bid) for bid in related_browse_ids[:3]),
                return_exceptions=True,
            )
            related_playlists: list[str] = []
            for res in related_results:
                if isinstance(res, asyncio.CancelledError):
                    raise res
                if isinstance(res, tuple):
                    rel_tracks, rel_pids = res
                    collector.add_batch(rel_tracks, allow_unknown_duration=True)
                    for pid in rel_pids:
                        if pid not in related_playlists:
                            related_playlists.append(pid)

            if (
                not collector.is_full
                and related_playlists
                and not _is_shutting_down()
                and _remaining_budget() > 2.0
            ):
                for pid in related_playlists[:2]:
                    rem = _remaining_budget()
                    if collector.is_full or _is_shutting_down() or rem <= 2.0:
                        break
                    try:
                        pl_tracks = await asyncio.wait_for(
                            _run_in_ytmusic_pool(
                                _fetch_ytmusic_playlist_tracks_sync, pid, 30
                            ),
                            timeout=min(WAVE_CALL_TIMEOUT_SECONDS, rem),
                        )
                        collector.add_batch(
                            pl_tracks, allow_unknown_duration=True
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        continue

    rem = _remaining_budget()
    if (
        not collector.is_full
        and ranked_artists
        and not _is_shutting_down()
        and rem > 2.0
    ):
        try:
            deezer_radio = await _fetch_deezer_artist_radio_tracks(
                ranked_artists,
                collector.remaining + 10,
                timeout=rem,
            )
            collector.add_batch(deezer_radio)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug(
                "Deezer artist radio fallback failed", exc_info=True
            )

    if not collector.is_full and history_tracks:
        collector.add_batch(history_tracks, allow_unknown_duration=True)

    rem = _remaining_budget()
    if not collector.is_full and not _is_shutting_down() and rem > 2.0:
        try:
            trending_tracks = await asyncio.wait_for(
                get_trending_tracks(limit=max(safe_limit, 25)),
                timeout=min(15.0, rem),
            )
            shuffled_trending = list(trending_tracks)
            random.shuffle(shuffled_trending)
            collector.add_batch(shuffled_trending, allow_unknown_duration=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug(
                "Trending top-up for personalized wave failed", exc_info=True
            )

    if not collector.is_full and not _is_shutting_down() and _remaining_budget() > 2.0:
        moods = list(_SUPPORTED_WAVE_MOODS)
        random.shuffle(moods)
        for mood in moods:
            rem = _remaining_budget()
            if collector.is_full or _is_shutting_down() or rem <= 2.0:
                break
            try:
                mood_tracks = await asyncio.wait_for(
                    get_wave_by_mood(
                        mood, limit=min(MAX_SEARCH_RESULTS, collector.remaining + 8)
                    ),
                    timeout=min(15.0, rem),
                )
                collector.add_batch(mood_tracks, allow_unknown_duration=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                continue

    if not collector.is_full and _remaining_budget() <= 0:
        logger.warning(
            "Personalized wave hit total timeout budget: collected %d/%d tracks",
            len(collector.tracks),
            safe_limit,
        )

    tracks = list(collector.tracks)
    random.shuffle(tracks)
    return tracks


# ---------------------------------------------------------------- stream URL


def _track_webpage_url(track_id: str) -> str:
    if "://" in track_id:
        return _validate_public_http_url(track_id)
    return f"https://www.youtube.com/watch?v={quote(track_id, safe='')}"


def _clone_stream_info(info: ResolvedStreamInfo) -> ResolvedStreamInfo:
    return ResolvedStreamInfo(
        url=info.url,
        headers=dict(info.headers),
        yt_id=info.yt_id,
        is_preview=info.is_preview,
    )


def _invalidate_stream_info(track_id: str) -> None:
    _stream_info_cache.invalidate(track_id)


def _is_direct_http_media_url(url: Any, protocol: Any = None) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    lowered = url.lower()
    if not lowered.startswith(("http://", "https://")):
        return False
    if protocol is not None and str(protocol).lower() not in ("https", "http"):
        return False
    if ".m3u8" in lowered or ".mpd" in lowered or "manifest/hls" in lowered:
        return False
    return True


def _yt_search_entries_sync(query: str, pool: int) -> list[Mapping[str, Any]]:
    params = {
        **_yt_dlp_base_params(),
        "extract_flat": True,
    }
    try:
        info = _ydl_extract_info(f"ytsearch{pool}:{query}", params)
    except Exception as exc:
        logger.debug("yt-dlp search entries failed: %r", query, exc_info=True)
        raise AudioServiceError(
            f"Не удалось выполнить поиск: {query!r}"
        ) from exc
    if not info:
        return []
    entries = info.get("entries") or []
    return [entry for entry in entries if isinstance(entry, Mapping)]


def _score_deezer_yt_candidate(
    target_artist: str,
    target_title: str,
    target_duration: int,
    cand_artist: str,
    cand_title: str,
    cand_duration: int,
) -> float | None:
    """Validate artist/title similarity and duration proximity before caching Deezer->YT links."""
    if not cand_title or TITLE_EXCLUDE_RE.search(cand_title):
        return None

    duration_bonus = 0.0
    if target_duration > 0 and cand_duration > 0:
        diff = abs(target_duration - cand_duration)
        if diff > DEEZER_YT_DURATION_TOLERANCE_SECONDS:
            return None
        duration_bonus = max(
            0.0, 1.0 - (diff / float(DEEZER_YT_DURATION_TOLERANCE_SECONDS))
        )

    target_title_norm = _normalize_song_title(target_title)
    cand_title_norm = _normalize_song_title(cand_title)
    target_title_tokens = _tokenize_music_text(target_title)
    cand_title_tokens = _tokenize_music_text(cand_title)

    title_score = 0.0
    if target_title_norm and cand_title_norm:
        if (
            target_title_norm == cand_title_norm
            or target_title_norm in cand_title_norm
            or cand_title_norm in target_title_norm
        ):
            title_score = 1.0
    if title_score == 0.0 and target_title_tokens and cand_title_tokens:
        overlap = len(target_title_tokens & cand_title_tokens)
        recall = overlap / len(target_title_tokens)
        if recall >= 0.5:
            title_score = recall

    if title_score < 0.5:
        return None

    target_artist_tokens = _tokenize_music_text(target_artist)
    cand_combined_tokens = _tokenize_music_text(f"{cand_artist} {cand_title}")
    target_artist_norm = _normalize_song_title(target_artist)
    cand_combined_norm = _normalize_song_title(f"{cand_artist} {cand_title}")

    artist_score = 0.0
    if target_artist_norm and cand_combined_norm:
        if target_artist_norm in cand_combined_norm:
            artist_score = 1.0
    if artist_score == 0.0 and target_artist_tokens and cand_combined_tokens:
        overlap = len(target_artist_tokens & cand_combined_tokens)
        recall = overlap / len(target_artist_tokens)
        if recall >= 0.5:
            artist_score = recall

    if target_artist_tokens and artist_score < 0.5:
        return None

    return title_score * 3.0 + artist_score * 2.0 + duration_bonus


async def _resolve_deezer_to_youtube_id(
    deezer_id: str,
    *,
    bypass_cache: bool = False,
    hint_artist: str = "",
    hint_title: str = "",
    hint_duration: int = 0,
) -> tuple[str | None, str]:
    raw_id = deezer_id.split(":", 1)[-1].strip()
    if not raw_id.isdigit():
        raise AudioServiceError(f"Некорректный Deezer track id: {deezer_id!r}")

    if not bypass_cache:
        cached_yt_id = _deezer_to_yt_cache.get(raw_id)
        if cached_yt_id:
            return cached_yt_id, ""

    title = hint_title.strip()
    artist = hint_artist.strip()
    duration = _coerce_duration(hint_duration)
    preview = ""

    if not (artist and title and duration > 0):
        url = f"https://api.deezer.com/track/{raw_id}"
        try:
            payload = await _deezer_get_json(url, timeout=12.0)
        except Exception as exc:
            if not (artist and title):
                raise AudioServiceError(
                    f"Не удалось получить трек Deezer {deezer_id!r}"
                ) from exc
            payload = {}

        if isinstance(payload, Mapping) and payload:
            title = str(payload.get("title") or title).strip()
            artist_obj = payload.get("artist")
            if isinstance(artist_obj, Mapping) and artist_obj.get("name"):
                artist = str(artist_obj.get("name") or "").strip()
            duration = _coerce_duration(payload.get("duration")) or duration
            preview = str(payload.get("preview") or "").strip()

    if not (artist and title):
        return None, preview

    query = f"{artist} - {title}"
    best_yt_id: str | None = None
    best_score = -1.0

    try:
        ytm_candidates = await asyncio.wait_for(
            _run_in_ytmusic_pool(_ytmusic_search_songs_sync, query, 6),
            timeout=YTMUSIC_SEARCH_TIMEOUT_SECONDS,
        )
        for cand in ytm_candidates:
            score = _score_deezer_yt_candidate(
                artist,
                title,
                duration,
                cand.get("artist", ""),
                cand.get("title", ""),
                _coerce_duration(cand.get("duration")),
            )
            if score is not None and score > best_score:
                best_score = score
                best_yt_id = cand["track_id"]
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug(
            "YTMusic matching failed for Deezer %s, falling back to yt-dlp",
            raw_id,
            exc_info=True,
        )

    if not best_yt_id:
        try:
            entries = await _run_in_ytdlp_interactive_pool(
                _yt_search_entries_sync,
                f"{artist} - {title} official audio",
                5,
            )
            for entry in entries:
                if not _is_music_track(entry):
                    continue
                yt_id = str(entry.get("id") or "").strip()
                if not yt_id:
                    continue
                score = _score_deezer_yt_candidate(
                    artist,
                    title,
                    duration,
                    _extract_yt_artist(entry),
                    str(entry.get("title") or "").strip(),
                    _coerce_duration(entry.get("duration")),
                )
                if score is not None and score > best_score:
                    best_score = score
                    best_yt_id = yt_id
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    if best_yt_id:
        _deezer_to_yt_cache.set(raw_id, best_yt_id)
        return best_yt_id, preview

    return None, preview


def _is_dubbed_audio_format(fmt: Mapping[str, Any]) -> bool:
    note = str(fmt.get("format_note") or "").lower()
    fmt_desc = str(fmt.get("format") or "").lower()
    if "dubbed" in note or "auto-dub" in note or "dubbed" in fmt_desc:
        return True
    lang_pref = fmt.get("language_preference")
    try:
        if lang_pref is not None and float(lang_pref) < 0:
            return True
    except (TypeError, ValueError):
        pass
    return False


def _audio_format_sort_key(
    fmt: Mapping[str, Any],
) -> tuple[int, float, float, int, float]:
    """Sort candidate audio formats: non-dubbed -> language_preference -> abr -> m4a -> tbr."""
    is_original = 0 if _is_dubbed_audio_format(fmt) else 1
    try:
        lang_pref = float(fmt.get("language_preference") or 0.0)
    except (TypeError, ValueError):
        lang_pref = 0.0
    try:
        abr = float(fmt.get("abr") or 0.0)
    except (TypeError, ValueError):
        abr = 0.0
    ext = str(fmt.get("ext") or "").lower()
    ext_pref = 1 if ext in ("m4a", "mp4") else 0
    try:
        tbr = float(fmt.get("tbr") or 0.0)
    except (TypeError, ValueError):
        tbr = 0.0
    return (is_original, lang_pref, abr, ext_pref, tbr)


def _extract_yt_stream_info_sync(track_id: str) -> ResolvedStreamInfo:
    params = {
        **_yt_dlp_base_params(),
        "format": (
            "bestaudio[ext=m4a][protocol!*=m3u8][protocol!*=dash]/"
            "bestaudio[ext=webm][protocol!*=m3u8][protocol!*=dash]/"
            "bestaudio[protocol!*=m3u8][protocol!*=dash]/"
            "best[ext=mp4][protocol!*=m3u8][protocol!*=dash]/"
            "best[protocol!*=m3u8][protocol!*=dash]"
        ),
        "ignore_no_formats_error": True,
    }

    try:
        target_url = _track_webpage_url(track_id)
    except ValueError as exc:
        raise AudioServiceError(
            f"Недопустимый URL аудиопотока для {track_id!r}"
        ) from exc

    try:
        info = _ydl_extract_info(target_url, params)
    except Exception as exc:
        raise AudioServiceError(
            f"Не удалось получить аудиопоток для {track_id!r}"
        ) from exc

    if not isinstance(info, Mapping):
        raise AudioServiceError(f"Пустой ответ yt-dlp для {track_id!r}")

    entries = info.get("entries")
    if entries:
        for entry in entries:
            if isinstance(entry, Mapping):
                info = entry
                break

    stream_url = info.get("url")
    raw_headers = info.get("http_headers")

    if (
        not _is_direct_http_media_url(stream_url, info.get("protocol"))
        or _is_dubbed_audio_format(info)
    ):
        stream_url = None

    if not stream_url:
        requested = info.get("requested_downloads") or []
        if requested and isinstance(requested[0], Mapping):
            cand = requested[0]
            cand_url = cand.get("url")
            if _is_direct_http_media_url(
                cand_url, cand.get("protocol")
            ) and not _is_dubbed_audio_format(cand):
                stream_url = cand_url
                raw_headers = cand.get("http_headers") or raw_headers

    if not stream_url:
        formats = info.get("formats") or []
        direct_formats = [
            fmt
            for fmt in formats
            if isinstance(fmt, Mapping)
            and _is_direct_http_media_url(fmt.get("url"), fmt.get("protocol"))
        ]
        candidate_formats = [
            fmt
            for fmt in direct_formats
            if fmt.get("vcodec") in (None, "none")
            and fmt.get("acodec") not in (None, "none")
        ]
        if not candidate_formats:
            candidate_formats = [
                fmt
                for fmt in direct_formats
                if fmt.get("acodec") not in (None, "none")
            ]
        if not candidate_formats:
            candidate_formats = direct_formats

        if candidate_formats:
            non_dubbed = [
                fmt
                for fmt in candidate_formats
                if not _is_dubbed_audio_format(fmt)
            ]
            pool = non_dubbed or candidate_formats
            chosen = max(pool, key=_audio_format_sort_key)
            stream_url = chosen.get("url")
            raw_headers = chosen.get("http_headers") or raw_headers

    if not stream_url:
        raise AudioServiceError(f"yt-dlp не вернул прямой URL для {track_id!r}")

    headers: dict[str, str] = {}
    if isinstance(raw_headers, Mapping):
        for k, v in raw_headers.items():
            if k and v is not None:
                headers[str(k)] = str(v)

    return ResolvedStreamInfo(
        url=str(stream_url),
        headers=headers,
        yt_id=track_id if "://" not in track_id else None,
    )


async def _resolve_stream_info_uncached(
    track_id: str, *, force_refresh: bool = False
) -> ResolvedStreamInfo:
    if track_id.startswith("deezer:"):
        deezer_id = track_id.split(":", 1)[1].strip()
        if not deezer_id:
            raise AudioServiceError("Пустой идентификатор трека Deezer")

        cached_yt_id = _deezer_to_yt_cache.get(deezer_id)
        if cached_yt_id:
            try:
                resolved = await _run_in_ytdlp_interactive_pool(
                    _extract_yt_stream_info_sync, cached_yt_id
                )
                _stream_info_cache.set(track_id, _clone_stream_info(resolved))
                return resolved
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.info(
                    "Кэшированный YouTube ID %r для deezer:%s недоступен, ищу заново",
                    cached_yt_id,
                    deezer_id,
                )
                _deezer_to_yt_cache.invalidate(deezer_id)

        yt_id, preview = await _resolve_deezer_to_youtube_id(
            deezer_id, bypass_cache=True
        )
        if yt_id:
            try:
                resolved = await _run_in_ytdlp_interactive_pool(
                    _extract_yt_stream_info_sync, yt_id
                )
                _stream_info_cache.set(track_id, _clone_stream_info(resolved))
                return resolved
            except asyncio.CancelledError:
                raise
            except Exception:
                if preview:
                    return ResolvedStreamInfo(url=preview, is_preview=True)
                raise

        if not preview:
            raise AudioServiceError(
                f"У трека {track_id!r} нет доступного аудиопотока"
            )
        return ResolvedStreamInfo(url=preview, is_preview=True)

    resolved = await _run_in_ytdlp_interactive_pool(
        _extract_yt_stream_info_sync, track_id
    )
    _stream_info_cache.set(track_id, _clone_stream_info(resolved))
    return resolved


async def _resolve_stream_info(
    track_id: str, *, force_refresh: bool = False
) -> tuple[ResolvedStreamInfo, bool]:
    """Resolve direct stream URL with TTL cache and inflight coalescing."""
    if force_refresh:
        _invalidate_stream_info(track_id)
    else:
        cached = _stream_info_cache.get(track_id)
        if cached is not None:
            return _clone_stream_info(cached), True

    loop = asyncio.get_running_loop()
    inflight_key = (track_id, force_refresh)
    with _stream_resolve_lock:
        task = _stream_resolve_inflight.get(inflight_key)
        if not _is_task_active_on_loop(task, loop):
            if task is not None and not task.done():
                _cancel_task_safely(task, loop)
            task = asyncio.create_task(
                _resolve_stream_info_uncached(
                    track_id, force_refresh=force_refresh
                ),
                name=f"stream-resolve:{hashlib.md5(track_id.encode('utf-8')).hexdigest()[:8]}",
            )
            _stream_resolve_inflight[inflight_key] = task

            def _cleanup(
                done_task: asyncio.Task[ResolvedStreamInfo],
                key: tuple[str, bool] = inflight_key,
            ) -> None:
                with _stream_resolve_lock:
                    if _stream_resolve_inflight.get(key) is done_task:
                        _stream_resolve_inflight.pop(key, None)
                if not done_task.cancelled():
                    done_task.exception()

            task.add_done_callback(_cleanup)

    assert task is not None
    resolved = await asyncio.shield(task)
    return _clone_stream_info(resolved), False


async def get_audio_stream_url(track_id: str) -> str:
    cleaned_track_id = str(track_id or "").strip()
    if not cleaned_track_id:
        raise ValueError("track_id is required")

    try:
        stream_info, _ = await asyncio.wait_for(
            _resolve_stream_info(cleaned_track_id),
            timeout=STREAM_RESOLVE_TIMEOUT_SECONDS,
        )
        return stream_info.url
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError as exc:
        raise AudioServiceError(
            f"Не удалось получить аудиопоток для {cleaned_track_id!r}: "
            f"превышен лимит времени"
        ) from exc


# ------------------------------------------------------------- audio file cache


_AUDIO_CACHE_DIR_NAME = "tg-music-audio-cache"
_AUDIO_CACHE_MAX_FILE_BYTES = 64 * 1024 * 1024
_AUDIO_CACHE_MAX_TOTAL_BYTES = 256 * 1024 * 1024
_AUDIO_CACHE_PRUNE_GRACE_SECONDS = 15.0
_AUDIO_PREVIEW_TTL_SECONDS = 10 * 60
_AUDIO_TEMP_FILE_TTL_SECONDS = 15 * 60
_AUDIO_DOWNLOAD_TIMEOUT_SECONDS = 100.0
_RANGE_DOWNLOAD_TIMEOUT_SECONDS = 50.0
_RANGE_CHUNK_READ_TIMEOUT_SECONDS = 12.0
_YTDLP_FALLBACK_DOWNLOAD_TIMEOUT_SECONDS = 45.0
_DOWNLOAD_CHUNK_SIZE = 256 * 1024
_FILE_WRITE_BUFFER_BYTES = 1024 * 1024
_CDN_RANGE_CHUNK = 512 * 1024
_CDN_RANGE_MAX_RETRIES = 3

_audio_cache_meta_lock = threading.Lock()
_audio_cache_prune_lock = threading.Lock()
_audio_cache_index: dict[str, Path] = {}
_audio_cache_media_types: dict[Path, str] = {}
_active_cache_paths: dict[Path, int] = {}


@dataclass(slots=True)
class _AudioDownloadFlight:
    """In-flight audio download shared across concurrent waiters for one track."""

    task: asyncio.Task[Path]
    waiters: int = 0
    cancelled: bool = False


_audio_download_lock = threading.Lock()
_audio_download_inflight: dict[
    tuple[asyncio.AbstractEventLoop, str], _AudioDownloadFlight
] = {}


class _StreamExpiredError(AudioServiceError):
    """Internal signal that a CDN URL returned HTTP 403/410."""


class _DownloadCancelledError(AudioServiceError):
    """Internal signal that a threaded yt-dlp download was cancelled by timeout."""


class _SyncedFileHandle:
    """Thread-safe binary file wrapper preventing write/close races across pool threads."""

    __slots__ = ("_fh", "_lock", "_closed")

    def __init__(self, path: Path) -> None:
        self._fh = path.open("wb")
        self._lock = threading.Lock()
        self._closed = False

    def write(self, data: bytes) -> None:
        with self._lock:
            if self._closed:
                return
            self._fh.write(data)

    def reset(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._fh.seek(0)
            self._fh.truncate(0)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._fh.close()

    def close_and_unlink(self, path: Path) -> None:
        try:
            self.close()
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def _audio_cache_dir() -> Path:
    directory = Path(tempfile.gettempdir()) / _AUDIO_CACHE_DIR_NAME
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _audio_cache_key(track_id: str) -> str:
    return hashlib.sha256(track_id.encode("utf-8")).hexdigest()[:32]


def _audio_ext_for_url(url: str) -> str:
    lower_url = url.lower()
    if ".mp3" in lower_url:
        return ".mp3"
    if (
        ".webm" in lower_url
        or "mime=audio%2fwebm" in lower_url
        or "mime=audio/webm" in lower_url
    ):
        return ".webm"
    if (
        ".ogg" in lower_url
        or "mime=audio%2fogg" in lower_url
        or "mime=audio/ogg" in lower_url
    ):
        return ".ogg"
    return ".m4a"


def _ext_for_downloaded_file_sync(path: Path) -> str:
    """Return canonical container extension matching the actual downloaded file bytes/suffix."""
    media_type = _detect_file_media_type_sync(path)
    if media_type == "audio/webm":
        return ".webm"
    if media_type == "audio/ogg":
        return ".ogg"
    if media_type == "audio/mpeg":
        return ".mp3"
    if media_type == "audio/mp4":
        return ".m4a"
    suffix = path.suffix.lower()
    if suffix in (".m4a", ".webm", ".ogg", ".mp3"):
        return suffix
    if suffix == ".opus":
        return ".ogg"
    return ".m4a"


def _protect_cache_path(path: Path) -> None:
    with _audio_cache_meta_lock:
        _active_cache_paths[path] = _active_cache_paths.get(path, 0) + 1


def _unprotect_cache_path(path: Path) -> None:
    with _audio_cache_meta_lock:
        count = _active_cache_paths.get(path, 0)
        if count <= 1:
            _active_cache_paths.pop(path, None)
        else:
            _active_cache_paths[path] = count - 1


def _detect_file_media_type_sync(path: Path) -> str:
    if path.is_file():
        try:
            with path.open("rb") as fh:
                head = fh.read(16)
            if len(head) >= 8 and head[4:8] == b"ftyp":
                return "audio/mp4"
            if head.startswith(b"ID3") or (
                len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0
            ):
                return "audio/mpeg"
            if head.startswith(b"OggS"):
                return "audio/ogg"
            if head.startswith(b"\x1a\x45\xdf\xa3"):
                return "audio/webm"
        except OSError:
            pass

    suffix = path.suffix.lower()
    if suffix == ".mp3":
        return "audio/mpeg"
    if suffix == ".webm":
        return "audio/webm"
    if suffix == ".ogg":
        return "audio/ogg"
    return "audio/mp4"


def _cache_media_type_for_path(path: Path, media_type: str) -> None:
    with _audio_cache_meta_lock:
        _audio_cache_media_types[path] = media_type


def audio_media_type_for(track_or_path: str | Path) -> str:
    if isinstance(track_or_path, Path) or (
        isinstance(track_or_path, str)
        and track_or_path.endswith((".m4a", ".mp3", ".webm", ".ogg"))
    ):
        path = Path(track_or_path)
        with _audio_cache_meta_lock:
            cached_mt = _audio_cache_media_types.get(path)
        if cached_mt is not None:
            return cached_mt
        detected = _detect_file_media_type_sync(path)
        if path.is_file():
            _cache_media_type_for_path(path, detected)
        return detected

    text = str(track_or_path or "").strip()
    with _audio_cache_meta_lock:
        cached_path = _audio_cache_index.get(text)
        cached_mt = (
            _audio_cache_media_types.get(cached_path)
            if cached_path is not None
            else None
        )
    if cached_mt is not None:
        return cached_mt
    if cached_path is not None and cached_path.is_file():
        detected = _detect_file_media_type_sync(cached_path)
        _cache_media_type_for_path(cached_path, detected)
        return detected
    if text.startswith("deezer:"):
        return "audio/mpeg"
    return "audio/mp4"


def _find_cached_audio_sync(
    track_id: str, key: str
) -> tuple[Path, Path | None]:
    """Ensure cache dir exists and check for an existing valid cached file."""
    cache_dir = _audio_cache_dir()
    with _audio_cache_meta_lock:
        cached = _audio_cache_index.get(track_id)

    if cached is not None:
        try:
            if (
                not cached.name.startswith("preview_")
                and cached.is_file()
                and cached.stat().st_size > 0
            ):
                os.utime(cached, None)
                with _audio_cache_meta_lock:
                    has_mt = cached in _audio_cache_media_types
                if not has_mt:
                    _cache_media_type_for_path(
                        cached, _detect_file_media_type_sync(cached)
                    )
                return cache_dir, cached
        except OSError:
            pass

    for ext in (".m4a", ".mp3", ".webm", ".ogg"):
        existing = cache_dir / f"{key}{ext}"
        try:
            if existing.is_file() and existing.stat().st_size > 0:
                media_type = _detect_file_media_type_sync(existing)
                with _audio_cache_meta_lock:
                    _audio_cache_index[track_id] = existing
                    _audio_cache_media_types[existing] = media_type
                os.utime(existing, None)
                return cache_dir, existing
        except OSError:
            continue

    return cache_dir, None


def _audio_cache_prune_sync(protected_path: Path | None = None) -> None:
    """Prune expired temporary/preview files and oldest cache files without touching active files."""
    with _audio_cache_prune_lock:
        cache_dir = _audio_cache_dir()
        now = time.time()
        with _audio_cache_meta_lock:
            protected = set(_active_cache_paths.keys())
        if protected_path is not None:
            protected.add(protected_path)

        for preview_path in cache_dir.glob("preview_*.*"):
            if preview_path in protected:
                continue
            try:
                if not preview_path.is_file():
                    continue
                stat_res = preview_path.stat()
                if (now - stat_res.st_mtime) > _AUDIO_PREVIEW_TTL_SECONDS:
                    preview_path.unlink()
                    with _audio_cache_meta_lock:
                        _audio_cache_media_types.pop(preview_path, None)
            except OSError:
                continue

        for pattern in ("*.ydl.*", "*.part", "*.preview", "*.tmp"):
            for temp_path in cache_dir.glob(pattern):
                if temp_path in protected:
                    continue
                try:
                    if not temp_path.is_file():
                        continue
                    stat_res = temp_path.stat()
                    if (now - stat_res.st_mtime) > _AUDIO_TEMP_FILE_TTL_SECONDS:
                        temp_path.unlink()
                except OSError:
                    continue

        entries: list[tuple[Path, int, float]] = []
        for ext in ("*.m4a", "*.mp3", "*.webm", "*.ogg"):
            for path in cache_dir.glob(ext):
                try:
                    if not path.is_file():
                        continue
                    stat_res = path.stat()
                    entries.append((path, stat_res.st_size, stat_res.st_mtime))
                except OSError:
                    continue

        total = sum(size for _, size, _ in entries)
        if total <= _AUDIO_CACHE_MAX_TOTAL_BYTES:
            return

        for path, size, mtime in sorted(entries, key=lambda item: item[2]):
            if total <= _AUDIO_CACHE_MAX_TOTAL_BYTES:
                break
            if path in protected:
                continue
            if (now - mtime) < _AUDIO_CACHE_PRUNE_GRACE_SECONDS:
                continue
            try:
                path.unlink()
            except OSError:
                continue
            total -= size
            with _audio_cache_meta_lock:
                _audio_cache_media_types.pop(path, None)
                for key, value in list(_audio_cache_index.items()):
                    if value == path:
                        _audio_cache_index.pop(key, None)


def _download_via_ytdlp_yt_sync(
    track_id: str,
    target_yt_id: str,
    destination: Path,
    cancel_event: threading.Event,
) -> Path:
    """Reliable chunked download via yt-dlp preserving actual container extension and cancellation."""
    if cancel_event.is_set() or _is_shutting_down():
        raise _DownloadCancelledError(
            f"Скачивание {track_id!r} отменено до запуска"
        )

    run_id = uuid.uuid4().hex[:12]
    temp_prefix = f"{destination.stem}.ydl.{run_id}."
    part_template = str(destination.with_name(temp_prefix + "%(ext)s"))

    def _progress_hook(_info: Mapping[str, Any]) -> None:
        if cancel_event.is_set() or _is_shutting_down():
            raise _DownloadCancelledError(
                f"Скачивание {track_id!r} прервано"
            )

    params: dict[str, Any] = {
        **_yt_dlp_base_params(),
        "noprogress": True,
        "socket_timeout": 12,
        "skip_download": False,
        "format": (
            "bestaudio[ext=m4a][protocol!*=m3u8][protocol!*=dash]/"
            "bestaudio[ext=webm][protocol!*=m3u8][protocol!*=dash]/"
            "bestaudio[protocol!*=m3u8][protocol!*=dash]/"
            "best[ext=mp4]/best"
        ),
        "outtmpl": part_template,
        "http_chunk_size": 524288,
        "fragment_retries": 5,
        "max_filesize": _AUDIO_CACHE_MAX_FILE_BYTES,
        "progress_hooks": [_progress_hook],
    }

    try:
        with yt_dlp.YoutubeDL(params) as ydl:
            ydl.extract_info(_track_webpage_url(target_yt_id), download=True)

        if cancel_event.is_set() or _is_shutting_down():
            raise _DownloadCancelledError(
                f"Скачивание {track_id!r} отменено перед сохранением"
            )

        candidates = list(destination.parent.glob(f"{temp_prefix}*"))
        valid = [
            p
            for p in candidates
            if p.is_file()
            and not p.name.endswith(".part")
            and p.stat().st_size > 0
        ]
        if not valid:
            raise AudioServiceError(
                f"yt-dlp не создал аудиофайл для {track_id!r}"
            )
        chosen = valid[0]
        if chosen.stat().st_size > _AUDIO_CACHE_MAX_FILE_BYTES:
            raise AudioServiceError(
                f"Аудиофайл {track_id!r} слишком большой для кэша"
            )

        actual_ext = _ext_for_downloaded_file_sync(chosen)
        actual_destination = destination.with_suffix(actual_ext)

        if cancel_event.is_set():
            raise _DownloadCancelledError(
                f"Скачивание {track_id!r} отменено перед os.replace"
            )

        os.replace(chosen, actual_destination)
        return actual_destination
    finally:
        for leftover in destination.parent.glob(f"{temp_prefix}*"):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass


async def _download_via_ytdlp(
    track_id: str,
    destination: Path,
    resolved_yt_id: str | None = None,
    *,
    cache_key: str | None = None,
    protect_path: Callable[[Path], None] | None = None,
    timeout: float = _YTDLP_FALLBACK_DOWNLOAD_TIMEOUT_SECONDS,
) -> tuple[Path, bool]:
    """Async coordinator for yt-dlp fallback download respecting interactive pool."""
    if _is_shutting_down():
        raise AudioServiceError(
            f"Сервер завершает работу, скачивание {track_id!r} прервано"
        )
    target_id = resolved_yt_id or track_id
    key = cache_key or _audio_cache_key(track_id)
    effective_timeout = max(5.0, float(timeout))
    deadline = time.monotonic() + effective_timeout

    if target_id.startswith("deezer:"):
        try:
            yt_id, preview = await asyncio.wait_for(
                _resolve_deezer_to_youtube_id(target_id),
                timeout=min(STREAM_RESOLVE_TIMEOUT_SECONDS, effective_timeout),
            )
        except asyncio.TimeoutError as exc:
            raise AudioServiceError(
                f"Превышено время поиска трека Deezer {track_id!r} на YouTube"
            ) from exc

        if not yt_id:
            if preview:
                preview_url = _validate_public_http_url(preview)
                preview_destination = destination.parent / f"preview_{key}.mp3"
                local_protect = protect_path is None
                if protect_path is not None:
                    protect_path(preview_destination)
                else:
                    _protect_cache_path(preview_destination)
                try:
                    async with _use_http_client() as client:
                        resp, _ = await _send_with_safe_redirects(
                            client,
                            preview_url,
                            headers={"User-Agent": BROWSER_USER_AGENT},
                            allow_private_host=False,
                            timeout=min(STREAM_TIMEOUT.read, effective_timeout),
                        )
                        try:
                            resp.raise_for_status()
                            buf = bytearray()
                            byte_iter = resp.aiter_bytes(_DOWNLOAD_CHUNK_SIZE)
                            while True:
                                if _is_shutting_down():
                                    raise AudioServiceError(
                                        f"Сервер завершает работу, скачивание {track_id!r} прервано"
                                    )
                                rem_now = deadline - time.monotonic()
                                if rem_now <= 0:
                                    raise AudioServiceError(
                                        f"Превышен таймаут preview-скачивания для {track_id!r}"
                                    )
                                try:
                                    chunk = await asyncio.wait_for(
                                        anext(byte_iter),
                                        timeout=max(0.1, min(_RANGE_CHUNK_READ_TIMEOUT_SECONDS, rem_now)),
                                    )
                                except StopAsyncIteration:
                                    break
                                except asyncio.TimeoutError as exc:
                                    raise AudioServiceError(
                                        f"Таймаут preview-скачивания для {track_id!r}"
                                    ) from exc
                                if not chunk:
                                    continue
                                if (
                                    len(buf) + len(chunk)
                                    > _AUDIO_CACHE_MAX_FILE_BYTES
                                ):
                                    raise AudioServiceError(
                                        f"Аудиофайл {track_id!r} слишком большой для кэша"
                                    )
                                buf.extend(chunk)
                            content = bytes(buf)
                        finally:
                            await resp.aclose()

                    if not content:
                        raise AudioServiceError(
                            f"Пустой preview-аудиофайл для {track_id!r}"
                        )
                    part_path = preview_destination.with_name(
                        f"{preview_destination.name}.{uuid.uuid4().hex[:8]}.preview"
                    )
                    try:
                        await _run_in_io_pool(part_path.write_bytes, content)
                        await _run_in_io_pool(
                            os.replace, part_path, preview_destination
                        )
                    finally:
                        if _is_shutting_down():
                            part_path.unlink(missing_ok=True)
                        else:
                            try:
                                await _run_in_io_pool(
                                    part_path.unlink, missing_ok=True
                                )
                            except RuntimeError:
                                part_path.unlink(missing_ok=True)
                finally:
                    if local_protect:
                        _unprotect_cache_path(preview_destination)
                return preview_destination, True
            raise AudioServiceError(
                f"Не удалось скачать трек Deezer {track_id!r}"
            )
        target_id = yt_id

    yt_destination = destination
    if yt_destination.name.startswith("preview_"):
        yt_destination = destination.parent / f"{key}.m4a"

    cancel_event = threading.Event()
    with _executor_lock:
        if _shutting_down:
            raise AudioServiceError(
                f"Сервер завершает работу, скачивание {track_id!r} прервано"
            )
        _active_ytdlp_cancel_events.add(cancel_event)
    try:
        saved_path = await asyncio.wait_for(
            _run_in_ytdlp_interactive_pool(
                _download_via_ytdlp_yt_sync,
                track_id,
                target_id,
                yt_destination,
                cancel_event,
            ),
            timeout=effective_timeout,
        )
    except BaseException:
        cancel_event.set()
        raise
    finally:
        with _executor_lock:
            _active_ytdlp_cancel_events.discard(cancel_event)

    if protect_path is not None:
        protect_path(saved_path)
    return saved_path, False


def _merge_upstream_headers(
    base_headers: dict[str, str],
    extra_headers: Mapping[str, str] | None,
    *,
    skip_lower: frozenset[str] = frozenset({"accept-encoding"}),
) -> dict[str, str]:
    merged = dict(base_headers)
    if not extra_headers:
        return merged

    lower_to_key = {k.lower(): k for k in merged}
    for k, v in extra_headers.items():
        lk = k.lower()
        if lk in skip_lower:
            continue
        existing_key = lower_to_key.get(lk)
        if existing_key is not None and existing_key != k:
            merged.pop(existing_key, None)
        merged[k] = v
        lower_to_key[lk] = k
    return merged


async def _download_range_stream_once(
    track_id: str,
    stream_info: ResolvedStreamInfo,
    destination: Path,
    *,
    protect_path: Callable[[Path], None] | None = None,
    timeout: float = _RANGE_DOWNLOAD_TIMEOUT_SECONDS,
) -> Path:
    """Download track in Range chunks with SSRF validation, retries, and atomic replacement."""
    try:
        current_url = _validate_public_http_url(stream_info.url)
    except ValueError as exc:
        raise AudioServiceError(
            f"Недопустимый URL аудиопотока для {track_id!r}: {exc}"
        ) from exc

    part_path = destination.with_name(
        f"{destination.name}.{uuid.uuid4().hex[:8]}.part"
    )

    base_headers = _merge_upstream_headers(
        {
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "User-Agent": BROWSER_USER_AGENT,
        },
        stream_info.headers,
        skip_lower=frozenset({"accept-encoding", "range"}),
    )

    written = 0
    total_size: int | None = None
    deadline = time.monotonic() + timeout

    fh = await _run_in_io_pool(_SyncedFileHandle, part_path)
    try:
        while True:
            if _is_shutting_down():
                raise AudioServiceError(
                    f"Сервер завершает работу, скачивание {track_id!r} прервано"
                )
            if total_size is not None and written >= total_size:
                break
            if time.monotonic() >= deadline:
                raise AudioServiceError(
                    f"Превышен общий таймаут скачивания ({timeout:.0f}с) для {track_id!r}"
                )

            chunk_done = False
            finished_eof = False
            last_exc: Exception | None = None

            for attempt in range(_CDN_RANGE_MAX_RETRIES + 1):
                if _is_shutting_down():
                    raise AudioServiceError(
                        f"Сервер завершает работу, скачивание {track_id!r} прервано"
                    )
                remaining_total = deadline - time.monotonic()
                if remaining_total <= 0:
                    raise AudioServiceError(
                        f"Превышен общий таймаут скачивания ({timeout:.0f}с) для {track_id!r}"
                    )

                if attempt > 0:
                    await asyncio.sleep(min(0.35 * attempt, remaining_total))
                    if _is_shutting_down():
                        raise AudioServiceError(
                            f"Сервер завершает работу, скачивание {track_id!r} прервано"
                        )

                req_end = written + _CDN_RANGE_CHUNK - 1
                if total_size is not None:
                    req_end = min(req_end, total_size - 1)

                headers = dict(base_headers)
                if attempt > 0:
                    # Drop potentially stalled or throttled keep-alive sockets on retry.
                    headers["Connection"] = "close"
                if _is_googlevideo_host(current_url):
                    headers["Range"] = f"bytes={written}-{req_end}"
                elif written > 0:
                    headers["Range"] = f"bytes={written}-"

                response: httpx.Response | None = None
                try:
                    async with _use_http_client() as client:
                        remaining_total = deadline - time.monotonic()
                        if remaining_total <= 0:
                            raise AudioServiceError(
                                f"Превышен общий таймаут скачивания ({timeout:.0f}с) "
                                f"для {track_id!r}"
                            )
                        chunk_read_timeout = max(
                            0.5,
                            min(
                                _RANGE_CHUNK_READ_TIMEOUT_SECONDS,
                                remaining_total,
                            ),
                        )
                        req_timeout = httpx.Timeout(
                            connect=min(
                                STREAM_TIMEOUT.connect, max(1.0, remaining_total)
                            ),
                            read=chunk_read_timeout,
                            write=min(
                                STREAM_TIMEOUT.write, max(1.0, remaining_total)
                            ),
                            pool=min(
                                STREAM_TIMEOUT.pool, max(1.0, remaining_total)
                            ),
                        )
                        send_budget = max(
                            0.5,
                            min(
                                STREAM_TIMEOUT.connect + chunk_read_timeout,
                                remaining_total,
                            ),
                        )
                        try:
                            response, resolved_url = await asyncio.wait_for(
                                _send_with_safe_redirects(
                                    client,
                                    current_url,
                                    headers=headers,
                                    allow_private_host=False,
                                    timeout=req_timeout,
                                ),
                                timeout=send_budget,
                            )
                        except asyncio.TimeoutError as exc:
                            if time.monotonic() >= deadline:
                                raise AudioServiceError(
                                    f"Превышен общий таймаут скачивания ({timeout:.0f}с) "
                                    f"для {track_id!r}"
                                ) from exc
                            raise httpx.ReadTimeout(
                                f"Таймаут ответа Range-чанка для {track_id!r}"
                            ) from exc

                        if response.status_code == 416:
                            reported_total: int | None = None
                            cr_416 = response.headers.get("content-range", "")
                            if "/" in cr_416:
                                part_total = cr_416.rsplit("/", 1)[-1].strip()
                                if part_total.isdigit():
                                    reported_total = int(part_total)
                            effective_total = (
                                total_size
                                if total_size is not None
                                else reported_total
                            )
                            if (
                                written == 0
                                or effective_total is None
                                or written < effective_total
                            ):
                                raise AudioServiceError(
                                    f"CDN вернул HTTP 416 при неполном файле "
                                    f"({written}/{effective_total}) для {track_id!r}"
                                )
                            finished_eof = True
                            chunk_done = True
                            break

                        if response.status_code in (403, 410):
                            _invalidate_stream_info(track_id)
                            raise _StreamExpiredError(
                                f"CDN вернул HTTP {response.status_code} для {track_id!r}"
                            )

                        response.raise_for_status()
                        current_url = resolved_url

                        if written > 0 and response.status_code == 200:
                            await _run_in_io_pool(fh.reset)
                            written = 0

                        content_range = response.headers.get("content-range", "")
                        if "/" in content_range:
                            total_part = content_range.rsplit("/", 1)[-1].strip()
                            if total_part.isdigit():
                                total_size = int(total_part)
                        elif total_size is None:
                            cl = response.headers.get("content-length", "")
                            if cl.isdigit() and response.status_code == 200:
                                total_size = int(cl)

                        if (
                            total_size is not None
                            and total_size > _AUDIO_CACHE_MAX_FILE_BYTES
                        ):
                            raise AudioServiceError(
                                f"Аудиофайл {track_id!r} слишком большой для кэша "
                                f"({total_size} байт)"
                            )

                        chunk_bytes = 0
                        buf = bytearray()
                        byte_iter = response.aiter_bytes(_DOWNLOAD_CHUNK_SIZE)
                        while True:
                            if _is_shutting_down():
                                raise AudioServiceError(
                                    f"Сервер завершает работу, скачивание {track_id!r} прервано"
                                )
                            rem_now = deadline - time.monotonic()
                            if rem_now <= 0:
                                raise AudioServiceError(
                                    f"Превышен общий таймаут скачивания ({timeout:.0f}с) "
                                    f"для {track_id!r}"
                                )
                            step_timeout = max(
                                0.1,
                                min(_RANGE_CHUNK_READ_TIMEOUT_SECONDS, rem_now),
                            )
                            try:
                                data = await asyncio.wait_for(
                                    anext(byte_iter), timeout=step_timeout
                                )
                            except StopAsyncIteration:
                                break
                            except asyncio.TimeoutError as exc:
                                if time.monotonic() >= deadline:
                                    raise AudioServiceError(
                                        f"Превышен общий таймаут скачивания ({timeout:.0f}с) "
                                        f"для {track_id!r}"
                                    ) from exc
                                raise httpx.ReadTimeout(
                                    f"Таймаут чтения Range-чанка ({step_timeout:.1f}с) "
                                    f"для {track_id!r}"
                                ) from exc

                            if not data:
                                continue
                            buf.extend(data)
                            if len(buf) >= _FILE_WRITE_BUFFER_BYTES:
                                if (
                                    written + len(buf)
                                    > _AUDIO_CACHE_MAX_FILE_BYTES
                                ):
                                    raise AudioServiceError(
                                        f"Аудиофайл {track_id!r} слишком большой для кэша"
                                    )
                                payload = bytes(buf)
                                buf.clear()
                                await _run_in_io_pool(fh.write, payload)
                                written += len(payload)
                                chunk_bytes += len(payload)

                        if buf:
                            if written + len(buf) > _AUDIO_CACHE_MAX_FILE_BYTES:
                                raise AudioServiceError(
                                    f"Аудиофайл {track_id!r} слишком большой для кэша"
                                )
                            payload = bytes(buf)
                            buf.clear()
                            await _run_in_io_pool(fh.write, payload)
                            written += len(payload)
                            chunk_bytes += len(payload)

                        if chunk_bytes == 0:
                            if total_size is not None and written < total_size:
                                raise httpx.ReadError(
                                    f"Преждевременный EOF Range-чанка ({written}/{total_size})"
                                )
                            finished_eof = True
                        elif total_size is None and response.status_code == 200:
                            finished_eof = True
                        chunk_done = True
                        break
                except (asyncio.CancelledError, AudioServiceError):
                    raise
                except Exception as exc:
                    last_exc = exc
                    if isinstance(
                        exc,
                        (
                            httpx.ConnectError,
                            httpx.ConnectTimeout,
                            httpx.ProxyError,
                        ),
                    ):
                        _invalidate_proxy_cache()
                    if attempt < _CDN_RANGE_MAX_RETRIES:
                        logger.debug(
                            "Сбой Range-чанка для %r (попытка %d/%d): %s",
                            track_id,
                            attempt + 1,
                            _CDN_RANGE_MAX_RETRIES + 1,
                            exc,
                        )
                finally:
                    if response is not None:
                        await response.aclose()

            if not chunk_done:
                raise last_exc or AudioServiceError(
                    f"Не удалось скачать Range-чанк для {track_id!r}"
                )
            if finished_eof:
                break

        if written == 0:
            raise AudioServiceError(f"Пустой аудиофайл для {track_id!r}")
        if total_size is not None and written < total_size:
            raise AudioServiceError(
                f"Неполный аудиофайл для {track_id!r} ({written}/{total_size} байт)"
            )

        await _run_in_io_pool(fh.close)
        actual_ext = await _run_in_io_pool(
            _ext_for_downloaded_file_sync, part_path
        )
        final_destination = destination.with_suffix(actual_ext)
        if protect_path is not None:
            protect_path(final_destination)
        await _run_in_io_pool(os.replace, part_path, final_destination)
        return final_destination
    except BaseException:
        if _shutting_down:
            fh.close_and_unlink(part_path)
        else:
            try:
                await _run_in_io_pool(fh.close_and_unlink, part_path)
            except BaseException:
                fh.close_and_unlink(part_path)
        raise


async def _download_audio_to_cache(
    track_id: str,
    stream_info: ResolvedStreamInfo,
    destination: Path,
    *,
    allow_url_refresh: bool = False,
    cache_key: str | None = None,
    protect_path: Callable[[Path], None] | None = None,
    total_timeout: float = _AUDIO_DOWNLOAD_TIMEOUT_SECONDS,
) -> tuple[Path, bool]:
    """Download track via Range requests with retries, optional URL refresh, and yt-dlp fallback."""
    active_info = stream_info
    active_destination = destination
    key = cache_key or _audio_cache_key(track_id)
    local_protected: list[Path] = []
    deadline = time.monotonic() + total_timeout

    def _remaining() -> float:
        return deadline - time.monotonic()

    def _ensure_protected(path: Path) -> None:
        if protect_path is not None:
            protect_path(path)
        elif path not in local_protected:
            _protect_cache_path(path)
            local_protected.append(path)

    try:
        try:
            try:
                range_budget = min(
                    _RANGE_DOWNLOAD_TIMEOUT_SECONDS, max(1.0, _remaining())
                )
                saved_path = await _download_range_stream_once(
                    track_id,
                    active_info,
                    active_destination,
                    protect_path=_ensure_protected,
                    timeout=range_budget,
                )
                return saved_path, active_info.is_preview
            except _StreamExpiredError:
                if not allow_url_refresh:
                    raise
                rem = _remaining()
                if rem <= 5.0:
                    raise
                logger.info(
                    "Кэшированная ссылка CDN истекла для %r, обновляю и повторяю скачивание",
                    track_id,
                )
                active_info, _ = await asyncio.wait_for(
                    _resolve_stream_info(track_id, force_refresh=True),
                    timeout=min(STREAM_RESOLVE_TIMEOUT_SECONDS, rem),
                )
                refreshed_ext = _audio_ext_for_url(active_info.url)
                active_destination = (
                    destination.parent / f"preview_{key}{refreshed_ext}"
                    if active_info.is_preview
                    else destination.parent / f"{key}{refreshed_ext}"
                )
                _ensure_protected(active_destination)

                retry_budget = min(
                    _RANGE_DOWNLOAD_TIMEOUT_SECONDS, max(1.0, _remaining())
                )
                saved_path = await _download_range_stream_once(
                    track_id,
                    active_info,
                    active_destination,
                    protect_path=_ensure_protected,
                    timeout=retry_budget,
                )
                return saved_path, active_info.is_preview
        except asyncio.CancelledError:
            raise
        except AudioServiceError as exc:
            if _is_shutting_down() or "слишком большой для кэша" in str(exc):
                raise
            logger.warning(
                "Range-скачивание для %r не удалось (%s: %s), пробуем через yt-dlp",
                track_id,
                type(exc).__name__,
                exc,
            )
            primary_exc: Exception = exc
        except Exception as exc:
            if _is_shutting_down():
                raise AudioServiceError(
                    f"Сервер завершает работу, скачивание {track_id!r} прервано"
                ) from exc
            logger.warning(
                "Range-скачивание для %r не удалось (%s: %s), пробуем через yt-dlp",
                track_id,
                type(exc).__name__,
                exc,
            )
            primary_exc = exc

        if _is_shutting_down():
            raise AudioServiceError(
                f"Сервер завершает работу, скачивание {track_id!r} прервано"
            )

        fallback_budget = min(
            _YTDLP_FALLBACK_DOWNLOAD_TIMEOUT_SECONDS, _remaining()
        )
        if fallback_budget <= 2.0:
            if isinstance(primary_exc, AudioServiceError):
                raise primary_exc
            raise AudioServiceError(
                f"Не удалось скачать аудио для {track_id!r}: исчерпан бюджет времени"
            ) from primary_exc

        try:
            return await _download_via_ytdlp(
                track_id,
                active_destination,
                active_info.yt_id,
                cache_key=key,
                protect_path=protect_path or _ensure_protected,
                timeout=fallback_budget,
            )
        except asyncio.CancelledError:
            raise
        except Exception as fallback_exc:
            if isinstance(primary_exc, AudioServiceError):
                raise primary_exc
            raise AudioServiceError(
                f"Не удалось скачать аудио для {track_id!r}"
            ) from fallback_exc
    finally:
        for path in local_protected:
            _unprotect_cache_path(path)


async def _download_and_cache_audio_flight(
    cleaned_track_id: str, key: str
) -> Path:
    """Resolve, download, and register a single track in the local audio cache."""
    cache_dir, existing = await _run_in_io_pool(
        _find_cached_audio_sync, cleaned_track_id, key
    )
    if existing is not None:
        return existing

    if _is_shutting_down():
        raise AudioServiceError(
            f"Сервер завершает работу, скачивание {cleaned_track_id!r} прервано"
        )

    try:
        stream_info, from_cache = await asyncio.wait_for(
            _resolve_stream_info(cleaned_track_id),
            timeout=STREAM_RESOLVE_TIMEOUT_SECONDS,
        )
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError as exc:
        raise AudioServiceError(
            f"Превышено время ожидания ссылки для {cleaned_track_id!r}"
        ) from exc

    ext = _audio_ext_for_url(stream_info.url)
    destination = (
        cache_dir / f"preview_{key}{ext}"
        if stream_info.is_preview
        else cache_dir / f"{key}{ext}"
    )

    protected_paths: set[Path] = set()

    def _protect(path: Path) -> None:
        if path not in protected_paths:
            _protect_cache_path(path)
            protected_paths.add(path)

    _protect(destination)
    try:
        try:
            saved_path, is_preview = await asyncio.wait_for(
                _download_audio_to_cache(
                    cleaned_track_id,
                    stream_info,
                    destination,
                    allow_url_refresh=from_cache,
                    cache_key=key,
                    protect_path=_protect,
                    total_timeout=_AUDIO_DOWNLOAD_TIMEOUT_SECONDS,
                ),
                timeout=_AUDIO_DOWNLOAD_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError as exc:
            raise AudioServiceError(
                f"Превышен общий лимит времени скачивания для {cleaned_track_id!r}"
            ) from exc

        _protect(saved_path)
        detected_mt = await _run_in_io_pool(
            _detect_file_media_type_sync, saved_path
        )
        with _audio_cache_meta_lock:
            _audio_cache_media_types[saved_path] = detected_mt
            if not is_preview:
                _audio_cache_index[cleaned_track_id] = saved_path
        await _run_in_io_pool(_audio_cache_prune_sync, saved_path)
        return saved_path
    finally:
        for path in protected_paths:
            _unprotect_cache_path(path)


async def get_cached_audio_file(track_id: str) -> Path:
    """Return a local, fully downloaded copy of the track's audio with single-flight coalescing."""
    cleaned_track_id = str(track_id or "").strip()
    if not cleaned_track_id:
        raise ValueError("track_id is required")

    if _is_shutting_down():
        raise AudioServiceError(
            f"Сервер завершает работу, скачивание {cleaned_track_id!r} прервано"
        )

    key = _audio_cache_key(cleaned_track_id)
    loop = asyncio.get_running_loop()
    flight_key = (loop, cleaned_track_id)

    with _audio_download_lock:
        active_flight = _audio_download_inflight.get(flight_key)
        has_active_flight = (
            active_flight is not None
            and not active_flight.cancelled
            and not active_flight.task.done()
        )

    if not has_active_flight:
        _, existing = await _run_in_io_pool(
            _find_cached_audio_sync, cleaned_track_id, key
        )
        if existing is not None:
            return existing

    with _audio_download_lock:
        flight = _audio_download_inflight.get(flight_key)
        if flight is None or flight.cancelled or flight.task.done():
            task = asyncio.create_task(
                _download_and_cache_audio_flight(cleaned_track_id, key),
                name=f"audio-cache:{key[:8]}",
            )
            flight = _AudioDownloadFlight(task=task, waiters=0)
            _audio_download_inflight[flight_key] = flight

            def _cleanup(
                done_task: asyncio.Task[Path],
                entry_key: tuple[asyncio.AbstractEventLoop, str] = flight_key,
                entry_flight: _AudioDownloadFlight = flight,
            ) -> None:
                with _audio_download_lock:
                    if _audio_download_inflight.get(entry_key) is entry_flight:
                        _audio_download_inflight.pop(entry_key, None)
                if not done_task.cancelled():
                    done_task.exception()

            task.add_done_callback(_cleanup)
        flight.waiters += 1

    try:
        try:
            return await asyncio.shield(flight.task)
        except asyncio.CancelledError:
            current_task = asyncio.current_task()
            if current_task is not None and current_task.cancelling() > 0:
                raise
            raise AudioServiceError(
                f"Скачивание аудио для {cleaned_track_id!r} прервано"
            ) from None
    finally:
        task_to_cancel: asyncio.Task[Path] | None = None
        with _audio_download_lock:
            flight.waiters = max(0, flight.waiters - 1)
            if (
                flight.waiters == 0
                and not flight.cancelled
                and not flight.task.done()
            ):
                flight.cancelled = True
                if _audio_download_inflight.get(flight_key) is flight:
                    _audio_download_inflight.pop(flight_key, None)
                task_to_cancel = flight.task
        if task_to_cancel is not None:
            task_to_cancel.cancel()