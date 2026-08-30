"""The HTTP service: a read-only dashboard plus an authenticated control API.

Split by trust level, because the two halves have different blast radii:

* reads (signals, alerts, stats, entity history) are open, since the dashboard
  is the point and none of it is secret;
* writes (watchlists, manual runs) require a bearer token, since a watchlist is
  someone's phone number and a run costs API calls and possibly SMS messages.

``/healthz`` is a liveness probe - it answers whenever the process is alive.
``/readyz`` is a readiness probe and reports the things that would make this
instance a bad target for traffic: an unreachable or out-of-date database, or a
configuration error.
"""

from __future__ import annotations

import hmac
import logging
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from .. import __version__, db
from ..alerts.copy import DISCLAIMER
from ..config import Settings, get_settings
from ..models import ImpactAnalysis, Layer, Watchlist
from .middleware import (
    RateLimiter,
    RateLimitMiddleware,
    RequestLogMiddleware,
    SecurityHeadersMiddleware,
)
from .schemas import AlertOut, RunOut, SignalOut, WatchlistIn, WatchlistOut
from .scheduler import PipelineScheduler

logger = logging.getLogger(__name__)

DASHBOARD = Path(__file__).with_name("dashboard.html")

#: Four bars, one per layer of the stack, in the dashboard's layer colours.
FAVICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect width="32" height="32" rx="6" fill="#16161a"/>'
    '<rect x="5" y="18" width="4" height="9" fill="#e08a54"/>'
    '<rect x="12" y="13" width="4" height="14" fill="#67b5ae"/>'
    '<rect x="19" y="8" width="4" height="19" fill="#9a9ae0"/>'
    '<rect x="26" y="15" width="4" height="12" fill="#cba76a"/>'
    "</svg>"
).encode("utf-8")


# --------------------------------------------------------------------------
# dependencies
# --------------------------------------------------------------------------


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    """One short-lived connection per request. WAL keeps readers off the writer."""
    conn = db.connect(request.app.state.settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


def require_token_in_production(request: Request) -> None:
    """Guard for endpoints that are safe to open locally but not in production.

    ``/metrics`` names every counter this instance keeps - alert volumes, feed
    health, queue depth. That is fine on a laptop and is operational
    intelligence on the public internet, so production scrapers authenticate.
    """
    settings: Settings = request.app.state.settings
    if settings.is_production:
        require_token(request)


def require_token(request: Request) -> None:
    """Bearer-token guard for every endpoint that writes or spends money."""
    settings: Settings = request.app.state.settings
    if not settings.api_token:
        if settings.is_production:
            # Validation refuses to start production without a token; if one is
            # somehow missing anyway, fail closed rather than open.
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "AIM_API_TOKEN is not configured; write endpoints are disabled",
            )
        return  # development convenience only

    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token, settings.api_token):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "a valid bearer token is required",
            headers={"WWW-Authenticate": "Bearer"},
        )


# --------------------------------------------------------------------------
# row -> response helpers
# --------------------------------------------------------------------------


def _signal_from_row(conn: sqlite3.Connection, row: sqlite3.Row) -> SignalOut:
    analysis: Optional[ImpactAnalysis] = None
    if row["analysis_json"]:
        try:
            analysis = ImpactAnalysis.model_validate_json(row["analysis_json"])
        except ValueError:
            logger.warning("item %s has unreadable analysis_json", row["id"])
    return SignalOut(
        id=row["id"],
        source=row["source"],
        url=row["url"],
        title=row["title"],
        published_at=row["published_at"],
        analyzed_at=row["analyzed_at"],
        event_type=row["event_type"],
        primary_layer=row["primary_layer"],
        layers=analysis.layers if analysis else db.item_layers(conn, row["id"]),
        entities=analysis.entity_names if analysis else db.item_entities(conn, row["id"]),
        impact_score=row["impact_score"],
        confidence=row["confidence"],
        alert_copy=row["alert_copy"],
        model=row["model"],
    )


def _watchlist_out(watchlist: Watchlist) -> WatchlistOut:
    return WatchlistOut(**watchlist.model_dump())


# --------------------------------------------------------------------------
# app factory
# --------------------------------------------------------------------------


