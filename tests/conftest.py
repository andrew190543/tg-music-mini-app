"""Shared pytest fixtures.

Isolate the API from the developer's .env. Tests using plain user IDs opt
into local development mode by default. Auth tests override these settings.
"""

from __future__ import annotations

import pytest

from backend import api as api_module


@pytest.fixture(autouse=True)
def force_fallback_auth(monkeypatch):
    """Make the API run in fallback mode (no bot token) for every test."""
    monkeypatch.setattr(api_module, "get_bot_token", lambda: "")
    monkeypatch.setattr(api_module, "get_auth_mode", lambda: "off")
    monkeypatch.setattr(api_module, "get_host", lambda: "127.0.0.1")
    monkeypatch.setattr(api_module, "get_webapp_url", lambda: "")
