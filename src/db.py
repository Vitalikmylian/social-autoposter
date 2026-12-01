"""SQLite state transitions and exclusive delivery claims."""

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from .models import Article, FormattedPost

_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    content_hash TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    source_published_at TEXT,
    status TEXT NOT NULL DEFAULT 'NEW'
        CHECK (status IN ('NEW', 'FORMATTED', 'PUBLISHED', 'FAILED')),
    telegram_html TEXT,
    short_text TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL DEFAULT ({_NOW}),
    updated_at TEXT NOT NULL DEFAULT ({_NOW}),
    published_at TEXT
);
CREATE INDEX IF NOT EXISTS posts_status_idx ON posts (status, id);

CREATE TABLE IF NOT EXISTS deliveries (
    post_id INTEGER NOT NULL REFERENCES posts (id),
    channel TEXT NOT NULL,
    destination TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (state IN ('PENDING', 'SENDING', 'SENT', 'FAILED', 'UNCERTAIN')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    receipt TEXT,
    last_error TEXT,
    updated_at TEXT NOT NULL DEFAULT ({_NOW}),
    PRIMARY KEY (post_id, channel)
);
CREATE INDEX IF NOT EXISTS deliveries_state_idx ON deliveries (state, post_id);

CREATE TABLE IF NOT EXISTS delivery_cooldowns (
    channel TEXT NOT NULL,
    destination TEXT NOT NULL,
    until_timestamp REAL NOT NULL,
    PRIMARY KEY (channel, destination)
);
"""

_READY = """
    d.state = 'PENDING' AND NOT EXISTS (
        SELECT 1 FROM delivery_cooldowns AS c
        WHERE c.channel = d.channel AND c.destination = d.destination
          AND c.until_timestamp > ?
    )
"""


@dataclass(frozen=True)
class Delivery:
    post_id: int
    channel: str
    destination: str
    url: str
    title: str
    content_hash: str
    post: FormattedPost


class Store:
    def __init__(self, path: str | Path):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, timeout=15)
        self.connection.row_factory = sqlite3.Row
        try:
            self.connection.execute("PRAGMA journal_mode = WAL")
            self.connection.execute("PRAGMA synchronous = FULL")
            self.connection.execute("PRAGMA foreign_keys = ON")
            self.connection.executescript(_SCHEMA)
        except sqlite3.Error:
            self.connection.close()
            raise

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.connection.close()

    def ingest(self, articles: list[Article]) -> int:
        with self.connection:
            cursor = self.connection.executemany(
                """
                INSERT INTO posts (url, content_hash, title, body, source_published_at)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
                """,
                [(a.url, a.content_hash, a.title, a.body, a.published_at) for a in articles],
            )
        return cursor.rowcount

    def new_posts(self) -> list[tuple[int, Article]]:
        rows = self.connection.execute(
            "SELECT id, url, title, body, source_published_at FROM posts WHERE status = 'NEW' ORDER BY id"
        )
        return [
            (row["id"], Article(row["url"], row["title"], row["body"], row["source_published_at"]))
            for row in rows
        ]

    def record_format_error(self, post_id: int, error: str, *, retryable: bool) -> None:
        with self.connection:
            self.connection.execute(
                f"""
                UPDATE posts SET status = ?, last_error = ?, updated_at = {_NOW}
                WHERE id = ? AND status = 'NEW'
                """,
                ("NEW" if retryable else "FAILED", error, post_id),
            )

    def save_formatted(self, post_id: int, post: FormattedPost, destinations: dict[str, str]) -> bool:
        if not destinations:
            raise ValueError("at least one publishing destination is required")
        with self.connection:
            cursor = self.connection.execute(
                f"""
                UPDATE posts SET status = 'FORMATTED', telegram_html = ?, short_text = ?,
                    last_error = NULL, updated_at = {_NOW}
                WHERE id = ? AND status = 'NEW'
                """,
                (post.telegram_html, post.short_text, post_id),
            )
            if cursor.rowcount == 0:
                return False
            self.connection.executemany(
                "INSERT INTO deliveries (post_id, channel, destination) VALUES (?, ?, ?)",
                [(post_id, channel, destination) for channel, destination in destinations.items()],
            )
        return True

    def ready_deliveries(self) -> list[Delivery]:
        rows = self.connection.execute(
            f"""
            SELECT d.post_id, d.channel, d.destination, p.url, p.title, p.content_hash,
                p.telegram_html, p.short_text
            FROM deliveries AS d JOIN posts AS p ON p.id = d.post_id
            WHERE {_READY} ORDER BY d.post_id, d.channel
            """,
            (time.time(),),
        )
        return [
            Delivery(
                row["post_id"], row["channel"], row["destination"], row["url"], row["title"],
                row["content_hash"], FormattedPost(row["telegram_html"], row["short_text"]),
            )
            for row in rows
        ]

    def claim(self, delivery: Delivery) -> bool:
        # A committed claim is never reclaimed automatically. A crash may have
        # occurred after the destination accepted the request.
        with self.connection:
            cursor = self.connection.execute(
                f"""
                UPDATE deliveries AS d SET state = 'SENDING', attempt_count = attempt_count + 1,
                    last_error = NULL, updated_at = {_NOW}
                WHERE post_id = ? AND channel = ? AND destination = ? AND {_READY}
                """,
                (delivery.post_id, delivery.channel, delivery.destination, time.time()),
            )
        return cursor.rowcount == 1

    def defer(self, delivery: Delivery, retry_after: int, error: str) -> None:
        with self.connection:
            self._update_claim(delivery, "PENDING", error=error)
            self.connection.execute(
                """
                INSERT INTO delivery_cooldowns (channel, destination, until_timestamp)
                VALUES (?, ?, ?) ON CONFLICT (channel, destination) DO UPDATE SET
                    until_timestamp = max(until_timestamp, excluded.until_timestamp)
                """,
                (delivery.channel, delivery.destination, time.time() + retry_after),
            )

    def finish(
        self, delivery: Delivery, state: str, *, receipt: str | None = None, error: str | None = None
    ) -> None:
        if state not in {"SENT", "FAILED", "UNCERTAIN"}:
            raise ValueError("invalid terminal delivery state")
        with self.connection:
            self._update_claim(delivery, state, receipt=receipt, error=error)
            states = {
                row["state"]
                for row in self.connection.execute(
                    "SELECT state FROM deliveries WHERE post_id = ?", (delivery.post_id,)
                )
            }
            if states == {"SENT"}:
                status = "PUBLISHED"
            elif states.isdisjoint({"PENDING", "SENDING"}):
                status = "FAILED"
            else:
                status = "FORMATTED"
            self.connection.execute(
                f"""
                UPDATE posts SET status = ?, updated_at = {_NOW},
                    published_at = CASE WHEN ? = 'PUBLISHED' THEN {_NOW} END
                WHERE id = ?
                """,
                (status, status, delivery.post_id),
            )

    def _update_claim(
        self, delivery: Delivery, state: str, *, receipt: str | None = None, error: str | None = None
    ) -> None:
        cursor = self.connection.execute(
            f"""
            UPDATE deliveries SET state = ?, receipt = ?, last_error = ?, updated_at = {_NOW}
            WHERE post_id = ? AND channel = ? AND destination = ? AND state = 'SENDING'
            """,
            (state, receipt, error, delivery.post_id, delivery.channel, delivery.destination),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("delivery claim is missing")
