"""Command line interface.

    python -m ai_market init
    python -m ai_market doctor
    python -m ai_market watchlist add --user ev --keywords Nvidia,"chip export ban" \
        --layers hardware --threshold 60 --channel email --email me@example.com
    python -m ai_market run
    python -m ai_market serve
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional, Sequence

from . import db, demo, pipeline, sources
from .agents.impact_analyzer import AnalyzerConfigError
from .config import Settings, get_settings
from .logging_setup import configure_logging
from .models import Channel, Layer, Watchlist


def _split_csv(value: Optional[str]) -> List[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def _configure_logging(verbose: bool, settings: Settings) -> None:
    configure_logging(
        level="DEBUG" if verbose else settings.log_level,
        fmt=settings.log_format,
        secrets=settings.secrets(),
    )


def _feeds_from_args(args: argparse.Namespace):
    if getattr(args, "feed", None):
        return sources.parse_feed_args(args.feed)
    if getattr(args, "source", None):
        selected = {}
        for name in args.source:
            if name not in sources.DEFAULT_FEEDS:
                raise SystemExit(
                    f"unknown source {name!r}; known: {', '.join(sources.DEFAULT_FEEDS)}"
                )
            selected[name] = sources.DEFAULT_FEEDS[name]
        return selected
    return None


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    settings = get_settings()
    with db.session(settings.db_path) as conn:
        print(f"database ready at {settings.db_path}")
        print(json.dumps(db.stats(conn), indent=2))
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    settings = get_settings()
    with db.session(settings.db_path) as conn:
        count = pipeline.ingest(conn, _feeds_from_args(args), limit_per_feed=args.limit)
    print(f"{count} new items")
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        with db.session(settings.db_path) as conn:
            analyzed, errors = pipeline.analyze(conn, limit=args.limit, settings=settings)
    except AnalyzerConfigError as exc:
        print(f"analyzer not configured: {exc}", file=sys.stderr)
        return 2
    print(f"analyzed {analyzed} items ({errors} errors)")
    return 1 if errors and not analyzed else 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """Check the configuration and the database before anything depends on them."""
    settings = get_settings()
    print("configuration")
    for key, value in settings.redacted().items():
        print(f"  {key:24} {value}")

    print("\ndatabase")
    try:
        with db.session(settings.db_path) as conn:
            for key, value in db.healthcheck(conn).items():
                print(f"  {key:24} {value}")
            for key, value in db.stats(conn).items():
                print(f"  {key:24} {value}")
    except Exception as exc:
        print(f"  UNREACHABLE: {exc}", file=sys.stderr)
        return 2

    problems = settings.validate()
    if not problems:
        print("\nno configuration problems found")
        return 0

    print("\nproblems")
    for problem in problems:
        stream = sys.stderr if problem.level == "error" else sys.stdout
        print(f"  {problem}", file=stream)
    return 1 if any(p.level == "error" for p in problems) else 0


def cmd_demo(args: argparse.Namespace) -> int:
    """Seed labelled synthetic signals so the dashboard has something to show."""
    settings = get_settings()
    with db.session(settings.db_path) as conn:
        inserted = demo.seed(conn)
    print(f"seeded {inserted} synthetic demo signals (source='{demo.DEMO_SOURCE}')")
    print("These rows are fictional sample data, not real news. Delete with:")
    print(f"  sqlite3 {settings.db_path} \"DELETE FROM items WHERE source = '{demo.DEMO_SOURCE}'\"")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    """Run the dashboard, the API, and the scheduled pipeline in one process."""
    import uvicorn

    settings = get_settings()
    errors = settings.errors()
    if errors:
        for problem in errors:
            print(f"  {problem}", file=sys.stderr)
        print("refusing to start with configuration errors (see `doctor`)", file=sys.stderr)
        return 2

    host = args.host or settings.host
    port = args.port or settings.port
    print(f"serving on http://{host}:{port} (env={settings.env})")
    uvicorn.run(
        "ai_market.web.app:get_asgi_app",
        factory=True,
        host=host,
        port=port,
        log_config=None,  # logging is already configured, with redaction
        access_log=False,
    )
    return 0


def cmd_dispatch(args: argparse.Namespace) -> int:
    settings = get_settings()
    with db.session(settings.db_path) as conn:
        results = pipeline.dispatch(conn, limit=args.limit, settings=settings)
    for result in results:
        if args.verbose or result.status != "skipped":
            print(f"item={result.item_id} user={result.user_id} {result.status}: {result.reason}")
    delivered = sum(1 for r in results if r.delivered)
    print(f"{delivered} alerts delivered out of {len(results)} evaluated matches")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        with db.session(settings.db_path) as conn:
            report = pipeline.run(
                conn, feeds=_feeds_from_args(args), settings=settings, limit=args.limit
            )
    except AnalyzerConfigError as exc:
        print(f"analyzer not configured: {exc}", file=sys.stderr)
        return 2
    print(report.summary())
    return 0


def cmd_watchlist_add(args: argparse.Namespace) -> int:
    settings = get_settings()
    channel = Channel(args.channel)
    if channel in (Channel.EMAIL, Channel.BOTH) and not args.email:
        raise SystemExit("--email is required for the email channel")
    if channel in (Channel.SMS, Channel.BOTH) and not args.phone:
        raise SystemExit("--phone is required for the sms channel")

    watchlist = Watchlist(
        user_id=args.user,
        keywords=_split_csv(args.keywords),
        layers=[Layer(v) for v in _split_csv(args.layers)],
        threshold=args.threshold,
        channel=channel,
        email=args.email,
        phone=args.phone,
    )
    with db.session(settings.db_path) as conn:
        watchlist_id = db.add_watchlist(conn, watchlist)
    print(f"watchlist {watchlist_id} created for {args.user}")
    return 0


def cmd_watchlist_list(args: argparse.Namespace) -> int:
    settings = get_settings()
    with db.session(settings.db_path) as conn:
        watchlists = db.all_watchlists(conn)
    if not watchlists:
        print("no watchlists")
        return 0
    for w in watchlists:
        layers = ",".join(layer.value for layer in w.layers) or "all"
        state = "" if w.active else " (inactive)"
        print(
            f"[{w.id}] {w.user_id}{state} keywords={w.keywords or 'any'} layers={layers} "
            f"threshold={w.threshold} channel={w.channel.value}"
        )
    return 0


def cmd_watchlist_remove(args: argparse.Namespace) -> int:
    settings = get_settings()
    with db.session(settings.db_path) as conn:
        ok = db.deactivate_watchlist(conn, args.id)
    print(f"watchlist {args.id} deactivated" if ok else f"no watchlist with id {args.id}")
    return 0 if ok else 1


def cmd_alerts(args: argparse.Namespace) -> int:
    settings = get_settings()
    with db.session(settings.db_path) as conn:
        rows = db.recent_alerts(conn, limit=args.limit)
    if not rows:
        print("no alerts yet")
        return 0
    for row in rows:
        stamp = row["sent_at"] or row["created_at"]
        print(f"[{row['id']}] {stamp} {row['user_id']} {row['channel']} {row['status']}")
        print(f"    {row['title']}")
        if row["error"]:
            print(f"    error: {row['error']}")
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    settings = get_settings()
    with db.session(settings.db_path) as conn:
        rows = db.entity_history(conn, args.entity, limit=args.limit)
    if not rows:
        print(f"no stored events for {args.entity!r}")
        return 0
    for row in rows:
        when = row["published_at"] or row["analyzed_at"]
        print(
            f"{when} | {row['event_type']} | {row['primary_layer']} | "
            f"score={row['impact_score']} | {row['title']}"
        )
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    settings = get_settings()
    with db.session(settings.db_path) as conn:
        print(json.dumps(db.stats(conn), indent=2))
    return 0


# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai_market",
        description="AI market signal pipeline (informational only - not investment advice)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the database").set_defaults(func=cmd_init)

    def add_feed_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--source", action="append", help="use a named default feed (repeatable)")
        p.add_argument("--feed", action="append", metavar="NAME=URL", help="custom feed (repeatable)")

    p_ingest = sub.add_parser("ingest", help="fetch feeds into the database")
    add_feed_args(p_ingest)
    p_ingest.add_argument("--limit", type=int, default=25, help="items per feed")
    p_ingest.set_defaults(func=cmd_ingest)

    p_analyze = sub.add_parser("analyze", help="run the impact analyzer over new items")
    p_analyze.add_argument("--limit", type=int, default=50)
    p_analyze.set_defaults(func=cmd_analyze)

    p_dispatch = sub.add_parser("dispatch", help="send alerts for analyzed items")
    p_dispatch.add_argument("--limit", type=int, default=100)
    p_dispatch.set_defaults(func=cmd_dispatch)

    p_run = sub.add_parser("run", help="ingest, analyze, and dispatch in one pass")
    add_feed_args(p_run)
    p_run.add_argument("--limit", type=int, default=50)
    p_run.set_defaults(func=cmd_run)

    p_watchlist = sub.add_parser("watchlist", help="manage watchlists")
    wsub = p_watchlist.add_subparsers(dest="watchlist_command", required=True)

    p_add = wsub.add_parser("add")
    p_add.add_argument("--user", required=True)
    p_add.add_argument("--keywords", help="comma-separated, e.g. 'Nvidia,chip export ban'")
    p_add.add_argument("--layers", help=f"comma-separated: {', '.join(l.value for l in Layer)}")
    p_add.add_argument("--threshold", type=int, default=50, help="minimum impact score 0-100")
    p_add.add_argument("--channel", choices=[c.value for c in Channel], default="email")
    p_add.add_argument("--email")
    p_add.add_argument("--phone")
    p_add.set_defaults(func=cmd_watchlist_add)

    wsub.add_parser("list").set_defaults(func=cmd_watchlist_list)

    p_rm = wsub.add_parser("remove")
    p_rm.add_argument("id", type=int)
    p_rm.set_defaults(func=cmd_watchlist_remove)

    p_alerts = sub.add_parser("alerts", help="show recent alerts")
    p_alerts.add_argument("--limit", type=int, default=20)
    p_alerts.set_defaults(func=cmd_alerts)

    p_history = sub.add_parser("history", help="past events for one entity")
    p_history.add_argument("entity")
    p_history.add_argument("--limit", type=int, default=20)
    p_history.set_defaults(func=cmd_history)

    sub.add_parser("stats", help="counts by table").set_defaults(func=cmd_stats)
    sub.add_parser("doctor", help="check configuration and database health").set_defaults(
        func=cmd_doctor
    )
    sub.add_parser("demo", help="seed labelled synthetic signals for a local demo").set_defaults(
        func=cmd_demo
    )

    p_serve = sub.add_parser("serve", help="run the dashboard, API, and scheduler")
    p_serve.add_argument("--host", help="overrides AIM_HOST")
    p_serve.add_argument("--port", type=int, help="overrides AIM_PORT")
    p_serve.set_defaults(func=cmd_serve)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.verbose, get_settings())
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
