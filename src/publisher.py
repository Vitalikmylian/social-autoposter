"""Telegram Bot API and outgoing JSON webhook publishers."""

import hashlib
from dataclasses import dataclass
from typing import ClassVar, Literal, Protocol

import requests

from .db import Delivery

_TIMEOUT = (3.05, 15)


@dataclass(frozen=True)
class PublishResult:
    state: Literal["SENT", "FAILED", "UNCERTAIN", "PENDING"]
    receipt: str | None = None
    error: str | None = None
    retry_after: int = 0


class Publisher(Protocol):
    channel: ClassVar[str]

    @property
    def destination(self) -> str: ...

    def payload(self, delivery: Delivery) -> dict: ...

    def send(self, session: requests.Session, delivery: Delivery) -> PublishResult: ...


@dataclass(frozen=True)
class TelegramPublisher:
    channel: ClassVar[str] = "telegram"
    token: str
    chat_id: str

    @property
    def destination(self) -> str:
        return hashlib.sha256(self.chat_id.casefold().encode("utf-8")).hexdigest()

    def payload(self, delivery: Delivery) -> dict:
        return {
            "chat_id": self.chat_id,
            "text": delivery.post.telegram_html,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }

    def send(self, session: requests.Session, delivery: Delivery) -> PublishResult:
        try:
            with session.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json=self.payload(delivery),
                timeout=_TIMEOUT,
                allow_redirects=False,
            ) as response:
                status = response.status_code
                try:
                    body = response.json()
                except ValueError:
                    body = None
        except requests.RequestException as exc:
            return PublishResult("UNCERTAIN", error=f"Telegram request failed ({type(exc).__name__})")

        if isinstance(body, dict) and body.get("ok") is True and 200 <= status < 300:
            result = body.get("result")
            message_id = result.get("message_id") if isinstance(result, dict) else None
            if type(message_id) is int:
                return PublishResult("SENT", receipt=str(message_id))

        if isinstance(body, dict) and body.get("ok") is False and body.get("error_code") == status:
            if status == 429:
                parameters = body.get("parameters")
                retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
                if type(retry_after) is not int or not 1 <= retry_after < 2**31:
                    retry_after = 60
                return PublishResult("PENDING", error="Telegram rate limited", retry_after=retry_after)
            if 400 <= status < 500 and status != 408:
                return PublishResult("FAILED", error=f"Telegram rejected the request (HTTP {status})")

        return PublishResult("UNCERTAIN", error=f"Telegram did not confirm delivery (HTTP {status})")


@dataclass(frozen=True)
class WebhookPublisher:
    channel: ClassVar[str] = "webhook"
    url: str

    @property
    def destination(self) -> str:
        return hashlib.sha256(self.url.encode("utf-8")).hexdigest()

    def payload(self, delivery: Delivery) -> dict:
        return {
            "schema_version": 1,
            "idempotency_key": f"autoposter-{delivery.content_hash}",
            "source": {"url": delivery.url, "title": delivery.title},
            "formats": {
                "telegram": {"text": delivery.post.telegram_html, "parse_mode": "HTML"},
                "x_threads": {"text": delivery.post.short_text},
            },
        }

    def send(self, session: requests.Session, delivery: Delivery) -> PublishResult:
        payload = self.payload(delivery)
        try:
            with session.post(
                self.url,
                json=payload,
                headers={"Idempotency-Key": payload["idempotency_key"]},
                timeout=_TIMEOUT,
                allow_redirects=False,
                stream=True,
            ) as response:
                status = response.status_code
        except requests.RequestException as exc:
            return PublishResult("UNCERTAIN", error=f"Webhook request failed ({type(exc).__name__})")

        if 200 <= status < 300:
            return PublishResult("SENT")
        return PublishResult("UNCERTAIN", error=f"Webhook did not confirm delivery (HTTP {status})")
