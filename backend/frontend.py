"""Use the same Mini App revision for Telegram buttons and browser assets."""

import asyncio
import hashlib
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from config import BASE_DIR

FRONTEND_DIR = BASE_DIR / "frontend"
ASSETS = ("style.css", "listening.js", "import.js", "app.js")

# Telegram Web embeds the Mini App. The SDK injects theme styles and the
# player uses inline CSS variables, blob audio and HTTPS cover artwork.
PLAYER_CSP = "; ".join((
    "default-src 'self'",
    "base-uri 'none'",
    "object-src 'none'",
    "form-action 'self'",
    "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org",
    "script-src 'self' https://telegram.org/js/telegram-web-app.js "
    "https://unpkg.com/lucide@0.468.0/dist/umd/lucide.min.js",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com data:",
    "img-src 'self' https: blob: data:",
    "media-src 'self' blob: data:",
    "connect-src 'self' blob:",
))


class SecurityHeaders:
    """Set browser headers without buffering streaming responses."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "no-referrer"
                headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
            await send(message)

        await self.app(scope, receive, send_with_headers)


@lru_cache(maxsize=4)
def _read_frontend(directory: Path, _file_stats: tuple) -> tuple[str, str]:
    """Read frontend files once per edit across chat menu refreshes."""
    index = (directory / "index.html").read_bytes()
    digest = hashlib.sha256()
    digest.update(index)
    for name in ASSETS:
        digest.update((directory / name).read_bytes())
    revision = digest.hexdigest()[:16]
    page = index.decode("utf-8")
    for name in ASSETS:
        page = page.replace(f'"./{name}"', f'"./assets/{revision}/{name}"')
    return revision, page


def load_frontend(directory: Path = FRONTEND_DIR) -> tuple[str, str]:
    stats = [(directory / name).stat() for name in ("index.html", *ASSETS)]
    return _read_frontend(directory, tuple((s.st_mtime_ns, s.st_size) for s in stats))


class FrontendFiles(StaticFiles):
    """Refresh the entry page and keep old direct asset links working."""

    def __init__(self, directory: Path, *, auth_required: Callable[[], bool]) -> None:
        super().__init__(directory=directory, html=True)
        self.auth_required = auth_required

    def _index_page(self) -> str:
        _, page = load_frontend(Path(self.directory))
        if self.auth_required():
            return page.replace(
                "<head>", '<head>\n  <meta name="telegram-auth-required" content="1">', 1
            )
        return page

    async def get_response(self, path: str, scope: Scope) -> Response:
        if path in (".", "index.html") and scope["method"] in ("GET", "HEAD"):
            page = await asyncio.to_thread(self._index_page)
            return HTMLResponse(
                page,
                headers={"Cache-Control": "no-store", "Content-Security-Policy": PLAYER_CSP},
            )

        parts = Path(path).parts
        if len(parts) == 3 and parts[0] == "assets" and parts[2] in ASSETS:
            path = parts[2]
        response = await super().get_response(path, scope)
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers["Content-Security-Policy"] = PLAYER_CSP
        response.headers["Cache-Control"] = "no-cache"
        return response
