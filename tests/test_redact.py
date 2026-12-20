import base64
import json
import re
from collections.abc import Iterator
from urllib.parse import quote, quote_plus

import pytest

from voiceqa.redact import (
    REDACTED,
    is_secret_key,
    redact_headers,
    redact_json,
    redact_text,
    redact_url,
)

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl"


@pytest.mark.parametrize(
    "name",
    [
        "Authorization",
        "Proxy-Authorization",
        "Cookie",
        "Set-Cookie",
        "DPoP",
        "X-API-Key",
        "api_key",
        "apiKey",
        "access_token",
        "refreshToken",
        "client_secret",
        "password",
        "new_passwd",
        "X-CSRF-Token",
        "sessionId",
        "key",
        "auth",
        "X-Amz-Signature",
    ],
)
def test_secret_names(name: str) -> None:
    assert is_secret_key(name)


@pytest.mark.parametrize(
    "name", ["content-type", "accept", "author", "page", "keyboard", "sessions", "name"]
)
def test_ordinary_names(name: str) -> None:
    assert not is_secret_key(name)


def test_headers() -> None:
    headers = {
        "Authorization": "Bearer abc.def.ghi",
        "Cookie": "sid=1",
        "X-Debug": "Bearer 0123456789abcdef",
        "Content-Type": "application/json",
    }
    assert redact_headers(headers) == {
        "Authorization": REDACTED,
        "Cookie": REDACTED,
        "X-Debug": f"Bearer {REDACTED}",
        "Content-Type": "application/json",
    }


def test_text() -> None:
    assert redact_text(f"token is {JWT}!") == f"token is {REDACTED}!"
    assert redact_text("Basic dXNlcjpwYXNzd29yZA==") == f"Basic {REDACTED}"
    assert redact_text("DPoP eyJ0eXAiOiJkcG9wK2p3dCJ9") == f"DPoP {REDACTED}"
    assert redact_text("Basic plan saved") == "Basic plan saved"


def test_url_query_and_userinfo() -> None:
    url = "https://me:hunter2@shop.test/api/items?page=2&access_token=abc&q=a%20b"
    assert redact_url(url) == (
        f"https://me:{REDACTED}@shop.test/api/items?page=2&access_token={REDACTED}&q=a+b"
    )


def test_url_without_secrets_is_unchanged() -> None:
    url = "http://127.0.0.1:5173/api/items?q=a%20b&sort=-name"
    assert redact_url(url) == url
    assert redact_url("http://127.0.0.1/") == "http://127.0.0.1/"


def test_url_fragment_tokens() -> None:
    assert redact_url("https://app.test/cb#access_token=xyz&state=1") == (
        f"https://app.test/cb#access_token={REDACTED}&state=1"
    )
    assert redact_url("https://app.test/docs#section-2") == "https://app.test/docs#section-2"


def test_json_nested() -> None:
    body = {
        "user": {"name": "Ann", "password": "pw", "roles": ["admin"]},
        "tokens": [{"refresh_token": "r"}],
        "count": 3,
        "ok": True,
        "note": JWT,
        "items": [{"id": 1, "apiKey": "k"}],
    }
    assert redact_json(body) == {
        "user": {"name": "Ann", "password": REDACTED, "roles": ["admin"]},
        "tokens": REDACTED,
        "count": 3,
        "ok": True,
        "note": REDACTED,
        "items": [{"id": 1, "apiKey": REDACTED}],
    }


def test_redact_url_is_idempotent_and_never_raises() -> None:
    once = redact_url("https://u:pw@h.com/p?token=abc&x=1")
    assert "pw" not in once
    assert "abc" not in once
    twice = redact_url(once)
    assert "pw" not in twice
    assert "abc" not in twice
    assert redact_url("http://[oops?token=abc") == f"http://[oops?{REDACTED}"


def test_redact_text_masks_secret_params_in_embedded_urls() -> None:
    text = redact_text("callback https://h.com/cb?token=abc123&page=2 failed")
    assert "abc123" not in text
    assert "page=2" in text


def test_remembered_secrets_are_masked_until_forgotten() -> None:
    from voiceqa.redact import forget_secrets, remember_secrets

    remember_secrets(["hunter2pw", "abc", "hunter2pw-long"])
    try:
        assert redact_text("pw hunter2pw-long and hunter2pw, abc") == (
            f"pw {REDACTED} and {REDACTED}, abc"
        )
    finally:
        forget_secrets()
    assert redact_text("hunter2pw") == "hunter2pw"


PLANTED = "Pl4nted-s3cret!"


@pytest.fixture
def planted() -> Iterator[str]:
    from voiceqa.redact import forget_secrets, remember_secrets

    remember_secrets([PLANTED, "pin"])
    yield PLANTED
    forget_secrets()


def encoded_forms(value: str) -> list[str]:
    return [
        value,
        quote(value),
        quote(value, safe=""),
        re.sub(r"%[0-9A-F]{2}", lambda m: m[0].lower(), quote(value, safe="")),
        quote_plus(value),
        json.dumps(value)[1:-1],
        json.dumps(value, ensure_ascii=False)[1:-1],
    ]


@pytest.mark.parametrize("value", [PLANTED, 'a b/é"x\\y'])
def test_remembered_values_are_masked_in_every_encoding(value: str) -> None:
    from voiceqa.redact import forget_secrets, remember_secrets

    remember_secrets([value])
    try:
        for form in encoded_forms(value):
            assert redact_text(f"<{form}>") == f"<{REDACTED}>", form
    finally:
        forget_secrets()


def test_remembered_values_are_masked_in_urls_headers_and_json(planted: str) -> None:
    encoded = quote(planted, safe="")
    url = redact_url(f"http://ann:{encoded}@h/reset/{encoded}?q={quote_plus(planted)}#{planted}")
    assert url == f"http://ann:{REDACTED}@h/reset/{REDACTED}?q={REDACTED}#{REDACTED}"
    assert planted not in redact_url(f"http://h/p?{planted}=1")
    basic = base64.b64encode(f"ann:{planted}".encode()).decode()
    headers = redact_headers(
        {"X-Note": f"was {planted}", f"X-{planted}": "1", "Authorization": f"Basic {basic}"}
    )
    assert headers == {"X-Note": f"was {REDACTED}", f"X-{REDACTED}": "1", "Authorization": REDACTED}
    assert redact_text(f"X-Fwd: Basic {basic}") == f"X-Fwd: Basic {REDACTED}"
    assert redact_json({planted: [planted, {"note": encoded}], 1: "ok"}) == {
        REDACTED: [REDACTED, {"note": REDACTED}],
        1: "ok",
    }


def test_values_shorter_than_four_characters_are_not_remembered(planted: str) -> None:
    assert redact_text("pin spinning") == "pin spinning"
