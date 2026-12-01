import json
from unittest.mock import Mock

import pytest
import requests

from src import db, main
from src.db import Store
from src.fetcher import feed_session, fetch
from src.formatter import format_post
from src.models import Article
from src.publisher import TelegramPublisher, WebhookPublisher


ARTICLE = Article("https://example.test/article?a=1&b=2", "Research & results", "First fact. Second fact.")


def _stage(store: Store, articles: list[Article], **publishers) -> None:
    store.ingest(articles)
    destinations = {channel: publisher.destination for channel, publisher in publishers.items()}
    for post_id, article in store.new_posts():
        assert store.save_formatted(post_id, format_post(article), destinations)


def _response(status: int, body: str, url: str = "https://example.test/feed") -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.url = url
    response._content = body.encode()
    response._content_consumed = True
    return response


def test_sqlite_deduplicates_url_and_normalized_content_after_reopen(tmp_path):
    path = tmp_path / "posts.db"
    mirror = Article("https://mirror.test/article", "research & results", "First   fact. Second FACT.")
    update = Article(ARTICLE.url, ARTICLE.title, "Updated content.")
    with Store(path) as first, Store(path) as second:
        assert first.ingest([ARTICLE, ARTICLE]) == 1
        assert second.ingest([mirror, update]) == 0
    with Store(path) as reopened:
        assert reopened.new_posts() == [(1, ARTICLE)]
        assert reopened.ingest([ARTICLE]) == 0


def test_resuming_never_reclaims_a_send_or_repeats_a_completed_channel(tmp_path):
    path = tmp_path / "posts.db"
    telegram = TelegramPublisher("123:test", "-123")
    webhook = WebhookPublisher("https://webhook.test/")
    with Store(path) as first, Store(path) as second:
        _stage(first, [ARTICLE], telegram=telegram, webhook=webhook)
        telegram_delivery, webhook_delivery = first.ready_deliveries()
        assert first.claim(telegram_delivery)
        assert not second.claim(telegram_delivery)
        first.finish(telegram_delivery, "SENT", receipt="1234")
        assert second.claim(webhook_delivery)
        assert first.ready_deliveries() == []
    with Store(path) as reopened:
        assert reopened.ready_deliveries() == []
        assert not reopened.claim(webhook_delivery)
        states = dict(reopened.connection.execute("SELECT channel, state FROM deliveries"))
        assert states == {"telegram": "SENT", "webhook": "SENDING"}


def test_uncertain_webhook_leaves_confirmed_telegram_receipt_intact(tmp_path):
    telegram = TelegramPublisher("123:test", "-123")
    webhook = WebhookPublisher("https://webhook.test/")
    with Store(tmp_path / "posts.db") as store:
        _stage(store, [ARTICLE], telegram=telegram, webhook=webhook)
        telegram_delivery, webhook_delivery = store.ready_deliveries()
        assert store.claim(telegram_delivery)
        store.finish(telegram_delivery, "SENT", receipt="456")
        assert store.claim(webhook_delivery)
        store.finish(webhook_delivery, "UNCERTAIN", error="timeout")
        assert store.ready_deliveries() == []
        assert store.connection.execute("SELECT status FROM posts").fetchone()[0] == "FAILED"
        receipt = store.connection.execute("SELECT receipt FROM deliveries WHERE channel = 'telegram'").fetchone()
        assert receipt[0] == "456"


def test_telegram_rate_limit_defers_destination_and_recovers(tmp_path, monkeypatch):
    clock = Mock()
    clock.time.return_value = 100
    monkeypatch.setattr(db, "time", clock)
    telegram = TelegramPublisher("123:test", "-123")
    second_article = Article("https://example.test/second", "Another article", "Another story.")
    path = tmp_path / "posts.db"
    session = Mock()
    session.post.return_value = _response(
        429, '{"ok":false,"error_code":429,"parameters":{"retry_after":17}}'
    )
    with Store(path) as store:
        _stage(store, [ARTICLE, second_article], telegram=telegram)
        first, second = store.ready_deliveries()
        assert store.claim(first)
        result = telegram.send(session, first)
        assert (result.state, result.retry_after) == ("PENDING", 17)
        store.defer(first, result.retry_after, result.error)
        assert not store.claim(second)
    with Store(path) as reopened:
        clock.time.return_value = 116
        assert reopened.ready_deliveries() == []
        clock.time.return_value = 117
        assert reopened.ready_deliveries() == [first, second]
        assert reopened.claim(first)
        session.post.return_value = _response(200, '{"ok":true,"result":{"message_id":789}}')
        result = telegram.send(session, first)
        assert result.state == "SENT"
        reopened.finish(first, result.state, receipt=result.receipt)
        status, published_at = reopened.connection.execute(
            "SELECT status, published_at FROM posts WHERE id = ?", (first.post_id,)
        ).fetchone()
        assert status == "PUBLISHED"
        assert published_at.endswith("Z")


def test_mock_formatter_escapes_telegram_and_emits_hook_and_source_link():
    article = Article(ARTICLE.url, "<Research> & results", "First fact. Next <b>fact</b>.")
    post = format_post(article)
    assert post == format_post(article)
    assert "<b>&lt;Research&gt; &amp; results</b>" in post.telegram_html
    assert "• Next &lt;b&gt;fact&lt;/b&gt;." in post.telegram_html
    assert 'href="https://example.test/article?a=1&amp;b=2"' in post.telegram_html
    assert post.short_text.splitlines() == [article.title, article.url]


