# Social Autoposter

Social Autoposter polls RSS, Atom, and JSON sources, adapts each new article to Telegram and X/Threads copy, and delivers it to the destinations you enable. Run it as a one-shot job or as a supervised polling process.

## Architecture

```mermaid
flowchart LR
    Feeds["RSS / Atom / JSON"] --> Fetch["fetcher.py"]
    Fetch --> SQLite[("db.py<br/>SQLite state and deduplication")]
    SQLite --> Format["formatter.py<br/>OpenAI or deterministic mock"]
    Format --> SQLite
    SQLite --> Publish["publisher.py<br/>Durable per-channel claims"]
    Publish --> Telegram["Telegram Bot API"]
    Publish --> Webhook["JSON webhook<br/>n8n, Make, or scheduler"]
    Publish --> SQLite
```

`src/main.py` runs each stage and handles process lifecycle. Fetches use a User-Agent, connect and read timeouts, up to three retries on transient GET errors, and a 5 MiB response limit. The service takes the first valid entries in source order. Configure newest-first feeds and an item limit and poll interval that cover the source's update rate.

## Setup

1. Use Python 3.12 or newer on a host with a persistent local filesystem for SQLite.
2. From the project directory, create the environment and copy the config template.

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install -r requirements.txt
   cp .env.example .env
   ```

3. Configure at least one source in `.env` and run `python -m src.main --once --dry-run`. The console and log file display previews for both publishers.
4. For live runs, configure OpenAI and at least one publisher. For Telegram, grant your bot permission to post in the target chat or channel. For a webhook, configure the destination to consume the JSON contract below.

Environment variables take precedence over `.env`. Relative paths are resolved from the project directory.

| Variable | Default | Description |
| --- | --- | --- |
| `RSS_FEED_URLS` | Empty | Comma-separated RSS or Atom URLs. Set this or `JSON_FEED_URLS`. |
| `JSON_FEED_URLS` | Empty | Comma-separated JSON endpoint URLs. |
| `ITEMS_PER_FEED` | `20` | Maximum valid entries ingested per source per pass, from 1 to 1000. |
| `OPENAI_API_KEY` | Empty | API key required for live mode. |
| `OPENAI_MODEL` | `gpt-4.1-mini` | Model with Responses API Structured Outputs support. |
| `TELEGRAM_BOT_TOKEN` | Empty | Telegram bot token. Set it together with `TELEGRAM_CHAT_ID`. |
| `TELEGRAM_CHAT_ID` | Empty | Numeric chat ID or public channel username such as `@my_channel`. |
| `WEBHOOK_URL` | Empty | HTTP(S) endpoint that accepts a JSON POST. |
| `DB_PATH` | `data/posts.db` | Persistent SQLite database for live runs. |
| `LOG_PATH` | `logs/autoposter.log` | JSON Lines log file. The same events go to stdout. |

JSON endpoints can return an array or an object containing an `items`, `articles`, `results`, or `data` array. Each entry needs an HTTP(S) `url`, `link`, or `external_url` and usable text. The fetcher recognizes `title` or `name`, and body fields such as `content_text`, `content_html`, `content`, `body`, `summary`, or `description`. Relative article links are resolved against the response URL. Example entry:

```json
{"url": "/reports/new", "title": "Quarterly report", "content_text": "Revenue grew 8%.", "published_at": "2026-12-01T10:00:00Z"}
```

## Command line

```bash
python -m src.main --once --dry-run
python -m src.main --once
python -m src.main --daemon --interval 1800
pytest
```

`--once` is the default. It returns 1 for a pass that encounters source, formatting, publishing, or storage errors, including a delivery deferred by a rate limit. Configuration and argument errors return 2. Daemon mode waits `--interval` seconds after each pass and stops after the operation in progress on SIGINT or SIGTERM. Run the daemon under a process supervisor and rotate the log with the host's log rotation service.

Dry-run mode fetches the configured sources and uses deterministic mock formatting and a temporary SQLite database. It records both rendered payloads as `dry_run_preview` log events. Live credentials and a production database are unnecessary in this mode.

## Webhook contract

The service sends `Content-Type: application/json` and an `Idempotency-Key` header equal to the JSON `idempotency_key` field. The key is based on the article's deduplication hash. In your workflow, deduplicate on this key and return HTTP 2xx after durably accepting the job. Map `formats.x_threads.text` to the X or Threads publishing step and `formats.telegram.text` to an optional Telegram step. Use one publishing route per destination.

```json
{
  "schema_version": 1,
  "idempotency_key": "autoposter-<sha256>",
  "source": {"url": "https://example.com/reports/new", "title": "Quarterly report"},
  "formats": {
    "telegram": {"text": "<b>Quarterly report</b>\n\n• Revenue grew 8%.", "parse_mode": "HTML"},
    "x_threads": {"text": "Revenue grew 8%.\nhttps://example.com/reports/new"}
  }
}
```

## Delivery state and troubleshooting

- **Duplicates.** SQLite enforces uniqueness for both the canonical source URL and the SHA-256 of the normalized stored title and body. Title-only items use a URL-based hash. Both formatting and delivery state survive restarts. Reuse the same database across runs and back it up with SQLite's backup tools.
- **Post status.** `NEW` awaits formatting. `FORMATTED` has staged delivery work. `PUBLISHED` means every configured delivery for that post was acknowledged. A permanent formatting failure or a completed set of deliveries with a failed or uncertain outcome puts the post in `FAILED`.
- **Missing feed entries.** Check `feed_failed` for HTTP or parse errors, confirm the JSON envelope and article links, and review the source sort order and item limit.
- **Formatting errors.** An OpenAI request error leaves the article `NEW` for a later pass. Verify the key, quota, and that your model supports Structured Outputs. Unusable model output is recorded against the article. [OpenAI Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs)
- **Telegram rate limits.** A Telegram Bot API 429 response returns the delivery to `PENDING` and records a cooldown for that destination using `retry_after`. The next pass after the cooldown can send again. For a rejection, verify the chat ID, token, and posting permissions. [Telegram Bot API response parameters](https://core.telegram.org/bots/api#responseparameters)
- **Unconfirmed sends.** Each delivery is claimed in SQLite before the POST. A timeout or ambiguous response is recorded as `UNCERTAIN`. A process crash can leave a claim in `SENDING`. Both states require manual reconciliation because the destination might already have accepted the post. Stop the runner, check the target chat or workflow history, and only requeue a delivery once you have confirmed it was never accepted. Keep any already acknowledged delivery in `SENT`.
- **Destination changes.** A staged delivery is bound to the destination configured when its post was formatted. If `destination_unavailable` appears, restore that destination to drain the queue or resolve the pending rows before switching.

Inspect the delivery queue with the SQLite CLI.

```sql
SELECT p.id, p.status, d.channel, d.state, d.attempt_count, d.receipt, d.last_error, d.updated_at
FROM posts AS p
JOIN deliveries AS d ON d.post_id = p.id
WHERE d.state <> 'SENT'
ORDER BY d.updated_at DESC;
```

After confirming an unacknowledged delivery in the destination history, record it as `SENT` with the following transaction in `sqlite3 data/posts.db`. Replace the post ID, channel, and receipt with your values. For a delivery you have confirmed was never accepted, set `@state` to `PENDING` instead.

```sql
.parameter init
.parameter set @post_id 42
.parameter set @channel 'telegram'
.parameter set @state 'SENT'
.parameter set @receipt '1234'

BEGIN IMMEDIATE;
UPDATE deliveries
SET state = @state,
    receipt = CASE WHEN @state = 'SENT' THEN @receipt END,
    last_error = NULL,
    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
WHERE post_id = @post_id AND channel = @channel
  AND state IN ('SENDING', 'UNCERTAIN', 'FAILED')
  AND @state IN ('SENT', 'PENDING');

UPDATE posts
SET (status, updated_at, published_at) = (
    SELECT CASE
               WHEN sum(state = 'SENT') = count(*) THEN 'PUBLISHED'
               WHEN sum(state IN ('PENDING', 'SENDING')) > 0 THEN 'FORMATTED'
               ELSE 'FAILED'
           END,
           strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
           CASE WHEN sum(state = 'SENT') = count(*)
                THEN strftime('%Y-%m-%dT%H:%M:%fZ', 'now') END
    FROM deliveries WHERE post_id = @post_id
)
WHERE id = @post_id AND changes() = 1;
COMMIT;
```
