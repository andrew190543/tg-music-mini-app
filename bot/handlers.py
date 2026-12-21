"""Telegram bot handlers: /start, the Mini App button and the chat menu button."""

from __future__ import annotations

import html
import logging
from collections.abc import Callable
from urllib.parse import urlsplit

from aiogram import Bot, Router
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)

from backend.frontend import load_frontend

logger = logging.getLogger(__name__)

PLAYER_BUTTON_TEXT = "🎧 Открыть плеер"
MENU_BUTTON_TEXT = "Плеер"

WebAppUrlSource = str | Callable[[], str]

# Chat scope -> URL of the last MenuButtonWebApp successfully acknowledged
# by Telegram. ``None`` is the default (all chats) scope. Until the URL
# changes (e.g. the tunnel moved), ``set_chat_menu_button`` is not repeated:
# it costs an API round-trip on every ``/start`` otherwise.
_installed_menu_urls: dict[int | None, str] = {}


def reset_menu_button_cache() -> None:
    """Forget cached menu-button installs (used by tests and diagnostics)."""
    _installed_menu_urls.clear()


def _current_webapp_url(source: WebAppUrlSource) -> str:
    """Resolve either a constant URL or a callable rereading ``.env``."""
    return (source() if callable(source) else source).strip().rstrip("/")


def build_player_url(webapp_url: str) -> str | None:
    """Return the public Mini App URL, adding the ``/app/`` suffix when needed.

    ``WEBAPP_URL`` is documented as a base HTTPS URL. Telegram only accepts
    HTTPS URLs for WebApp buttons, so plain-HTTP values are rejected.

    The path must end with a trailing slash (``/app/``). The devtunnel relay
    misdirects the ``/app`` → ``/app/`` slash redirect to ``localhost:8080``
    once the phishing-protection cookie is set, which breaks the first Mini
    App open in a browser that replays the original request on reload.
    Pointing the button straight at ``/app/`` skips the redirect entirely.
    """
    url = (webapp_url or "").strip().rstrip("/")
    if not url.lower().startswith("https://"):
        return None

    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    if not path.lower().endswith("/app"):
        path += "/app"
    revision, _ = load_frontend()
    query = f"{parts.query}&" if parts.query else ""
    return parts._replace(path=f"{path}/", query=f"{query}v={revision}").geturl()


def build_player_keyboard(webapp_url: str) -> InlineKeyboardMarkup | None:
    """Create a WebApp keyboard when a public HTTPS URL is configured."""
    url = build_player_url(webapp_url)
    if url is None:
        return None

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=PLAYER_BUTTON_TEXT,
                    web_app=WebAppInfo(url=url),
                )
            ]
        ]
    )


def build_menu_button(webapp_url: str) -> MenuButtonWebApp | None:
    """Create the persistent chat menu button shown next to the input field."""
    url = build_player_url(webapp_url)
    if url is None:
        return None

    return MenuButtonWebApp(
        text=MENU_BUTTON_TEXT,
        web_app=WebAppInfo(url=url),
    )


async def configure_menu_button(
    bot: Bot,
    webapp_url: str,
    chat_id: int | None = None,
) -> bool:
    """Install ``MenuButtonWebApp`` for the requested chat (or all chats).

    Returns ``True`` when Telegram acknowledged the update (or when the same
    URL was already installed for this chat scope and the call was skipped).
    Configuration failures are logged but never stop the API or the polling
    loop.
    """
    menu_button = build_menu_button(webapp_url)
    if menu_button is None:
        logger.warning(
            "WEBAPP_URL не задан или не использует HTTPS — "
            "MenuButtonWebApp не установлена"
        )
        return False

    url = menu_button.web_app.url
    if _installed_menu_urls.get(chat_id) == url:
        return True

    try:
        if chat_id is None:
            await bot.set_chat_menu_button(menu_button=menu_button)
        else:
            await bot.set_chat_menu_button(
                chat_id=chat_id,
                menu_button=menu_button,
            )
    except Exception:
        logger.warning(
            "Не удалось установить MenuButtonWebApp", exc_info=True
        )
        return False

    _installed_menu_urls[chat_id] = url
    return True


async def refresh_known_menu_buttons(bot: Bot, webapp_url: str) -> bool:
    """Re-sync default and any previously configured per-chat menu buttons."""
    ok = await configure_menu_button(bot, webapp_url)
    for known_chat_id in list(_installed_menu_urls):
        if known_chat_id is not None:
            await configure_menu_button(bot, webapp_url, chat_id=known_chat_id)
    return ok


async def send_welcome(message: Message, webapp_url: str) -> None:
    """Send the welcome message and, when possible, the player button."""
    first_name = getattr(message.from_user, "first_name", None) or "друг"
    safe_name = html.escape(first_name)
    keyboard = build_player_keyboard(webapp_url)

    if keyboard is None:
        text = (
            f"🎧 <b>Привет, {safe_name}!</b>\n\n"
            "Плеер ещё не настроен: администратору нужно указать публичный "
            "HTTPS-адрес в <code>WEBAPP_URL</code> и перезапустить бота."
        )
    else:
        text = (
            f"🎧 <b>Привет, {safe_name}!</b>\n\n"
            "Здесь можно искать музыку, слушать её прямо в Telegram "
            "и сохранять любимые треки.\n\n"
            "Нажми кнопку ниже, чтобы открыть плеер."
        )

    await message.answer(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


def build_router(webapp_url: WebAppUrlSource) -> Router:
    """Create the bot router that rereads the Mini App URL on every ``/start``."""
    router = Router(name="start")

    @router.message(CommandStart())
    async def start_handler(message: Message) -> None:
        # Re-apply the menu button on demand: this heals setups where the
        # startup API call failed (for example after a temporary network
        # error). The per-chat URL cache makes repeated /start calls cheap.
        url = _current_webapp_url(webapp_url)
        bot = getattr(message, "bot", None)
        if bot is not None:
            installed = await configure_menu_button(
                bot, url, chat_id=message.chat.id
            )
            if installed:
                logger.info(
                    "Кнопка Mini App отправлена с актуальным URL: %s",
                    build_player_url(url),
                )
        await send_welcome(message, url)

    return router
