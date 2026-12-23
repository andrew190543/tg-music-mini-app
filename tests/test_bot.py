import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.types import MenuButtonWebApp

import main
from config import Settings
from backend.frontend import load_frontend
from bot.handlers import (
    build_menu_button,
    build_player_keyboard,
    build_player_url,
    configure_menu_button,
    refresh_known_menu_buttons,
    reset_menu_button_cache,
    send_welcome,
)


async def test_runtime_stops_get_updates_before_closing_bot_session(tmp_path, monkeypatch):
    settings = Settings(
        bot_token="123456:example", webapp_url="", host="127.0.0.1",
        port=8080, db_path=tmp_path / "shutdown.db", log_level="INFO",
    )
    bot = main.create_bot(settings.bot_token, proxy_url="off")
    started = asyncio.Event()
    events = []

    async def pending_request(bot, method, **kwargs):
        assert method.__api_method__ == "getUpdates"
        started.set()
        try:
            await asyncio.Future()
        finally:
            events.append("request finished")

    async def close_session():
        events.append("session closed")

    monkeypatch.setattr(main, "get_trending_page", AsyncMock(return_value={}))
    monkeypatch.setattr(main, "sync_menu_button", AsyncMock())
    monkeypatch.setattr(main, "create_bot", lambda *args: bot)
    monkeypatch.setattr(bot, "delete_webhook", AsyncMock())
    monkeypatch.setattr(bot, "me", AsyncMock(return_value=SimpleNamespace(
        username="test", full_name="test"
    )))
    monkeypatch.setattr(bot.session, "make_request", pending_request)
    monkeypatch.setattr(bot.session, "close", close_session)
    app = main.create_runtime_app(settings)
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(started.wait(), timeout=3)
    assert events == ["request finished", "session closed"]
    assert app.state.bot is None


def test_access_logs_omit_query_strings_and_keep_failures():
    access_filter = main._QuietProbeFilter()
    for path, status, visible in [
        ("/api/search?q=private", 200, True),
        ("/api/favorites?user_id=123456", 401, True),
        ("/.env", 404, True),
        ("/health", 200, False),
        ("/api/health", 503, True),
    ]:
        record = logging.LogRecord(
            "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
            ("local", "GET", path, "1.1", status), None,
        )
        assert access_filter.filter(record) is visible
        assert record.getMessage() == f'local - "GET {path.partition("?")[0]} HTTP/1.1" {status}'


class FakeMessage:
    def __init__(self, first_name: str = "Аня") -> None:
        self.from_user = SimpleNamespace(first_name=first_name)
        self.answer_args = None

    async def answer(self, text: str, **kwargs):
        self.answer_args = (text, kwargs)


class FakeBot:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.menu_button = None
        self.calls: list[tuple[MenuButtonWebApp | None, int | None]] = []

    async def set_chat_menu_button(self, menu_button=None, chat_id=None):
        self.calls.append((menu_button, chat_id))
        if self.error is not None:
            raise self.error
        self.menu_button = menu_button
        return True


@pytest.fixture(autouse=True)
def fresh_menu_button_cache():
    """The module-level cache is process-wide: isolate every test."""
    reset_menu_button_cache()
    yield
    reset_menu_button_cache()


def player_url(base="https://example.com"):
    revision, _ = load_frontend()
    return f"{base}/app/?v={revision}"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://example.com", "https://example.com/app/"),
        ("https://example.com/", "https://example.com/app/"),
        ("https://example.com/app", "https://example.com/app/"),
        ("https://example.com/app/", "https://example.com/app/"),
        ("https://example.com/base", "https://example.com/base/app/"),
        ("http://localhost:8000", None),
        ("", None),
    ],
)
def test_player_url_appends_app_suffix(raw, expected):
    revision, _ = load_frontend()
    assert build_player_url(raw) == (f"{expected}?v={revision}" if expected else None)


def test_player_keyboard_requires_https():
    assert build_player_keyboard("") is None
    assert build_player_keyboard("http://localhost:8080") is None

    keyboard = build_player_keyboard("https://example.com")
    assert keyboard is not None
    button = keyboard.inline_keyboard[0][0]
    assert button.text == "🎧 Открыть плеер"
    assert button.web_app.url == player_url()

    keyboard = build_player_keyboard("https://example.com/app")
    assert keyboard.inline_keyboard[0][0].web_app.url == player_url()


def test_menu_button_uses_webapp_url():
    assert build_menu_button("") is None
    assert build_menu_button("http://localhost") is None

    menu_button = build_menu_button("https://example.com")
    assert isinstance(menu_button, MenuButtonWebApp)
    assert menu_button.text == "Плеер"
    assert menu_button.web_app.url == player_url()


@pytest.mark.asyncio
async def test_configure_menu_button_installs_webapp_button():
    bot = FakeBot()

    installed = await configure_menu_button(bot, "https://example.com")

    assert installed is True
    assert isinstance(bot.menu_button, MenuButtonWebApp)
    assert bot.menu_button.web_app.url == player_url()


@pytest.mark.asyncio
async def test_configure_menu_button_skips_invalid_url():
    bot = FakeBot()

    installed = await configure_menu_button(bot, "http://localhost:8000")

    assert installed is False
    assert bot.menu_button is None


@pytest.mark.asyncio
async def test_configure_menu_button_survives_api_error():
    bot = FakeBot(error=RuntimeError("temporary Telegram error"))

    installed = await configure_menu_button(bot, "https://example.com")

    assert installed is False
    assert bot.menu_button is None


