"""Single-command entry point: FastAPI server + Telegram bot polling."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator
from urllib.parse import urlparse

import uvicorn
from aiohttp import ClientSession
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from fastapi import FastAPI

from backend.api import create_app
from backend.audio_service import (
    close_stream_client,
    get_trending_page,
    request_audio_service_shutdown,
    reset_audio_service_shutdown,
)
from backend.db import Database
from bot.handlers import (
    build_router,
    configure_menu_button,
    refresh_known_menu_buttons,
)
from config import Settings, get_bot_proxy_url, get_webapp_url, load_settings

logger = logging.getLogger(__name__)

QUIET_PATHS = ("/health", "/api/health")
POLLING_BACKOFF_MIN_SECONDS = 2.0
POLLING_BACKOFF_MAX_SECONDS = 60.0
MENU_SYNC_INTERVAL_SECONDS = 30.0


_DISABLED_PROXY_VALUES = frozenset({"none", "off", "direct", "false", "0"})


class _HttpProxyAiohttpSession(AiohttpSession):
    """AiohttpSession routing Bot API traffic via an HTTP proxy without aiohttp-socks."""

    def __init__(self, http_proxy: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http_proxy = http_proxy

    async def create_session(self) -> ClientSession:
        session = await super().create_session()
        if session._default_proxy != self._http_proxy:
            session._default_proxy = self._http_proxy
        return session


def _mask_proxy_url(proxy_url: str) -> str:
    """Strip embedded credentials before logging a proxy URL."""
    parsed = urlparse(proxy_url)
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return f"{parsed.scheme}://{host}" if parsed.scheme and host else proxy_url


def _build_bot_session(proxy_url: str | None) -> AiohttpSession | None:
    """Create an aiogram session configured for ``proxy_url`` when provided."""
    normalized = (proxy_url or "").strip().strip("\"'")
    if not normalized or normalized.lower() in _DISABLED_PROXY_VALUES:
        return None
    if "://" not in normalized:
        normalized = f"http://{normalized}"
    if normalized.lower().startswith(("http://", "https://")):
        return _HttpProxyAiohttpSession(normalized)
    if normalized.lower().startswith("socks5h://"):
        # python-socks resolves names via SOCKS5 by default but rejects the
        # socks5h scheme used by yt-dlp when both services share one proxy.
        normalized = "socks5://" + normalized[len("socks5h://"):]
    try:
        return AiohttpSession(proxy=normalized)
    except RuntimeError:
        logger.warning(
            "Telegram bot proxy %s requires aiohttp-socks; falling back to direct "
            "connection (use an http:// proxy such as http://127.0.0.1:10809).",
            _mask_proxy_url(normalized),
        )
        return None


def create_bot(token: str, proxy_url: str | None = None) -> Bot:
    """Create an aiogram Bot instance with HTML parse mode and optional proxy."""
    resolved_proxy = get_bot_proxy_url() if proxy_url is None else proxy_url
    session = _build_bot_session(resolved_proxy)
    kwargs: dict[str, Any] = {
        "token": token,
        "default": DefaultBotProperties(parse_mode=ParseMode.HTML),
    }
    if session is not None:
        kwargs["session"] = session
    return Bot(**kwargs)


def create_dispatcher(webapp_url: str | None = None) -> Dispatcher:
    """Create a Dispatcher wired with the /start router."""
    dispatcher = Dispatcher()
    dispatcher.include_router(
        build_router(webapp_url if webapp_url is not None else get_webapp_url)
    )
    return dispatcher


async def sync_menu_button(bot: Bot, webapp_url: str | None = None) -> bool:
    """Install the global MenuButtonWebApp for the bot."""
    url = webapp_url if webapp_url is not None else get_webapp_url()
    return await configure_menu_button(bot, url)


class _QuietProbeFilter(logging.Filter):
    """Keep routes and statuses, without logging personal queries or media URLs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not isinstance(record.args, tuple) or len(record.args) != 5:
            return True
        client, method, target, version, status = record.args
        path = target.partition("?")[0]
        record.args = (client, method, path, version, status)
        return not (method in ("GET", "HEAD") and path in QUIET_PATHS and status < 400)


async def _watch_menu_button(bot: Bot) -> None:
    """Periodically re-sync MenuButtonWebApp if WEBAPP_URL changed in .env."""
    while True:
        await asyncio.sleep(MENU_SYNC_INTERVAL_SECONDS)
        with contextlib.suppress(Exception):
            await refresh_known_menu_buttons(bot, get_webapp_url())


