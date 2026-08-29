"""CLI wiring: argument parsing, watchlist management, and reporting commands."""

from __future__ import annotations

import pytest

from ai_market import cli, db
from ai_market.models import Channel, Layer
from tests.conftest import make_analysis, make_item


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("AIM_DB_PATH", str(tmp_path / "cli.db"))
    monkeypatch.setenv("AIM_EMAIL_PROVIDER", "console")
    from ai_market.config import get_settings

    get_settings(refresh=True)
    yield
    get_settings(refresh=True)


def run(*argv):
    return cli.main(list(argv))


def test_init_creates_the_database(capsys):
    assert run("init") == 0
    assert "database ready" in capsys.readouterr().out


def test_watchlist_add_and_list(capsys):
    run("init")
    assert run(
        "watchlist", "add",
        "--user", "ev",
        "--keywords", "Nvidia,chip export ban",
        "--layers", "hardware,infrastructure",
        "--threshold", "60",
        "--channel", "email",
        "--email", "ev@example.com",
    ) == 0

    assert run("watchlist", "list") == 0
    out = capsys.readouterr().out
    assert "ev" in out and "threshold=60" in out

    from ai_market.config import get_settings

    with db.session(get_settings().db_path) as conn:
        stored = db.active_watchlists(conn)[0]
    assert stored.keywords == ["Nvidia", "chip export ban"]
    assert stored.layers == [Layer.HARDWARE, Layer.INFRASTRUCTURE]
    assert stored.channel == Channel.EMAIL


def test_watchlist_add_requires_an_address_for_the_channel():
    run("init")
    with pytest.raises(SystemExit):
        run("watchlist", "add", "--user", "ev", "--channel", "email")
    with pytest.raises(SystemExit):
        run("watchlist", "add", "--user", "ev", "--channel", "sms", "--email", "e@x.com")


def test_watchlist_remove(capsys):
    run("init")
    run("watchlist", "add", "--user", "ev", "--email", "ev@example.com")
    assert run("watchlist", "remove", "1") == 0
    assert run("watchlist", "remove", "99") == 1


def test_history_and_alerts_commands(capsys):
    run("init")
    from ai_market.config import get_settings

    with db.session(get_settings().db_path) as conn:
        item_id = db.upsert_item(conn, make_item())
        db.save_analysis(conn, item_id, make_analysis(), "copy", "claude-opus-5")

    assert run("history", "Nvidia") == 0
    assert "regulatory_action" in capsys.readouterr().out

    assert run("history", "Micron") == 0
    assert "no stored events" in capsys.readouterr().out

    assert run("alerts") == 0
    assert "no alerts yet" in capsys.readouterr().out


def test_stats_command(capsys):
    run("init")
    assert run("stats") == 0
    assert '"items": 0' in capsys.readouterr().out


def test_unknown_named_source_is_rejected():
    run("init")
    with pytest.raises(SystemExit):
        run("ingest", "--source", "not-a-feed")


def test_custom_feed_is_ingested(tmp_path, capsys):
    feed = tmp_path / "feed.xml"
    feed.write_text(
        '<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
        "<item><title>Chip news</title><link>https://example.com/x</link>"
        "<description>Body</description></item></channel></rss>"
    )
    run("init")
    assert run("ingest", "--feed", f"local={feed}") == 0
    assert "1 new items" in capsys.readouterr().out


def test_parser_requires_a_command():
    with pytest.raises(SystemExit):
        run()
