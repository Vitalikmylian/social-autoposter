"""Environment-backed settings for the command-line service."""

import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from .models import http_url
from .publisher import Publisher, TelegramPublisher, WebhookPublisher

_ROOT = Path(__file__).resolve().parent.parent


def _value(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _urls(name: str) -> list[str]:
    try:
        return [http_url(value) for value in _value(name).split(",") if value.strip()]
    except ValueError:
        raise ValueError(f"{name} must contain comma-separated HTTP(S) URLs") from None


@dataclass(frozen=True)
class Settings:
    sources: list[tuple[str, str]]
    items_per_feed: int
    db_path: Path
    log_path: Path
    api_key: str
    model: str
    publishers: dict[str, Publisher]

    @classmethod
    def from_env(cls, *, dry_run: bool) -> "Settings":
        load_dotenv(_ROOT / ".env")
        sources = list(dict.fromkeys(
            [("rss", url) for url in _urls("RSS_FEED_URLS")]
            + [("json", url) for url in _urls("JSON_FEED_URLS")]
        ))
        if not sources:
            raise ValueError("configure RSS_FEED_URLS or JSON_FEED_URLS")
        try:
            items_per_feed = int(_value("ITEMS_PER_FEED", "20"))
        except ValueError:
            raise ValueError("ITEMS_PER_FEED must be an integer from 1 to 1000") from None
        if not 1 <= items_per_feed <= 1000:
            raise ValueError("ITEMS_PER_FEED must be an integer from 1 to 1000")

        publishers: dict[str, Publisher] = {}
        api_key = _value("OPENAI_API_KEY")
        model = _value("OPENAI_MODEL", "gpt-4.1-mini")
        if dry_run:
            publishers = {
                "telegram": TelegramPublisher("", "dry-run"),
                "webhook": WebhookPublisher("https://dry-run.invalid/"),
            }
        else:
            if not api_key or not model:
                raise ValueError("live mode requires OPENAI_API_KEY and OPENAI_MODEL")
            token = _value("TELEGRAM_BOT_TOKEN")
            chat_id = _value("TELEGRAM_CHAT_ID")
            if bool(token) != bool(chat_id):
                raise ValueError("set both TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
            if token:
                if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
                    raise ValueError("TELEGRAM_BOT_TOKEN has an invalid format")
                publishers["telegram"] = TelegramPublisher(token, chat_id)
            if webhook_url := _value("WEBHOOK_URL"):
                try:
                    publishers["webhook"] = WebhookPublisher(http_url(webhook_url))
                except ValueError:
                    raise ValueError("WEBHOOK_URL must be an HTTP(S) URL") from None
            if not publishers:
                raise ValueError("live mode requires a Telegram or webhook destination")

        return cls(
            sources=sources,
            items_per_feed=items_per_feed,
            db_path=_ROOT / (_value("DB_PATH") or "data/posts.db"),
            log_path=_ROOT / (_value("LOG_PATH") or "logs/autoposter.log"),
            api_key=api_key,
            model=model,
            publishers=publishers,
        )