async def _run_bot_polling(
    settings: Settings, dispatcher: Dispatcher, app: FastAPI
) -> None:
    """Run aiogram polling in the background while the token is configured."""
    if not settings.bot_enabled:
        logger.warning(
            "BOT_TOKEN is not set in .env — FastAPI is running without "
            "Telegram bot polling."
        )
        return

    delay = POLLING_BACKOFF_MIN_SECONDS

    while True:
        bot = create_bot(settings.bot_token, settings.bot_proxy_url)
        app.state.bot = bot
        menu_watcher: asyncio.Task[None] | None = None
        try:
            await sync_menu_button(bot)
            await bot.delete_webhook(drop_pending_updates=True)
            delay = POLLING_BACKOFF_MIN_SECONDS
            proxy_note = (
                f", BOT_PROXY={_mask_proxy_url(settings.bot_proxy_url)}"
                if settings.bot_proxy_url
                else ""
            )
            logger.info(
                "Starting Telegram bot polling (WEBAPP_URL=%s%s)",
                get_webapp_url() or settings.webapp_url,
                proxy_note,
            )
            menu_watcher = asyncio.create_task(
                _watch_menu_button(bot), name="menu-button-watcher"
            )
            # The outer finally owns the session, including failures during startup.
            await dispatcher.start_polling(bot, handle_signals=False, close_bot_session=False)
            return
        except asyncio.CancelledError:
            logger.info("Telegram bot polling stopped")
            raise
        except Exception as exc:
            logger.warning(
                "Telegram bot polling failed (%s: %s); retrying in %.0fs. "
                "FastAPI stays online.",
                type(exc).__name__,
                exc,
                delay,
            )
        finally:
            if app.state.bot is bot:
                app.state.bot = None
            if menu_watcher is not None:
                menu_watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await menu_watcher
            with contextlib.suppress(Exception):
                await bot.session.close()

        await asyncio.sleep(delay)
        delay = min(delay * 2, POLLING_BACKOFF_MAX_SECONDS)


def build_lifespan(settings: Settings):
    """Create a FastAPI lifespan that owns SQLite and the bot polling task."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        reset_audio_service_shutdown()
        database = Database(settings.db_path)
        await database.connect()
        app.state.db = database
        app.state.bot = None

        warm_task = asyncio.create_task(
            get_trending_page(0, 20), name="trending-warmup"
        )
        dispatcher = create_dispatcher()
        bot_task = asyncio.create_task(
            _run_bot_polling(settings, dispatcher, app), name="telegram-bot-polling"
        )
        try:
            yield
        finally:
            request_audio_service_shutdown()
            warm_task.cancel()
            for task in list(getattr(app.state, "bulk_download_tasks", {}).values()):
                task.cancel()
            if not bot_task.done():
                # Directly cancelling start_polling leaves aiogram's getUpdates running.
                try:
                    await asyncio.wait_for(dispatcher.stop_polling(), timeout=5)
                except RuntimeError:
                    # The bot is still setting up, or waiting to reconnect.
                    bot_task.cancel()
                except asyncio.TimeoutError:
                    logger.warning("Telegram polling shutdown timed out")
                    bot_task.cancel()
            for task in list(getattr(app.state, "bulk_download_tasks", {}).values()):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await bot_task
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await warm_task
            await close_stream_client()
            await database.close()

    return lifespan


def create_runtime_app(settings: Settings | None = None) -> FastAPI:
    """Create the FastAPI application wired with the shared runtime lifespan."""
    resolved = settings or load_settings()
    return create_app(
        db_path=resolved.db_path,
        lifespan=build_lifespan(resolved),
        bind_host=resolved.host,
    )


class _GracefulServer(uvicorn.Server):
    """Uvicorn server that aborts in-flight audio downloads immediately on exit signal."""

    def handle_exit(self, sig: int, frame: Any) -> None:
        request_audio_service_shutdown()
        super().handle_exit(sig, frame)


def main() -> None:
    settings = load_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    # HTTPX INFO logs include full, temporary CDN URLs and their query strings.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").addFilter(_QuietProbeFilter())

    app = create_runtime_app(settings)
    if settings.host in {"0.0.0.0", "127.0.0.1", "localhost"}:
        logging.info("Mini App в браузере: http://127.0.0.1:%s/app/", settings.port)

    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        proxy_headers=True,
        server_header=False,
        forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1"),
        timeout_keep_alive=75,
        timeout_graceful_shutdown=15,
    )
    server = _GracefulServer(config)
    try:
        server.run()
    except KeyboardInterrupt:
        # Uvicorn replays SIGINT after the lifespan has finished.
        if not server.should_exit:
            raise


if __name__ == "__main__":
    main()
