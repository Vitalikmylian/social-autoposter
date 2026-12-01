"""Value objects shared by the pipeline."""

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit


def http_url(value: str, *, base: str = "") -> str:
    """Resolve and normalize an HTTP(S) URL while preserving path and query."""
    value = value.strip()
    if not value or len(value) > 2048 or re.search(r'[\s\x00-\x1f\x7f\ud800-\udfff<>"\\]', value):
        raise ValueError("invalid HTTP(S) URL")
    try:
        parts = urlsplit(urljoin(base, value))
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            raise ValueError
        hostname = parts.hostname.encode("idna").decode("ascii")
        host = f"[{hostname}]" if ":" in hostname else hostname
        port = parts.port
    except (ValueError, UnicodeError):
        raise ValueError("invalid HTTP(S) URL") from None
    default_port = 443 if parts.scheme == "https" else 80
    authority = f"{host}:{port}" if port is not None and port != default_port else host
    url = urlunsplit((parts.scheme, authority, parts.path or "/", parts.query, ""))
    if len(url) > 2048:
        raise ValueError("invalid HTTP(S) URL")
    return url


def _normalized(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def clean_text(text: str) -> str:
    return " ".join(re.sub(r"[\x00-\x1f\x7f\ud800-\udfff]", " ", text).split())


@dataclass(frozen=True)
class Article:
    url: str
    title: str
    body: str
    published_at: str | None = None

    @property
    def content_hash(self) -> str:
        body = _normalized(self.body)
        key = f"content\0{_normalized(self.title)}\0{body}" if body else f"url\0{self.url}"
        return hashlib.sha256(key.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class FormattedPost:
    telegram_html: str
    short_text: str
