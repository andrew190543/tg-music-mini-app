"""Per-process admission control for the API, independent of audio response size."""

import asyncio
import math
import os
import time
from collections import OrderedDict, deque
from collections.abc import Callable

from fastapi import HTTPException, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_IMPORT_PATHS = {"/api/favorites/import", "/api/favorites/import/preview"}
_BODY_TIMEOUT_SECONDS = 30


def _positive_int(name: str, default: int) -> int:
    value = int(os.getenv(name) or default)
    if value < 1:
        raise ValueError(f"{name} must be positive")
    return value


class RequestLimits:
    """Sliding windows shared by all aliases of a route in one app instance."""

    MAX_BUCKETS = 4096
    WINDOW = 60

    def __init__(self) -> None:
        self.max_in_flight = _positive_int("API_MAX_IN_FLIGHT", 64)
        self.per_minute = {
            "api": _positive_int("API_REQUESTS_PER_MINUTE", 900),
            "search": 30,
            "import": 60,
            "wave": 20,
            "listening": 120,
            "stream": 60,
            "download": 40,
            "bulk": 6,
            "trending": 60,
            "thumb": 600,
        }
        self._hits: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()

    def check(self, request: Request, group: str) -> None:
        key = (request.state.rate_key, group)
        now = time.monotonic()
        bucket = self._hits.get(key)
        if bucket is None:
            if len(self._hits) >= self.MAX_BUCKETS:
                self._hits.popitem(last=False)
            bucket = self._hits[key] = deque()
        self._hits.move_to_end(key)
        while bucket and bucket[0] <= now - self.WINDOW:
            bucket.popleft()
        if len(bucket) >= self.per_minute[group]:
            retry = max(1, math.ceil(bucket[0] + self.WINDOW - now))
            raise HTTPException(429, "Too many requests", headers={"Retry-After": str(retry)})
        bucket.append(now)


class ApiGuard:
    """Keep admission and body limits outside FastAPI's JSON parser."""

    def __init__(self, app: ASGIApp, limits: RequestLimits, identity: Callable[[Request], str]):
        self.app = app
        self.limits = limits
        self.identity = identity
        self.active = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        # A browser import is split into batches of up to 100 tracks.
        is_import = scope["path"].rstrip("/") in _IMPORT_PATHS
        max_bytes = 2 * 1024 * 1024 if is_import else 128 * 1024
        try:
            if self.active >= self.limits.max_in_flight:
                raise HTTPException(503, "API busy", headers={"Retry-After": "2"})
            request.state.rate_key = self.identity(request)
            self.limits.check(request, "api")
            length = request.headers.get("content-length")
            if length is not None:
                if not length.isascii() or not length.isdigit() or len(length) > 20:
                    raise HTTPException(400, "Invalid Content-Length")
                if int(length) > max_bytes:
                    raise HTTPException(413, "Request body too large")
        except HTTPException as error:
            response = JSONResponse(
                {"detail": error.detail}, status_code=error.status_code, headers=error.headers
            )
            await response(scope, receive, send)
            return

        received = 0
        deadline = asyncio.get_running_loop().time() + _BODY_TIMEOUT_SECONDS

        async def bounded_receive() -> Message:
            nonlocal received
            try:
                async with asyncio.timeout_at(deadline):
                    message = await receive()
            except TimeoutError:
                raise HTTPException(408, "Request body timeout") from None
            received += len(message.get("body", b""))
            if received > max_bytes:
                raise HTTPException(413, "Request body too large")
            return message

        # Do not buffer GET/Range responses or time out long-lived audio streams.
        self.active += 1
        try:
            reader = bounded_receive if scope["method"] in {"POST", "PUT", "PATCH"} else receive
            await self.app(scope, reader, send)
        finally:
            self.active -= 1
