"""Read recent entries from RSS/Atom feeds and JSON endpoints."""

import json
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from itertools import islice

import feedparser
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .models import Article, clean_text, http_url

USER_AGENT = "SocialAutoposter/1.0"
HTTP_TIMEOUT = (3.05, 15)
_MAX_FEED_BYTES = 5 * 1024 * 1024
_MAX_BODY_LENGTH = 16_000
_BLOCK = {"article", "blockquote", "br", "div", "h1", "h2", "h3", "li", "p", "section", "td"}


class FeedError(Exception):
    """A source could not be retrieved or parsed."""


class _PlainText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.suppressed = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in {"script", "style"}:
            self.suppressed += 1
        if not self.suppressed and tag in _BLOCK:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self.suppressed:
            self.suppressed -= 1
        if not self.suppressed and tag in _BLOCK:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self.suppressed:
            self.parts.append(data)


def _plain(value: str) -> str:
    parser = _PlainText()
    try:
        parser.feed(value)
        parser.close()
    except (AssertionError, ValueError):
        # Malformed markup can still have emitted useful text before the error.
        pass
    return clean_text("".join(parser.parts))


def _value(entry: dict, *names: str) -> str:
    for name in names:
        value = entry.get(name)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _date(value: str) -> str | None:
    if not value:
        return None
    try:
        date = datetime.fromisoformat(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
        except (ValueError, OverflowError):
            return None
    try:
        return (date if date.tzinfo else date.replace(tzinfo=UTC)).astimezone(UTC).isoformat()
    except (ValueError, OverflowError):
        return None


def _article(entry: dict, base: str, *, is_json: bool) -> Article | None:
    try:
        url = http_url(_value(entry, "url", "link", "external_url"), base=base)
    except ValueError:
        return None
    if is_json:
        cleaned_body = _value(entry, "content_text")
        if not cleaned_body:
            cleaned_body = _plain(
                _value(entry, "content_html", "content", "body", "summary", "description")
            )
    else:
        content = entry.get("content") or []
        cleaned_body = _plain(
            (content[0].get("value", "") if content else "")
            or _value(entry, "summary", "description")
        )
    title = _plain(_value(entry, "title", "name"))
    body = clean_text(cleaned_body)
    if not title and not body:
        return None
    published_at = _date(_value(entry, "published_at", "date_published", "published", "updated"))
    return Article(url, (title or body)[:300], body[:_MAX_BODY_LENGTH], published_at)


def _json_entries(raw: bytes) -> list:
    document = json.loads(raw)
    if isinstance(document, list):
        return document
    if isinstance(document, dict):
        for key in ("items", "articles", "results", "data"):
            if isinstance(document.get(key), list):
                return document[key]
    raise FeedError("expected a JSON array or a supported array field")


def _feed_entries(raw: bytes, base: str) -> list:
    feed = feedparser.parse(raw, response_headers={"content-location": base})
    if not feed.version or (feed.bozo and not feed.entries):
        raise FeedError("invalid RSS or Atom response")
    return feed.entries


def feed_session() -> requests.Session:
    session = requests.Session()
    adapter = HTTPAdapter(
        max_retries=Retry(
            total=3,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods={"GET"},
            respect_retry_after_header=False,
            raise_on_status=False,
        )
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers["User-Agent"] = USER_AGENT
    session.max_redirects = 5
    return session


def fetch(session: requests.Session, url: str, kind: str, limit: int) -> list[Article]:
    is_json = kind == "json"
    accept = "application/json" if is_json else "application/rss+xml, application/atom+xml, application/xml, text/xml"
    try:
        with session.get(url, headers={"Accept": accept}, timeout=HTTP_TIMEOUT, stream=True) as response:
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_content(chunk_size=32 * 1024):
                body.extend(chunk)
                if len(body) > _MAX_FEED_BYTES:
                    raise FeedError("source response exceeds 5 MiB")
            base = response.url
    except requests.HTTPError as exc:
        raise FeedError(f"source returned HTTP {exc.response.status_code}") from None
    except requests.RequestException as exc:
        raise FeedError(f"source request failed ({type(exc).__name__})") from None

    raw = bytes(body)
    try:
        entries = _json_entries(raw) if is_json else _feed_entries(raw, base)
    except (ValueError, RecursionError):
        raise FeedError("source response could not be parsed") from None
    articles = (
        article
        for entry in entries
        if isinstance(entry, dict)
        if (article := _article(entry, base, is_json=is_json)) is not None
    )
    return list(islice(articles, limit))
