from __future__ import annotations

import io
import json
from urllib.error import URLError

import diagnose


class _FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._stream = io.BytesIO(body)

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args) -> bool:
        return False


def test_check_tunnel_recognizes_redesigned_index_html(monkeypatch):
    html = b"<!doctype html><html><head><title>\xd0\x9c\xd1\x83\xd0\xb7\xd1\x8b\xd0\xba\xd0\xb0</title></head></html>"
    monkeypatch.setattr(
        diagnose.urllib.request,
        "urlopen",
        lambda req, timeout=15.0: _FakeResponse(200, html),
    )

    result = diagnose.check_tunnel("https://example.trycloudflare.com")

    assert not result.errors
    assert not result.warnings
    assert result.details == ["https://example.trycloudflare.com/app/ -> 200"]


def test_check_telegram_menu_accepts_app_trailing_slash_and_masks_token(
    tmp_path, monkeypatch
):
    env_file = tmp_path / ".env"
    env_file.write_text('BOT_TOKEN="123456:SECRET_TOKEN"\n', encoding="utf-8")
    monkeypatch.setattr(diagnose, "ENV_PATH", env_file)

    payload = json.dumps(
        {
            "ok": True,
            "result": {
                "type": "web_app",
                "text": "Плеер",
                "web_app": {"url": "https://example.trycloudflare.com/app/?v=abc123"},
            },
        }
    ).encode("utf-8")

    class _FakeOpener:
        def __init__(self, exc: Exception | None = None) -> None:
            self.exc = exc

        def open(self, url: str, timeout: float = 10.0):
            if self.exc is not None:
                raise self.exc
            return _FakeResponse(200, payload)

    monkeypatch.setattr(
        diagnose.urllib.request,
        "build_opener",
        lambda *handlers: _FakeOpener(),
    )
    ok_res = diagnose.check_telegram_menu()
    assert not ok_res.errors
    assert not ok_res.warnings
    assert "[tail OK]" in ok_res.details[0]

    monkeypatch.setattr(
        diagnose.urllib.request,
        "build_opener",
        lambda *handlers: _FakeOpener(
            URLError("failed for https://api.telegram.org/bot123456:SECRET_TOKEN/getChatMenuButton")
        ),
    )
    err_res = diagnose.check_telegram_menu()
    assert err_res.errors
    assert "SECRET_TOKEN" not in err_res.errors[0]
    assert "<BOT_TOKEN>" in err_res.errors[0]