def create_app(
    settings: Optional[Settings] = None,
    scheduler: Optional[PipelineScheduler] = None,
    start_scheduler: bool = True,
) -> FastAPI:
    settings = settings or get_settings()
    scheduler = scheduler or PipelineScheduler(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        with db.session(settings.db_path) as conn:
            logger.info("database ready: %s", db.healthcheck(conn))
        for problem in settings.validate():
            logger.log(
                logging.ERROR if problem.level == "error" else logging.WARNING,
                "configuration: %s",
                problem,
            )
        if start_scheduler:
            scheduler.start()
        try:
            yield
        finally:
            if start_scheduler:
                scheduler.stop()

    app = FastAPI(
        title="AI Market Signal",
        version=__version__,
        summary="Informational monitoring of the AI stack. Not investment advice.",
        description=(
            "Tracks hardware, infrastructure, models, and applications, and alerts "
            f"watchlist owners when something market-relevant happens. {DISCLAIMER}"
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.scheduler = scheduler

    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(
        RateLimitMiddleware,
        limiter=RateLimiter(settings.api_rate_limit_per_minute),
        trust_proxy=settings.trust_proxy,
    )
    app.add_middleware(RequestLogMiddleware)

    origins = settings.allowed_origins()
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "DELETE"],
            allow_headers=["Authorization", "Content-Type"],
        )

    # -- dashboard -------------------------------------------------------

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def dashboard() -> HTMLResponse:
        return HTMLResponse(DASHBOARD.read_text(encoding="utf-8"))

    @app.get("/favicon.svg", include_in_schema=False)
    def favicon() -> Response:
        """Served inline so a browser tab does not 404 on every page load."""
        return Response(FAVICON, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})

    # -- probes ----------------------------------------------------------

    @app.get("/healthz", tags=["ops"])
    def healthz() -> Dict[str, Any]:
        """Liveness: the process is up and serving. Cheap on purpose."""
        return {
            "status": "ok",
            "version": __version__,
            "env": settings.env,
            "scheduler": app.state.scheduler.status(),
        }

    @app.get("/readyz", tags=["ops"])
    def readyz() -> JSONResponse:
        """Readiness: this instance can actually do its job right now."""
        checks: Dict[str, Any] = {}
        ready = True
        try:
            conn = db.connect(settings.db_path)
            try:
                checks["database"] = db.healthcheck(conn)
            finally:
                conn.close()
            ready = bool(checks["database"]["up_to_date"])
        except Exception as exc:
            checks["database"] = {"error": str(exc)}
            ready = False

        errors = [str(p) for p in settings.errors()]
        checks["config_errors"] = errors
        if errors:
            ready = False

        # A scheduler that was meant to run and is not is a dead instance
        # wearing a healthy face: the API still answers, but nothing is being
        # ingested or dispatched. Fail readiness so it is replaced.
        sched = app.state.scheduler.status()
        checks["scheduler"] = {
            "enabled": sched["enabled"],
            "alive": sched["alive"],
            "last_status": sched["last_status"],
        }
        if sched["enabled"] and not sched["alive"]:
            ready = False

        payload = {"status": "ready" if ready else "not_ready", "checks": checks}
        return JSONResponse(
            payload,
            status_code=status.HTTP_200_OK if ready else status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    @app.get(
        "/metrics",
        response_class=PlainTextResponse,
        tags=["ops"],
        dependencies=[Depends(require_token_in_production)],
    )
    def metrics(conn: sqlite3.Connection = Depends(get_conn)) -> str:
        """Prometheus text exposition, built from the same counters as `stats`."""
        counters = db.stats(conn)
        sched = app.state.scheduler.status()
        lines = [
            "# HELP aim_items_total Items ingested.",
            "# TYPE aim_items_total counter",
            f"aim_items_total {counters['items']}",
            "# HELP aim_items_analyzed_total Items with a stored impact analysis.",
            "# TYPE aim_items_analyzed_total counter",
            f"aim_items_analyzed_total {counters['analyzed']}",
            "# HELP aim_items_pending Items still awaiting analysis.",
            "# TYPE aim_items_pending gauge",
            f"aim_items_pending {counters['pending']}",
            "# HELP aim_items_abandoned Items that exhausted their analysis attempts.",
            "# TYPE aim_items_abandoned gauge",
            f"aim_items_abandoned {counters['abandoned']}",
            "# HELP aim_watchlists_active Active watchlists.",
            "# TYPE aim_watchlists_active gauge",
            f"aim_watchlists_active {counters['watchlists']}",
            "# HELP aim_alerts_total Alerts by terminal status.",
            "# TYPE aim_alerts_total counter",
            f'aim_alerts_total{{status="sent"}} {counters["alerts_sent"]}',
            f'aim_alerts_total{{status="rate_limited"}} {counters["alerts_rate_limited"]}',
            f'aim_alerts_total{{status="capped"}} {counters["alerts_capped"]}',
            f'aim_alerts_total{{status="failed"}} {counters["alerts_failed"]}',
            "# HELP aim_scheduler_runs_total Pipeline runs attempted by the scheduler.",
            "# TYPE aim_scheduler_runs_total counter",
            f"aim_scheduler_runs_total {sched['runs']}",
            "# HELP aim_scheduler_failures_total Pipeline runs that ended in an error.",
            "# TYPE aim_scheduler_failures_total counter",
            f"aim_scheduler_failures_total {sched['failures']}",
            "# HELP aim_scheduler_healthy 1 when the last run succeeded.",
            "# TYPE aim_scheduler_healthy gauge",
            f"aim_scheduler_healthy {1 if sched['last_status'] in ('ok', 'never_run') else 0}",
        ]
        for layer, count in db.layer_counts(conn).items():
            lines.append(f'aim_layer_items_7d{{layer="{layer}"}} {count}')
        return "\n".join(lines) + "\n"

    # -- read API --------------------------------------------------------

    @app.get("/api/stats", tags=["read"])
    def api_stats(conn: sqlite3.Connection = Depends(get_conn)) -> Dict[str, Any]:
        return {
            "counters": db.stats(conn),
            "layers_7d": db.layer_counts(conn),
            "top_entities_7d": db.top_entities(conn),
            "scheduler": app.state.scheduler.status(),
            "disclaimer": DISCLAIMER,
        }

    @app.get("/api/signals", response_model=List[SignalOut], tags=["read"])
    def api_signals(
        conn: sqlite3.Connection = Depends(get_conn),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        layer: Optional[Layer] = None,
        event_type: Optional[str] = None,
        min_score: Optional[int] = Query(None, ge=0, le=100),
        entity: Optional[str] = None,
    ) -> List[SignalOut]:
        rows = db.list_signals(
            conn,
            limit=limit,
            offset=offset,
            layer=layer.value if layer else None,
            event_type=event_type,
            min_score=min_score,
            entity=entity,
        )
        return [_signal_from_row(conn, row) for row in rows]

    @app.get("/api/signals/{item_id}", response_model=SignalOut, tags=["read"])
    def api_signal(item_id: int, conn: sqlite3.Connection = Depends(get_conn)) -> SignalOut:
        row = db.get_item(conn, item_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no item with id {item_id}")
        return _signal_from_row(conn, row)

    @app.get("/api/alerts", response_model=List[AlertOut], tags=["read"])
    def api_alerts(
        conn: sqlite3.Connection = Depends(get_conn),
        limit: int = Query(50, ge=1, le=200),
    ) -> List[AlertOut]:
        return [
            AlertOut(
                id=row["id"],
                item_id=row["item_id"],
                user_id=row["user_id"],
                channel=row["channel"],
                status=row["status"],
                title=row["title"],
                url=row["url"],
                created_at=row["created_at"],
                sent_at=row["sent_at"],
                error=row["error"],
            )
            for row in db.recent_alerts(conn, limit=limit)
        ]

    @app.get("/api/entities/{name}/history", tags=["read"])
    def api_entity_history(
        name: str,
        conn: sqlite3.Connection = Depends(get_conn),
        limit: int = Query(20, ge=1, le=200),
    ) -> List[Dict[str, Any]]:
        return [dict(row) for row in db.entity_history(conn, name, limit=limit)]

    @app.get("/api/feeds", tags=["read"])
    def api_feeds(conn: sqlite3.Connection = Depends(get_conn)) -> List[Dict[str, Any]]:
        """Per-feed fetch state, so a quietly dead source is visible."""
        return [dict(row) for row in db.feed_states(conn)]

    # -- control API -----------------------------------------------------

    @app.get(
        "/api/watchlists",
        response_model=List[WatchlistOut],
        tags=["control"],
        dependencies=[Depends(require_token)],
    )
    def api_watchlists(conn: sqlite3.Connection = Depends(get_conn)) -> List[WatchlistOut]:
        return [_watchlist_out(w) for w in db.all_watchlists(conn)]

    @app.post(
        "/api/watchlists",
        response_model=WatchlistOut,
        status_code=status.HTTP_201_CREATED,
        tags=["control"],
        dependencies=[Depends(require_token)],
    )
    def api_create_watchlist(
        payload: WatchlistIn, conn: sqlite3.Connection = Depends(get_conn)
    ) -> WatchlistOut:
        watchlist = Watchlist(**payload.model_dump())
        watchlist.id = db.add_watchlist(conn, watchlist)
        logger.info("watchlist %s created for %s", watchlist.id, watchlist.user_id)
        return _watchlist_out(watchlist)

    @app.delete(
        "/api/watchlists/{watchlist_id}",
        status_code=status.HTTP_204_NO_CONTENT,
        tags=["control"],
        dependencies=[Depends(require_token)],
    )
    def api_delete_watchlist(
        watchlist_id: int, conn: sqlite3.Connection = Depends(get_conn)
    ) -> Response:
        if not db.deactivate_watchlist(conn, watchlist_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no watchlist with id {watchlist_id}")
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post(
        "/api/run",
        response_model=RunOut,
        status_code=status.HTTP_202_ACCEPTED,
        tags=["control"],
        dependencies=[Depends(require_token)],
    )
    def api_run() -> RunOut:
        """Ask the scheduler for a run now. Returns immediately; runs in the background."""
        triggered = app.state.scheduler.trigger()
        return RunOut(
            triggered=triggered,
            detail="run queued" if triggered else "a run is already in progress",
            scheduler=app.state.scheduler.status(),
        )

    return app


def get_asgi_app() -> FastAPI:
    """Entry point for ``uvicorn ai_market.web.app:get_asgi_app --factory``."""
    return create_app()
