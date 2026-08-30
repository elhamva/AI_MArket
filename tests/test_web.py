"""The HTTP service: probes, the read API, and the token-guarded control API."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ai_market import db, demo
from ai_market.config import Settings
from ai_market.pipeline import RunReport
from ai_market.web.app import create_app
from ai_market.web.scheduler import PipelineScheduler
from tests.conftest import make_analysis, make_item, make_watchlist

TOKEN = "test-token-value"


def build_settings(tmp_path, **overrides) -> Settings:
    base = dict(
        db_path=str(tmp_path / "web.db"),
        env="development",
        api_token=TOKEN,
        run_interval_seconds=0,
        email_provider="console",
        sms_provider="console",
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def settings_for_web(tmp_path):
    return build_settings(tmp_path)


@pytest.fixture
def seeded(settings_for_web):
    """A database with demo signals, one watchlist, and one delivered alert."""
    with db.session(settings_for_web.db_path) as conn:
        demo.seed(conn)
        watchlist_id = db.add_watchlist(conn, make_watchlist())
        item_id = db.upsert_item(conn, make_item(url="https://example.com/alerted"))
        db.save_analysis(conn, item_id, make_analysis(), "Nvidia - regulatory action - hardware. It happened.", "claude-opus-5")
        db.record_alert(
            conn,
            item_id=item_id,
            watchlist_id=watchlist_id,
            user_id="ev",
            channel="email",
            subject="s",
            body="b",
            status="sent",
            sent=True,
        )
    return settings_for_web


@pytest.fixture
def client(seeded):
    scheduler = PipelineScheduler(seeded, runner=lambda: RunReport(ingested=1))
    app = create_app(seeded, scheduler=scheduler, start_scheduler=False)
    with TestClient(app) as test_client:
        yield test_client


def auth(headers=None):
    return {"Authorization": f"Bearer {TOKEN}", **(headers or {})}


# -- dashboard and probes --------------------------------------------------


def test_the_dashboard_renders(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "AI Market Signal" in response.text
    assert "Not investment advice" in response.text


def test_healthz_is_a_cheap_liveness_probe(client):
    body = client.get("/healthz").json()
    assert body["status"] == "ok"
    assert body["scheduler"]["last_status"] == "never_run"


def test_readyz_passes_when_the_database_is_current(client):
    response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json()["checks"]["database"]["up_to_date"] is True


def test_readyz_fails_when_the_configuration_has_errors(tmp_path, monkeypatch):
    """A production instance with no token must not be sent traffic."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    settings = build_settings(tmp_path, env="production", api_token="")
    with db.session(settings.db_path):
        pass
    app = create_app(settings, start_scheduler=False)
    with TestClient(app) as test_client:
        response = test_client.get("/readyz")

    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"
    assert any("AIM_API_TOKEN" in e for e in response.json()["checks"]["config_errors"])


def test_readyz_fails_when_the_database_is_unreachable(tmp_path):
    """No lifespan here on purpose: this is the probe answering for a sick instance."""
    settings = build_settings(tmp_path, db_path="/proc/nonexistent/dir/x.db")
    test_client = TestClient(create_app(settings, start_scheduler=False))

    response = test_client.get("/readyz")

    assert response.status_code == 503
    assert "error" in response.json()["checks"]["database"]


def test_metrics_are_prometheus_text(client):
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    assert "# TYPE aim_items_total counter" in body
    assert 'aim_alerts_total{status="sent"} 1' in body
    assert 'aim_layer_items_7d{layer="hardware"}' in body


# -- read API --------------------------------------------------------------


def test_stats_reports_counters_layers_and_the_disclaimer(client):
    body = client.get("/api/stats").json()
    assert body["counters"]["analyzed"] == 7
    assert body["layers_7d"]["hardware"] >= 1
    assert body["top_entities_7d"][0]["name"]
    assert "not investment advice" in body["disclaimer"].lower()


def test_signals_come_back_newest_first_with_their_analysis(client):
    signals = client.get("/api/signals?limit=3").json()
    assert len(signals) == 3
    first = signals[0]
    assert first["event_type"] and first["layers"] and first["impact_score"] is not None
    assert first["alert_copy"]