@pytest.mark.asyncio
async def test_same_url_is_installed_only_once():
    """Repeated /start with an unchanged URL must not re-call the API."""
    bot = FakeBot()

    first = await configure_menu_button(bot, "https://example.com")
    second = await configure_menu_button(bot, "https://example.com")

    assert first is True
    assert second is True
    assert len(bot.calls) == 1


@pytest.mark.asyncio
async def test_changed_url_is_installed_again():
    """A moved tunnel (new WEBAPP_URL) must reinstall the menu button."""
    bot = FakeBot()

    await configure_menu_button(bot, "https://old.example")
    await configure_menu_button(bot, "https://new.example")

    assert len(bot.calls) == 2
    assert bot.menu_button.web_app.url == player_url("https://new.example")


@pytest.mark.asyncio
async def test_failed_install_is_not_cached():
    """The healing behaviour stays intact: failures retry on next /start."""
    bot = FakeBot(error=RuntimeError("temporary Telegram error"))

    assert await configure_menu_button(bot, "https://example.com") is False
    bot.error = None
    assert await configure_menu_button(bot, "https://example.com") is True
    assert len(bot.calls) == 2


@pytest.mark.asyncio
async def test_cache_is_per_chat_scope():
    """The default (all chats) and per-chat scopes are cached separately."""
    bot = FakeBot()

    await configure_menu_button(bot, "https://example.com")
    await configure_menu_button(bot, "https://example.com", chat_id=42)
    await configure_menu_button(bot, "https://example.com", chat_id=42)

    assert len(bot.calls) == 2
    assert bot.calls[1] == (bot.calls[1][0], 42)
    assert bot.menu_button.web_app.url == player_url()


@pytest.mark.asyncio
async def test_nothing_logged_when_url_invalid():
    """Empty/HTTP WEBAPP_URL must never produce a `None/…` URL anywhere."""
    bot = FakeBot()

    installed = await configure_menu_button(bot, "")

    assert installed is False
    assert bot.calls == []
    assert build_player_url("") is None


@pytest.mark.asyncio
async def test_welcome_message_contains_player_button():
    message = FakeMessage("<Аня>")

    await send_welcome(message, "https://example.com/app")

    text, kwargs = message.answer_args
    assert "&lt;Аня&gt;" in text
    assert kwargs["parse_mode"] == ParseMode.HTML
    assert kwargs["reply_markup"] is not None
    assert kwargs["link_preview_options"].is_disabled is True


@pytest.mark.asyncio
async def test_welcome_message_explains_missing_webapp_url():
    message = FakeMessage()

    await send_welcome(message, "")

    text, kwargs = message.answer_args
    assert "WEBAPP_URL" in text
    assert kwargs["reply_markup"] is None


@pytest.mark.asyncio
async def test_create_bot_configures_http_proxy_session():
    bot = main.create_bot("123456:test-token", proxy_url="http://127.0.0.1:10809")
    try:
        assert isinstance(bot.session, main._HttpProxyAiohttpSession)
        client_session = await bot.session.create_session()
        assert client_session._default_proxy == "http://127.0.0.1:10809"
    finally:
        await bot.session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("scheme", ["socks5", "socks5h"])
async def test_create_bot_keeps_socks_proxy_instead_of_falling_back_to_direct(scheme):
    endpoint = "127.0.0.1:10808"
    bot = main.create_bot("123456:test-token", proxy_url=f"{scheme}://{endpoint}")
    try:
        assert bot.session.proxy == f"socks5://{endpoint}"
    finally:
        await bot.session.close()


@pytest.mark.asyncio
async def test_create_bot_skips_proxy_when_disabled():
    bot = main.create_bot("123456:test-token", proxy_url="none")
    try:
        assert type(bot.session) is AiohttpSession
    finally:
        await bot.session.close()


@pytest.mark.asyncio
async def test_refresh_known_menu_buttons_updates_default_and_chat_scopes():
    bot = FakeBot()

    await configure_menu_button(bot, "https://old.example")
    await configure_menu_button(bot, "https://old.example", chat_id=42)
    assert len(bot.calls) == 2

    ok = await refresh_known_menu_buttons(bot, "https://new.example")
    assert ok is True
    assert len(bot.calls) == 4
    assert bot.calls[2][1] is None
    assert bot.calls[2][0].web_app.url == player_url("https://new.example")
    assert bot.calls[3][1] == 42
    assert bot.calls[3][0].web_app.url == player_url("https://new.example")


@pytest.mark.asyncio
async def test_frontend_edit_updates_both_player_buttons(tmp_path, monkeypatch):
    for name in ("index.html", "style.css", "listening.js", "import.js", "app.js"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    monkeypatch.setattr("bot.handlers.load_frontend", lambda: load_frontend(tmp_path))
    bot = FakeBot()
    base = "https://example.com"
    await configure_menu_button(bot, base, chat_id=42)
    old_url = bot.menu_button.web_app.url
    (tmp_path / "style.css").write_text("body { color: red }", encoding="utf-8")
    await configure_menu_button(bot, base, chat_id=42)
    await configure_menu_button(bot, base, chat_id=42)
    assert len(bot.calls) == 2
    assert bot.menu_button.web_app.url != old_url
    keyboard = build_player_keyboard(base)
    assert keyboard.inline_keyboard[0][0].web_app.url == bot.menu_button.web_app.url
