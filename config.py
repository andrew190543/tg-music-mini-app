"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"

load_dotenv(ENV_PATH)
_ENV_FILE_KEYS = frozenset(dotenv_values(ENV_PATH))

DEFAULT_DB_PATH = "data/music.db"
DEFAULT_PORT = 8080
YTMUSIC_LANGUAGE_DEFAULT = "en"
YTMUSIC_CHART_COUNTRY_DEFAULT = "RU"
_DISABLED_PROXY_VALUES = frozenset({"none", "off", "direct", "false", "0"})


def _reread_env_value(key: str, default: str = "") -> str:
    """Return the current value of ``key`` from `.env` or `os.environ`."""
    try:
        values = dotenv_values(ENV_PATH)
    except Exception:
        values = {}
    if key in values and values[key] is not None:
        return str(values[key] or "")
    if key in _ENV_FILE_KEYS:
        return default
    return os.getenv(key, default)


@dataclass(frozen=True)
class Settings:
    """Runtime settings shared by the bot and the API."""

    bot_token: str
    webapp_url: str
    host: str
    port: int
    db_path: Path
    log_level: str
    proxy_url: str = ""
    bot_proxy_url: str = ""

    @property
    def bot_enabled(self) -> bool:
        """The bot is started only when a real-looking token is configured."""
        return bool(self.bot_token) and ":" in self.bot_token


def get_webapp_url() -> str:
    """Return the current ``WEBAPP_URL`` reread from ``.env`` on each call."""
    return _reread_env_value("WEBAPP_URL").strip().strip("\"'").rstrip("/")


def get_bot_token() -> str:
    """Return the current ``BOT_TOKEN`` reread from ``.env`` on each call."""
    return _reread_env_value("BOT_TOKEN").strip().strip("\"'")


def get_host() -> str:
    return _reread_env_value("HOST", "0.0.0.0").strip() or "0.0.0.0"


def get_auth_mode() -> str:
    """Return ``AUTH_MODE`` as ``auto`` (default) or ``off``."""
    raw = _reread_env_value("AUTH_MODE").strip().lower()
    return raw if raw in {"auto", "off"} else "auto"


def wave_comparison_enabled() -> bool:
    return _reread_env_value("WAVE_COMPARE").strip() == "1"


def get_proxy_url() -> str:
    """Return explicit proxy URL from ``YTDLP_PROXY`` or ``PROXY_URL``."""
    for key in ("YTDLP_PROXY", "PROXY_URL", "HTTPS_PROXY", "HTTP_PROXY"):
        val = _reread_env_value(key).strip().strip("\"'")
        if not val:
            continue
        if val.lower() in _DISABLED_PROXY_VALUES:
            return ""
        return val if "://" in val else f"http://{val}"
    return ""


def read_explicit_proxy_env() -> tuple[bool, str]:
    """Return ``(is_set, proxy_url)`` from environment variables or ``.env``."""
    try:
        env_values = dotenv_values(ENV_PATH)
    except Exception:
        env_values = {}

    for var_name in (
        "YTDLP_PROXY",
        "PROXY_URL",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        raw = os.environ.get(var_name)
        if raw is None or not raw.strip():
            file_val = env_values.get(var_name)
            if file_val is not None:
                raw = str(file_val or "")
            elif var_name in _ENV_FILE_KEYS:
                raw = ""
            else:
                raw = os.getenv(var_name, "")
        if raw is not None and raw.strip():
            explicit = raw.strip().strip("\"'")
            if explicit.lower() in _DISABLED_PROXY_VALUES:
                return True, ""
            return True, explicit if "://" in explicit else f"http://{explicit}"
    return False, ""


def get_ytmusic_language() -> str:
    """Return the active YouTube Music UI language code."""
    return (
        _reread_env_value("YTMUSIC_LANGUAGE", YTMUSIC_LANGUAGE_DEFAULT)
        .strip()
        .strip("\"'")
        or YTMUSIC_LANGUAGE_DEFAULT
    )


def get_ytmusic_chart_country() -> str:
    """Return the ISO 3166-1 Alpha-2 country code for YTMusic charts."""
    return (
        _reread_env_value(
            "YTMUSIC_CHART_COUNTRY", YTMUSIC_CHART_COUNTRY_DEFAULT
        )
        .strip()
        .strip("\"'")
        .upper()
        or YTMUSIC_CHART_COUNTRY_DEFAULT
    )


def get_bot_proxy_url() -> str:
    """Return the normalized proxy URL for Telegram Bot API requests."""
    for key in (
        "BOT_PROXY",
        "TELEGRAM_PROXY",
        "PROXY_URL",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "YTDLP_PROXY",
    ):
        val = _reread_env_value(key).strip().strip("\"'")
        if not val:
            continue
        if val.lower() in _DISABLED_PROXY_VALUES:
            return ""
        return val if "://" in val else f"http://{val}"
    return ""


def load_settings() -> Settings:
    """Read settings from the environment, applying safe defaults."""
    bot_token = get_bot_token()
    webapp_url = get_webapp_url()
    proxy_url = get_proxy_url()
    bot_proxy_url = get_bot_proxy_url()

    if proxy_url and not os.environ.get("YTDLP_PROXY"):
        os.environ["YTDLP_PROXY"] = proxy_url

    raw_port = _reread_env_value("PORT", str(DEFAULT_PORT)).strip() or str(
        DEFAULT_PORT
    )
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ValueError(f"PORT must be an integer, got {raw_port!r}") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"PORT must be between 1 and 65535, got {port}")

    raw_db_path = (
        _reread_env_value("DB_PATH", DEFAULT_DB_PATH).strip() or DEFAULT_DB_PATH
    )
    db_path = Path(raw_db_path)
    if not db_path.is_absolute():
        db_path = BASE_DIR / db_path

    log_level = _reread_env_value("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    host = get_host()

    return Settings(
        bot_token=bot_token,
        webapp_url=webapp_url,
        host=host,
        port=port,
        db_path=db_path,
        log_level=log_level,
        proxy_url=proxy_url,
        bot_proxy_url=bot_proxy_url,
    )
