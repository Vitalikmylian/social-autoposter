"""Run a single pipeline pass or poll for articles until shutdown."""

import argparse
import json
import logging
import signal
import sqlite3
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from logging.handlers import WatchedFileHandler
from pathlib import Path
from urllib.parse import urlsplit

import requests
from openai import OpenAI

from .config import Settings
from .db import Store
from .fetcher import USER_AGENT, FeedError, feed_session, fetch
from .formatter import FormattingError, format_post
from .publisher import PublishResult

_LOG = logging.getLogger("autoposter")


@dataclass
class _Shutdown:
    requested: bool = False

    def wait(self, seconds: int) -> None:
        deadline = time.monotonic() + seconds
        while not self.requested:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 0.25))


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps({
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "event": record.getMessage(),
            **getattr(record, "fields", {}),
        })


def _configure_logging(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _LOG.setLevel(logging.INFO)
    _LOG.propagate = False
    for existing in _LOG.handlers[:]:
        _LOG.removeHandler(existing)
        existing.close()
    for handler in (logging.StreamHandler(sys.stdout), WatchedFileHandler(path, encoding="utf-8")):
        handler.setFormatter(_JsonFormatter())
        _LOG.addHandler(handler)


def _log(event: str, *, level: int = logging.INFO, **fields: object) -> None:
    _LOG.log(level, event, extra={"fields": fields})


def run_cycle(
    settings: Settings,
    store: Store,
    feeds: requests.Session,
    outgoing: requests.Session,
    client: OpenAI | None,
    stop: _Shutdown,
) -> int:
    dry_run = client is None
    counts = dict(fetched=0, ingested=0, formatted=0, sent=0, issues=0)
    for index, (kind, url) in enumerate(settings.sources, start=1):
        if stop.requested:
            break
        try:
            articles = fetch(feeds, url, kind, settings.items_per_feed)
        except FeedError as exc:
            counts["issues"] += 1
            _log(
                "feed_failed", level=logging.WARNING, source=index, kind=kind,
                host=urlsplit(url).hostname, error=str(exc),
            )
            continue
        counts["fetched"] += len(articles)
        counts["ingested"] += store.ingest(articles)

    destinations = {channel: publisher.destination for channel, publisher in settings.publishers.items()}
    if not stop.requested:
        for post_id, article in store.new_posts():
            if stop.requested:
                break
            try:
                formatted = format_post(article, client=client, model=settings.model)
            except FormattingError as exc:
                counts["issues"] += 1
                store.record_format_error(post_id, str(exc), retryable=exc.retryable)
                _log(
                    "format_failed", level=logging.WARNING, post_id=post_id,
                    retryable=exc.retryable, error=str(exc),
                )
                if exc.retryable:
                    break
                continue
            counts["formatted"] += store.save_formatted(post_id, formatted, destinations)

    if not stop.requested:
        for delivery in store.ready_deliveries():
            if stop.requested:
                break
            post_id, channel = delivery.post_id, delivery.channel
            publisher = settings.publishers.get(channel)
            if publisher is None or destinations[channel] != delivery.destination:
                counts["issues"] += 1
                _log("destination_unavailable", level=logging.WARNING, post_id=post_id, channel=channel)
                continue
            if not store.claim(delivery):
                continue
            if dry_run:
                _log("dry_run_preview", post_id=post_id, channel=channel, payload=publisher.payload(delivery))
                result = PublishResult("SENT", receipt="dry-run")
            else:
                _log("delivery_claimed", post_id=post_id, channel=channel)
                result = publisher.send(outgoing, delivery)

            if result.state == "PENDING":
                store.defer(delivery, result.retry_after, result.error or "rate limited")
                _log(
                    "delivery_deferred", level=logging.WARNING, post_id=post_id,
                    channel=channel, retry_after=result.retry_after, error=result.error,
                )
            else:
                store.finish(delivery, result.state, receipt=result.receipt, error=result.error)
                _log(
                    "delivery_finished",
                    level=logging.INFO if result.state == "SENT" else logging.ERROR,
                    post_id=post_id, channel=channel, state=result.state, error=result.error,
                )
            if result.state == "SENT":
                counts["sent"] += 1
            else:
                counts["issues"] += 1

    _log("cycle_finished", dry_run=dry_run, interrupted=stop.requested, **counts)
    return 1 if counts["issues"] else 0


def _interval(value: str) -> int:
    try:
        seconds = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("interval must be a positive number of seconds") from None
    if not 1 <= seconds < 2**31:
        raise argparse.ArgumentTypeError("interval must be from 1 to 2147483647 seconds")
    return seconds


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="run one pass (default)")
    mode.add_argument("--daemon", action="store_true", help="poll until SIGINT or SIGTERM")
    parser.add_argument("--interval", type=_interval, default=1800, help="seconds between daemon passes")
    parser.add_argument("--dry-run", action="store_true", help="use mock formatting and preview both publishers")
    args = parser.parse_args(argv)
    try:
        settings = Settings.from_env(dry_run=args.dry_run)
        _configure_logging(settings.log_path)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    stop = _Shutdown()

    def request_shutdown(signum: int, frame: object) -> None:
        stop.requested = True

    previous_handlers = {sig: signal.signal(sig, request_shutdown) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        with ExitStack() as stack:
            db_path = settings.db_path
            if args.dry_run:
                temp_dir = stack.enter_context(tempfile.TemporaryDirectory(prefix="autoposter-"))
                db_path = Path(temp_dir) / "posts.db"
            store = stack.enter_context(Store(db_path))
            feeds = stack.enter_context(feed_session())
            outgoing = stack.enter_context(requests.Session())
            outgoing.headers["User-Agent"] = USER_AGENT
            client = None
            if not args.dry_run:
                client = stack.enter_context(OpenAI(api_key=settings.api_key, timeout=30.0, max_retries=2))

            _log("service_started", dry_run=args.dry_run, daemon=args.daemon, sources=len(settings.sources))
            while not stop.requested:
                exit_code = run_cycle(settings, store, feeds, outgoing, client, stop)
                if not args.daemon:
                    return exit_code
                stop.wait(args.interval)
            _log("service_stopped")
            return 0
    except (OSError, sqlite3.Error) as exc:
        _log("service_failed", level=logging.ERROR, error=type(exc).__name__, detail=str(exc))
        return 1
    finally:
        for sig, previous in previous_handlers.items():
            signal.signal(sig, previous)


if __name__ == "__main__":
    raise SystemExit(main())
