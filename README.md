# AI Market Signal Pipeline

Monitors the four layers of the AI stack — **hardware**, **infrastructure**, **models**,
**applications** — and alerts users when something market-relevant happens to an entity
on their watchlist.

This is an **informational signal tool**. It reports that activity was detected. It does
not make buy/sell recommendations, and a compliance guard enforces that on every string
the system sends (see [Informational framing](#informational-framing)).

## Pipeline

```
feeds ──► ingest ──► impact analyzer (Claude) ──► matcher ──► dispatcher ──► email / SMS
            │                  │                     │            │
         items table    entities, event_type,   watchlist     rate limit,
        (dedup by URL)  layers, impact score      rules       daily cap,
                                                              audit trail
```

`ai-market serve` wraps that pipeline in one process: a dashboard, a JSON API,
health probes, Prometheus metrics, and a scheduler that runs the pipeline on an
interval. `ai-market run` does a single pass instead, if you would rather drive
it from cron.

One Claude call per item does the whole analysis: it extracts entities, classifies the
event type, maps the item onto stack layers, scores impact, and writes the factual
sentence used in the alert. That replaces the earlier two-step design (a layer classifier
followed by a mention-volume/sentiment scoring agent) — the layer tag now falls out of the
same pass that identifies the entities, and the alert decision keys off *what happened*
rather than *how much it was talked about*.

### Stages

| Stage | Module | What it does |
|---|---|---|
| Ingest | `ai_market/sources.py` | Conditional-GET RSS/Atom fetch, strips HTML, dedupes by URL |
| Analyze | `ai_market/agents/impact_analyzer.py` | One structured-output Claude call per item, with backoff |
| Match | `ai_market/alerts/matcher.py` | Applies the alert-firing rules to each watchlist |
| Dispatch | `ai_market/alerts/dispatcher.py` | Rate limits, caps, sends, and records every alert |
| Serve | `ai_market/web/` | Dashboard, JSON API, probes, metrics, scheduler |

### Impact analyzer output

Every item gets a validated `ImpactAnalysis` (Pydantic, via structured outputs):

- **entities** — companies/technologies the item is *materially* about, each with a kind and role
- **event_type** — `supply_disruption`, `regulatory_action`, `earnings_surprise`,
  `product_launch`, `partnership_funding`, `competitive_threat`, `other`
- **layers** — every stack layer touched, most affected first
- **summary** — one factual past-tense sentence, no price speculation
- **impact_score** — 0–100, judging the event's consequence (not the market's reaction)
- **confidence** — 0–1

### When an alert fires

All four conditions must hold:

1. `event_type` is one of **`regulatory_action`, `supply_disruption`, `earnings_surprise`** —
   the categories most likely to be market-relevant;
2. an extracted entity or the item text matches a watchlist keyword (word-boundary,
   case-insensitive — `AI` does not fire on `Dubai`);
3. the item touches a layer the user follows (no layer filter = all layers);
4. `impact_score >= threshold`.

Everything else is still analyzed and stored, so the history is complete even when it's
quiet. `python -m ai_market history Nvidia` reads that back.

### Delivery policy

- **Rate limit:** at most one alert per user per hour (`AIM_RATE_LIMIT_SECONDS`).
  A suppressed alert is recorded with status `rate_limited` rather than queued — nobody
  gets an hour-old item delivered as breaking news.
- **Daily cap:** a hard ceiling per user per rolling 24 hours (`AIM_DAILY_ALERT_CAP`,
  default 12), recorded as `capped`. The hourly limit alone still allows 24 messages a
  day; the cap is what bounds the Twilio invoice on a loud news day. Both limits are
  checked before a channel is touched, so a suppressed alert costs nothing.
- **Idempotent:** one alert row per `(item, watchlist)`, enforced by a UNIQUE constraint,
  so a crashed run can simply be re-run.
- **Failures don't consume the window:** a failed provider send leaves `sent_at` NULL, so
  the next attempt isn't throttled by a message the user never received.
- **SMS is the variable cost at scale** (Twilio bills per message), which is what both
  limits exist to bound.

### Informational framing

`ai_market/alerts/copy.py` builds every alert as:

```
[Entity] — [event type] — [layer]. [One factual sentence on what happened.]
```

Before anything is sent, the copy is scanned for advice-shaped language (trade
instructions, price targets, valuation and directional calls, "should buy"). If the
model's sentence trips the guard, it is replaced with a deterministic factual line drawn
from the item title; if that also trips, a neutral sentence is used. Copy that cannot be
made clean is never sent — the alert is recorded as `failed` with the reason.

## Setup

```bash
pip install -r requirements-dev.txt
cp .env.example .env          # add ANTHROPIC_API_KEY, and provider keys if sending for real
python -m ai_market init
python -m ai_market doctor    # check the config and database before relying on them
```

Without provider keys the pipeline runs fully and prints alerts to stdout (the `console`
channel), so you can exercise everything before wiring up delivery.

To see the dashboard immediately, without an API key or network access:

```bash
python -m ai_market demo      # seeds six labelled synthetic signals
python -m ai_market serve     # http://127.0.0.1:8000
```

Demo rows are fictional and marked as such — `source = 'demo'`, `model = 'demo-fixture'`,
links on example.com. Delete them with
`sqlite3 data/ai_market.db "DELETE FROM items WHERE source = 'demo'"`.

## Usage

```bash
# who gets alerted, about what
python -m ai_market watchlist add \
    --user ev \
    --keywords 'Nvidia,chip export ban' \
    --layers hardware,infrastructure \
    --threshold 60 \
    --channel email --email ev@example.com

python -m ai_market run                       # ingest + analyze + dispatch
python -m ai_market run --source federal-register-semiconductors
python -m ai_market ingest --feed 'mine=https://example.com/rss'

python -m ai_market alerts                    # recent alerts and their status
python -m ai_market history Nvidia            # past events for one entity
python -m ai_market stats
python -m ai_market watchlist list
python -m ai_market watchlist remove 1
```

Each stage also runs on its own (`ingest`, `analyze`, `dispatch`) and is idempotent, which
makes it straightforward to schedule — e.g. `run` every 15 minutes from cron.

## The service

`ai-market serve` runs the dashboard, the API, and the scheduler in one process.

| Endpoint | Auth | Purpose |
|---|---|---|
| `GET /` | — | Dashboard: layer tiles, filterable signal feed, alerts, feed health |
| `GET /healthz` | — | Liveness. Always answers while the process is up |
| `GET /readyz` | — | Readiness. 503 on a bad database, a config error, or a dead scheduler |
| `GET /metrics` | token in prod | Prometheus text exposition |
| `GET /api/stats` | — | Counters, 7-day layer split, most active entities, scheduler state |
| `GET /api/signals` | — | Analyzed items; filter by `layer`, `event_type`, `min_score`, `entity` |
| `GET /api/signals/{id}` | — | One signal with its full analysis |
| `GET /api/alerts` | — | Delivery audit trail |
| `GET /api/entities/{name}/history` | — | Past events for one entity |
| `GET /api/feeds` | — | Per-feed fetch state, so a quietly dead source is visible |
| `GET/POST/DELETE /api/watchlists` | token | Manage watchlists |
| `POST /api/run` | token | Ask the scheduler for a run now (202, runs in the background) |

Reads are open because the dashboard is the point and none of it is secret. Writes need
`Authorization: Bearer $AIM_API_TOKEN`, because a watchlist holds someone's phone number
and a run costs API calls and possibly SMS messages. In development a missing token
leaves writes open; in production the service refuses to start without one, and fails
closed if it somehow starts anyway.

`/metrics` sits in between: open in development, token-required in production. Counter
names and volumes are ordinary operational detail on a laptop and operational
intelligence once the port is public, so a production scraper authenticates:

```yaml
# prometheus.yml
scrape_configs:
  - job_name: ai-market
    authorization: { credentials: "$AIM_API_TOKEN" }
    static_configs: [{ targets: ["ai-market:8000"] }]
```

Because the read API is open, it is also rate limited: `AIM_API_RATE_LIMIT_PER_MINUTE`
(default 120) per client, with `Retry-After` on a 429. `/healthz` and `/readyz` are
exempt — an orchestrator polling readiness must never throttle itself out of service.
The limiter is per-process and in-memory, which is right for one instance; behind a load
balancer across several, move the limit to the proxy. Set `AIM_TRUST_PROXY=true` only
when a proxy you control sits in front, since otherwise a client can spoof
`X-Forwarded-For` and evade the limit entirely.

## Deployment

```bash
docker compose up -d          # reads secrets from .env, data on a named volume
curl -fsS localhost:8000/readyz
```

The image runs as a non-root user, keeps the database on a volume so redeploys preserve
history, and has a `HEALTHCHECK` wired to `/readyz`. `deploy/ai-market.service` is the
equivalent systemd unit for a VM, with `doctor` as `ExecStartPre` so a bad config fails
at boot rather than at the first delivery attempt.

Operational behaviour worth knowing:

- **Migrations run on connect.** The schema is versioned through `PRAGMA user_version`
  and migrated forward every time a connection opens, so deploying a new release never
  needs a manual step. Concurrent replicas migrating at once is safe.
- **SQLite runs in WAL mode** with a busy timeout, so the web process reads while the
  scheduler writes.
- **Feeds are fetched conditionally.** Stored ETag/Last-Modified validators turn an
  unchanged feed into a 304 with no body. Every fetch has an explicit timeout —
  feedparser has none, and would hang a run on a stalled host.
- **Transient analyzer failures retry** with exponential backoff and jitter (throttling,
  5xx, dropped connections). Bad credentials, an unknown model, and malformed requests
  fail immediately instead of burning quota.
- **A poisoned item eventually drops out.** After `MAX_ANALYSIS_ATTEMPTS` failures an
  item stops being picked up, with the last error stored, so it cannot consume the
  analysis budget of every future run. `abandoned` in `stats` counts them.
- **Logs never carry a secret.** Provider keys and secret-shaped strings — including
  ones inside exception tracebacks — are scrubbed before any handler sees them.
  `AIM_LOG_FORMAT=json` emits one JSON object per line.
- **A dead feed does not stop a run.** It is logged, recorded in `feed_state`, and
  skipped; `/api/feeds` and the dashboard show which sources are failing.
- **A wedged scheduler fails readiness.** If the scheduler was meant to be running and
  its thread is gone, the API still answers but nothing is being ingested or dispatched.
  `/readyz` returns 503 so the instance is replaced instead of quietly doing nothing.
- **Every request is logged** as one structured line (method, path, status, duration).
  Query strings are deliberately omitted — they can carry a watchlist keyword.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | — | Required for `analyze`; an error in production |
| `AIM_ENV` | `development` | `production` tightens validation and fails closed |
| `AIM_LOG_LEVEL` / `AIM_LOG_FORMAT` | `INFO` / `text` | `json` for log shipping |
| `AIM_MODEL` | `claude-opus-5` | Analyzer model |
| `AIM_EFFORT` | `low` | Per-item classification doesn't need deep reasoning |
| `AIM_ANALYZER_ATTEMPTS` | `3` | Tries per item; only transient errors retry |
| `AIM_DB_PATH` | `data/ai_market.db` | SQLite location |
| `AIM_HTTP_TIMEOUT` | `15` | Per-feed request timeout |
| `AIM_EMAIL_PROVIDER` | auto | `console`, `resend`, or `sendgrid` |
| `AIM_SMS_PROVIDER` | auto | `console` or `twilio` |
| `AIM_EMAIL_FROM` | `alerts@example.com` | Sender address |
| `AIM_RATE_LIMIT_SECONDS` | `3600` | One alert per user per window |
| `AIM_DAILY_ALERT_CAP` | `12` | Per-user ceiling per rolling 24h; `0` disables |
| `AIM_HOST` / `AIM_PORT` | `127.0.0.1` / `8000` | Bind address for `serve` |
| `AIM_API_TOKEN` | — | Bearer token for write endpoints; required in production |
| `AIM_RUN_INTERVAL_SECONDS` | `900` | Scheduled runs; `0` = manual/cron only |
| `AIM_CORS_ORIGINS` | — | Comma-separated origins allowed to call the API |
| `AIM_API_RATE_LIMIT_PER_MINUTE` | `120` | Per-client ceiling on the open read API; `0` disables |
| `AIM_TRUST_PROXY` | `false` | Honour `X-Forwarded-For`; only behind a proxy you control |

`ai-market doctor` prints every one of these (secrets as booleans, never values),
the database's schema version and counters, and any configuration problem it finds.
It exits non-zero on an error, so it works as a deploy gate.

Provider keys: `RESEND_API_KEY`, `SENDGRID_API_KEY`, `TWILIO_ACCOUNT_SID`,
`TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER`. When a provider is unset the channel falls back
to `console`, so a missing key never silently drops an alert into a void.

The analyzer requests adaptive thinking at `low` effort and enables server-side refusal
fallbacks, so a safety refusal routes to a fallback model instead of dropping the item.
A refusal that still comes back is recorded and the item is left unanalyzed for the next
run, rather than being marked done.

## Data model

`items` carries the denormalized analysis (`event_type`, `primary_layer`, `impact_score`,
`alert_copy`, full `analysis_json`) for cheap "what happened today" reads. `item_entities`
and `item_layers` hold the same facts normalized, so historical pattern analysis can group
by entity or layer without unpacking JSON. `watchlists` holds `user_id`, `keywords[]`,
`layers[]`, `threshold`, and `channel`; `alerts` is the delivery audit trail
(`sent` / `console` / `rate_limited` / `failed`, with provider reference and error).

## Data model additions

`items` also carries `analysis_attempts` and `analysis_error` (the poisoned-item guard).
`feed_state` holds per-feed ETag/Last-Modified validators, the last fetch status, and a
consecutive-failure count.

## Tests

```bash
python -m pytest
```

254 tests in about four seconds, with no network and no API key — the Claude call, the
HTTP providers, and the feed hosts are all stubbed at their seams. On top of the alert
rules, the compliance guard, rate limiting, idempotency and provider request shapes, they
cover: configuration validation, secret redaction (including inside tracebacks), retry
classification and backoff, schema migration from the previous release, conditional GET
and feed failure handling, the daily cost cap, the scheduler's concurrency and error
isolation, the rate limiter and proxy-header handling, and every HTTP endpoint
including both auth postures.

## Disclaimer

Informational monitoring only. Nothing this tool produces is investment advice, and it
should not be used as the basis for a trading decision.