def test_sdk_formatter_requests_structured_output_and_uses_configured_model():
    client = Mock()
    client.responses.create.return_value.output_text = json.dumps({
        "headline": "A <safe> headline",
        "summary": "A short summary.",
        "takeaways": ["A concrete statement."],
        "hook": "Read this https://untrusted.test/link",
    })
    post = format_post(ARTICLE, client=client, model="configured-model")
    request = client.responses.create.call_args.kwargs
    assert request["model"] == "configured-model"
    assert request["text"]["format"]["strict"] is True
    assert request["store"] is False
    assert json.loads(request["input"])["body"] == ARTICLE.body
    assert "&lt;safe&gt;" in post.telegram_html
    assert post.short_text == f"Read this\n{ARTICLE.url}"


def test_webhook_payload_is_versioned_and_uses_a_stable_idempotency_key(tmp_path):
    webhook = WebhookPublisher("https://webhook.test/")
    with Store(tmp_path / "posts.db") as store:
        _stage(store, [ARTICLE], webhook=webhook)
        delivery, = store.ready_deliveries()
    session = Mock()
    session.post.return_value = _response(202, "")
    assert webhook.send(session, delivery).state == "SENT"
    args, kwargs = session.post.call_args
    assert args == (webhook.url,)
    assert kwargs["allow_redirects"] is False
    assert kwargs["json"] == {
        "schema_version": 1,
        "idempotency_key": f"autoposter-{ARTICLE.content_hash}",
        "source": {"url": ARTICLE.url, "title": ARTICLE.title},
        "formats": {
            "telegram": {"text": delivery.post.telegram_html, "parse_mode": "HTML"},
            "x_threads": {"text": delivery.post.short_text},
        },
    }
    assert kwargs["headers"]["Idempotency-Key"] == kwargs["json"]["idempotency_key"]


def test_webhook_does_not_repeat_an_ambiguous_request(tmp_path):
    webhook = WebhookPublisher("https://webhook.test/")
    with Store(tmp_path / "posts.db") as store:
        _stage(store, [ARTICLE], webhook=webhook)
        delivery, = store.ready_deliveries()
    session = Mock()
    session.post.side_effect = requests.ReadTimeout("private URL")
    result = webhook.send(session, delivery)
    assert result.state == "UNCERTAIN"
    assert "private URL" not in result.error
    session.post.assert_called_once()


@pytest.mark.parametrize(("kind", "document"), [
    ("rss", """<rss version="2.0"><channel><title>Feed</title><link>https://example.test/</link>
        <description>News</description><item><title>Article</title><link>/story#part</link>
        <description>&lt;p&gt;One &amp;amp; two.&lt;/p&gt;</description></item></channel></rss>"""),
    ("rss", """<feed xmlns="http://www.w3.org/2005/Atom"><title>Feed</title>
        <entry><title>Article</title><link href="/story#part"/>
        <summary type="html">&lt;p&gt;One &amp;amp; two.&lt;/p&gt;</summary></entry></feed>"""),
    ("json", '{"items":[null,{"url":"/story#part","title":"Article","content_text":"One & two."}]}'),
])
def test_fetch_reads_rss_atom_and_json_and_resolves_links(kind, document):
    session = Mock()
    session.get.return_value = _response(200, document)
    assert fetch(session, "https://example.test/feed", kind, 2) == [
        Article("https://example.test/story", "Article", "One & two.")
    ]
    assert session.get.call_args.kwargs["timeout"] == (3.05, 15)
    with feed_session() as configured:
        assert configured.headers["User-Agent"] == "SocialAutoposter/1.0"
        assert configured.get_adapter("https://example.test/").max_retries.allowed_methods == {"GET"}


def test_dry_run_uses_both_payload_builders_and_leaves_live_database_untouched(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("src.config.load_dotenv", lambda *_: None)
    monkeypatch.setattr(main, "fetch", lambda *_: [ARTICLE, ARTICLE])
    monkeypatch.setattr(main, "OpenAI", Mock(side_effect=AssertionError("live OpenAI client")))
    monkeypatch.setattr(requests.Session, "post", Mock(side_effect=AssertionError("live publisher")))
    monkeypatch.setenv("RSS_FEED_URLS", "")
    monkeypatch.setenv("JSON_FEED_URLS", "https://example.test/feed")
    monkeypatch.setenv("ITEMS_PER_FEED", "20")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    log_path = tmp_path / "autoposter.log"
    db_path = tmp_path / "production.db"
    monkeypatch.setenv("LOG_PATH", str(log_path))
    monkeypatch.setenv("DB_PATH", str(db_path))
    assert main.main(["--once", "--dry-run"]) == 0
    lines = capsys.readouterr().out.splitlines()
    events = [json.loads(line) for line in lines]
    previews = {event["channel"]: event["payload"] for event in events if event["event"] == "dry_run_preview"}
    assert previews["telegram"]["parse_mode"] == "HTML"
    assert previews["webhook"]["source"]["url"] == ARTICLE.url
    assert events[-1]["event"] == "cycle_finished"
    assert (events[-1]["ingested"], events[-1]["formatted"], events[-1]["sent"]) == (1, 1, 2)
    assert log_path.read_text().splitlines() == lines
    assert not db_path.exists()