@pytest.mark.parametrize(
    "query,check",
    [
        ("layer=models", lambda s: "models" in s["layers"]),
        ("event_type=regulatory_action", lambda s: s["event_type"] == "regulatory_action"),
        ("min_score=70", lambda s: s["impact_score"] >= 70),
        ("entity=Nvidia", lambda s: "Nvidia" in s["entities"]),
    ],
)
def test_signal_filters(client, query, check):
    signals = client.get(f"/api/signals?{query}").json()
    assert signals and all(check(s) for s in signals)


def test_an_unknown_layer_is_rejected_rather_than_ignored(client):
    assert client.get("/api/signals?layer=quantum").status_code == 422


def test_a_single_signal_can_be_fetched(client):
    listed = client.get("/api/signals?limit=1").json()[0]
    fetched = client.get(f"/api/signals/{listed['id']}").json()
    assert fetched["url"] == listed["url"]


def test_a_missing_signal_is_a_404(client):
    assert client.get("/api/signals/999999").status_code == 404


def test_alerts_expose_delivery_status(client):
    alerts = client.get("/api/alerts").json()
    assert alerts[0]["status"] == "sent"
    assert alerts[0]["user_id"] == "ev"


def test_entity_history_reads_back_the_normalized_rows(client):
    history = client.get("/api/entities/nvidia/history").json()
    assert history and history[0]["event_type"] == "regulatory_action"


def test_feeds_report_per_source_fetch_state(client, seeded):
    with db.session(seeded.db_path) as conn:
        db.save_feed_state(conn, "the-verge", "https://x/rss", status="http_500", failed=True)

    feeds = client.get("/api/feeds").json()
    assert feeds[0]["name"] == "the-verge"
    assert feeds[0]["consecutive_failures"] == 1


# -- control API -----------------------------------------------------------


@pytest.mark.parametrize(
    "method,path",
    [("get", "/api/watchlists"), ("post", "/api/watchlists"), ("post", "/api/run"), ("delete", "/api/watchlists/1")],
)
def test_control_endpoints_require_a_token(client, method, path):
    assert getattr(client, method)(path).status_code == 401


def test_a_wrong_token_is_rejected(client):
    response = client.get("/api/watchlists", headers={"Authorization": "Bearer wrong"})
    assert response.status_code == 401


def test_watchlists_can_be_listed_created_and_deactivated(client):
    assert len(client.get("/api/watchlists", headers=auth()).json()) == 1

    created = client.post(
        "/api/watchlists",
        headers=auth(),
        json={
            "user_id": "ana",
            "keywords": ["TSMC", " "],
            "layers": ["hardware"],
            "threshold": 70,
            "channel": "email",
            "email": "ana@example.com",
        },
    )
    assert created.status_code == 201
    body = created.json()
    assert body["keywords"] == ["TSMC"]  # blank keyword dropped
    assert body["active"] is True

    assert client.delete(f"/api/watchlists/{body['id']}", headers=auth()).status_code == 204
    stored = [w for w in client.get("/api/watchlists", headers=auth()).json() if w["id"] == body["id"]]
    assert stored[0]["active"] is False


def test_deleting_an_unknown_watchlist_is_a_404(client):
    assert client.delete("/api/watchlists/999999", headers=auth()).status_code == 404


@pytest.mark.parametrize(
    "payload",
    [
        {"user_id": "ana", "channel": "email"},  # no address for the channel
        {"user_id": "ana", "channel": "sms", "email": "a@b.com"},  # email is not a phone
        {"user_id": "", "channel": "email", "email": "a@b.com"},  # no user
        {"user_id": "ana", "channel": "email", "email": "a@b.com", "threshold": 101},
        {"user_id": "ana", "channel": "email", "email": "a@b.com", "layers": ["quantum"]},
    ],
)
def test_invalid_watchlists_are_rejected_at_the_edge(client, payload):
    assert client.post("/api/watchlists", headers=auth(), json=payload).status_code == 422


