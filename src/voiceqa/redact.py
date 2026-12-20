"""Keep secrets out of everything voiceqa stores, logs or returns."""

import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REDACTED = "[REDACTED]"

# Matched against the lowercased name with everything but letters and digits removed.
_SECRET_PARTS = (
    "token",
    "password",
    "passwd",
    "secret",
    "authorization",
    "cookie",
    "apikey",
    "dpop",
    "refresh",
    "credential",
    "privatekey",
    "signature",
    "sessionid",
)
_SECRET_NAMES = frozenset({"auth", "jwt", "otp", "pin", "sid", "key", "sig"})

_JWT = re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]*")
# A secret-named parameter inside free text, e.g. a URL in a console message.
_QUERY_PARAM = re.compile(r"([?&#;]([A-Za-z0-9_.-]+)=)[^&#\s\"\']+")
_AUTH_SCHEME = re.compile(r"\b(Bearer|Basic|DPoP)\s+[\w.~+/=-]{8,}", re.IGNORECASE)

# The current run's own credential values, in memory only. Shorter ones would mask ordinary text.
_MIN_SECRET = 4
_known: set[str] = set()


def remember_secrets(values: Iterable[str]) -> None:
    _known.update(v for v in values if len(v) >= _MIN_SECRET)


def forget_secrets() -> None:
    _known.clear()


def _mask_known(text: str) -> str:
    # Longest first, so a value that contains another is masked whole.
    for value in sorted(_known, key=len, reverse=True):
        text = text.replace(value, REDACTED)
    return text


def is_secret_key(name: str) -> bool:
    key = re.sub(r"[^a-z0-9]", "", name.lower())
    return key in _SECRET_NAMES or any(part in key for part in _SECRET_PARTS)


def redact_text(text: str) -> str:
    """Mask the run's credential values, JWTs and `Bearer`/`Basic`/`DPoP` credentials."""
    text = _mask_known(text)
    text = _AUTH_SCHEME.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
    text = _QUERY_PARAM.sub(
        lambda m: f"{m.group(1)}{REDACTED}" if is_secret_key(m.group(2)) else m.group(0), text
    )
    return _JWT.sub(REDACTED, text)


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {
        name: REDACTED if is_secret_key(name) else redact_text(value)
        for name, value in headers.items()
    }


def _redact_query(query: str) -> str:
    pairs = parse_qsl(query, keep_blank_values=True)
    redacted = [(k, REDACTED if is_secret_key(k) else redact_text(v)) for k, v in pairs]
    # Re-encoding changes escapes, so the original is kept when nothing was secret.
    return query if redacted == pairs else urlencode(redacted, safe="[]")


def redact_url(url: str) -> str:
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        # Unparseable (or already redacted userinfo): keep only what cannot hold a secret.
        head, sep, _rest = url.partition("?")
        head = re.sub(r"//[^/@]*@", "//", head)
        return redact_text(head) + (f"?{REDACTED}" if sep else "")
    netloc = parts.netloc
    if parts.password is not None:
        netloc = netloc.replace(f":{parts.password}@", f":{REDACTED}@", 1)
    query = _redact_query(parts.query) if parts.query else ""
    # OAuth implicit flow puts access_token in the fragment.
    fragment = _redact_query(parts.fragment) if "=" in parts.fragment else parts.fragment
    return urlunsplit((parts.scheme, netloc, parts.path, query, fragment))


def redact_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: REDACTED if is_secret_key(str(k)) else redact_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_json(v) for v in value]
    if isinstance(value, str):
        return redact_text(value)
    return value
