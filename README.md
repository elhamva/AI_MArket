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
        (dedup by URL)  layers, impact score      rules       audit trail
```

One Claude call per item does the whole analysis: it extracts entities, classifies the
event type, maps the item onto stack layers, scores impact, and writes the factual
sentence used in the alert. That replaces the earlier two-step design (a layer classifier
followed by a mention-volume/sentiment scoring agent) — the layer tag now falls out of the
same pass that identifies the entities, and the alert decision keys off *what happened*
rather than *how much it was talked about*.

### Stages

| Stage | Module | What it does |
|---|---|---|
| Ingest | `ai_market/sources.py` | Pulls RSS/Atom feeds, strips HTML, dedupes by URL |
| Analyze | `ai_market/agents/impact_analyzer.py` | One structured-output Claude call per item |
| Match | `ai_market/alerts/matcher.py` | Applies the alert-firing rules to each watchlist |
| Dispatch | `ai_market/alerts/dispatcher.py` | Rate limits, sends, and records every alert |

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
- **Idempotent:** one alert row per `(item, watchlist)`, enforced by a UNIQUE constraint,
  so a crashed run can simply be re-run.
- **Failures don't consume the window:** a failed provider send leaves `sent_at` NULL, so
  the next attempt isn't throttled by a message the user never received.
- **SMS is the variable cost at scale** (Twilio bills per message) — the rate limit is
  applied before a channel is ever touched.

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
```

Without provider keys the pipeline runs fully and prints alerts to stdout (the `console`
channel), so you can exercise everything before wiring up delivery.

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

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | — | Required for `analyze` |
| `AIM_MODEL` | `claude-opus-5` | Analyzer model |
| `AIM_EFFORT` | `low` | Per-item classification doesn't need deep reasoning |
| `AIM_DB_PATH` | `data/ai_market.db` | SQLite location |
| `AIM_EMAIL_PROVIDER` | auto | `console`, `resend`, or `sendgrid` |
| `AIM_SMS_PROVIDER` | auto | `console` or `twilio` |
| `AIM_EMAIL_FROM` | `alerts@example.com` | Sender address |
| `AIM_RATE_LIMIT_SECONDS` | `3600` | One alert per user per window |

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

## Tests

```bash
python -m pytest
```

103 tests, no network and no API key required — the Claude call and the HTTP providers are
stubbed at their seams. They cover the alert-firing rules, the compliance guard, rate
limiting and idempotency, provider request shapes and failures, feed parsing, and an
end-to-end run.

## Disclaimer

Informational monitoring only. Nothing this tool produces is investment advice, and it
should not be used as the basis for a trading decision.