def test_run_queues_a_pipeline_run(client):
    response = client.post("/api/run", headers=auth())
    assert response.status_code == 202
    assert response.json()["triggered"] is True


def test_write_endpoints_are_open_in_development_without_a_token(tmp_path):
    """Local development should not need a token; production is checked elsewhere."""
    settings = build_settings(tmp_path, api_token="", env="development")
    with db.session(settings.db_path):
        pass
    with TestClient(create_app(settings, start_scheduler=False)) as test_client:
        assert test_client.get("/api/watchlists").status_code == 200


def test_write_endpoints_fail_closed_in_production_without_a_token(tmp_path):
    settings = build_settings(tmp_path, api_token="", env="production")
    with db.session(settings.db_path):
        pass
    with TestClient(create_app(settings, start_scheduler=False)) as test_client:
        assert test_client.get("/api/watchlists").status_code == 503


# -- exposure posture ------------------------------------------------------
#
# The read API is open on purpose. These pin the things that make that safe:
# operational detail is not public in production, a wedged scheduler stops
# claiming readiness, and the open endpoints are throttled.


def test_metrics_are_open_in_development(client):
    assert client.get("/metrics").status_code == 200


def _production_client(tmp_path, **overrides):
    settings = build_settings(tmp_path, env="production", **overrides)
    with db.session(settings.db_path):
        pass
    return TestClient(create_app(settings, start_scheduler=False))


def test_metrics_require_a_token_in_production(tmp_path):
    """Counter names and volumes are operational intelligence once exposed."""
    test_client = _production_client(tmp_path)

    assert test_client.get("/metrics").status_code == 401
    assert test_client.get("/metrics", headers=auth()).status_code == 200


def test_readyz_fails_when_an_enabled_scheduler_is_not_running(tmp_path):
    """An API that answers while nothing is ingesting is a dead instance."""
    settings = build_settings(tmp_path, run_interval_seconds=900)
    with db.session(settings.db_path):
        pass
    scheduler = PipelineScheduler(settings, runner=lambda: RunReport())
    # Never started: enabled, but no thread behind it.
    test_client = TestClient(create_app(settings, scheduler=scheduler, start_scheduler=False))

    response = test_client.get("/readyz")

    assert response.status_code == 503
    assert response.json()["checks"]["scheduler"] == {
        "enabled": True,
        "alive": False,
        "last_status": "never_run",
    }


def test_readyz_passes_when_the_scheduler_is_deliberately_disabled(client):
    """Manual-run deployments drive the pipeline from cron; that is not a fault."""
    body = client.get("/readyz").json()
    assert body["status"] == "ready"
    assert body["checks"]["scheduler"]["enabled"] is False


def test_requests_over_the_rate_limit_are_refused(tmp_path):
    settings = build_settings(tmp_path, api_rate_limit_per_minute=3)
    with db.session(settings.db_path):
        pass
    test_client = TestClient(create_app(settings, start_scheduler=False))

    codes = [test_client.get("/api/stats").status_code for _ in range(5)]

    assert codes == [200, 200, 200, 429, 429]
    refused = test_client.get("/api/stats")
    assert int(refused.headers["Retry-After"]) > 0


def test_probes_are_never_rate_limited(tmp_path):
    """An orchestrator polling /readyz must not throttle itself out of service."""
    settings = build_settings(tmp_path, api_rate_limit_per_minute=1)
    with db.session(settings.db_path):
        pass
    test_client = TestClient(create_app(settings, start_scheduler=False))

    assert all(test_client.get("/healthz").status_code == 200 for _ in range(10))
    assert all(test_client.get("/readyz").status_code == 200 for _ in range(10))


def test_a_zero_limit_disables_throttling(tmp_path):
    settings = build_settings(tmp_path, api_rate_limit_per_minute=0)
    with db.session(settings.db_path):
        pass
    test_client = TestClient(create_app(settings, start_scheduler=False))

    assert all(test_client.get("/api/stats").status_code == 200 for _ in range(20))


def test_security_headers_are_set(client):
    headers = client.get("/").headers
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["Referrer-Policy"] == "no-referrer"
