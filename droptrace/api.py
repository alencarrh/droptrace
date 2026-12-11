"""HTTP API + static dashboard for DropTrace."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .config import Settings, parse_seconds
from .probes import OUTAGE_LABELS
from .stats import build as build_stats
from .sampler import UPDATABLE, Sampler
from .storage import Store
from .trace import trace_path

STATIC_DIR = Path(__file__).parent / "static"

# Vantage points other than this machine report here. The label is what the
# comparison view groups by, so it is deliberately narrow.
SOURCE_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
MAX_AGENT_PROBES = 500
# Accepted within a day of now: a phone with a wrong clock must not be able to
# write probes into last week's record.
AGENT_CLOCK_SLACK_S = 86400.0

# The dashboard is edited in place and reloaded by whoever is watching it, so a
# heuristic-cached app.js is worse than a 304: it can quietly keep running last
# week's UI. Revalidate instead.
NO_CACHE = "no-cache, must-revalidate"


class RevalidatingStaticFiles(StaticFiles):
    """Serve assets so the browser always checks with us before reusing them."""

    async def get_response(self, path: str, scope):  # type: ignore[no-untyped-def]
        response = await super().get_response(path, scope)
        # Covers the 200 and the 304, so a revalidated asset never falls back to
        # heuristic freshness either.
        response.headers["Cache-Control"] = NO_CACHE
        return response


# Presets for the dashboard range selector.
WINDOWS: dict[str, float] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "6h": 21600,
    "24h": 86400,
    "3d": 259200,
    "7d": 604800,
    "all": 0,
}


def _resolve_until(until: float | None) -> float | None:
    """Upper bound of the window, or None meaning "up to now"."""
    return float(until) if until else None


def _is_loopback(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    return host in {"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"}


_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _addressed_to_localhost(request: Request) -> bool:
    """True when the request was sent to ``localhost`` rather than a LAN address."""
    host = (request.headers.get("host") or "").strip().lower()
    if host.startswith("["):                    # [::1]:8777
        name = host[1:].split("]", 1)[0]
    elif host.count(":") == 1:                  # 127.0.0.1:8777
        name = host.split(":", 1)[0]
    else:                                       # bare name, or an unbracketed ::1
        name = host
    return name in _LOCAL_HOSTS


async def _agent_token(store: Store, settings: Settings) -> str:
    """The shared secret for agents, generated once and kept in the database."""
    if settings.agent_token:
        return settings.agent_token
    existing = await store.meta("agent_token")
    if existing:
        return existing
    return await store.meta("agent_token", secrets.token_urlsafe(18)) or ""


async def _guard(request: Request, store: Store, settings: Settings) -> None:
    """Anything that changes state needs the token -- unless it is localhost.

    The dashboard on this machine is trusted (it is the operator's own screen and
    already has the database); a browser on the LAN is not, or anyone on the
    network could start speed tests, wipe the record, or inject probes that look
    like evidence. Reads stay open, which is a privacy choice, not a security one.
    """
    if _is_loopback(request):
        return
    # In Docker the operator's browser does not arrive from loopback, so an
    # opted-in server also trusts a request addressed to localhost.
    if settings.trust_local_host and _addressed_to_localhost(request):
        return
    supplied = (
        request.headers.get("x-agent-token")
        or request.query_params.get("token")
        or request.cookies.get(TOKEN_COOKIE)
        or ""
    )
    expected = await _agent_token(store, settings)
    if not expected or not secrets.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="agent token required")


# ------------------------------------------------------- remote read access
# A browser that is not on this machine may read the dashboard only with a valid
# token: the control token, or the token of a device added from the token panel.
# The first visit carries it as ``?token=``; it is then kept in a cookie and the
# URL is cleaned, so it is not left in the address bar, history or generated links.
TOKEN_COOKIE = "dt_token"
COOKIE_MAX_AGE = 365 * 86400

# Reachable without a read token. The agent endpoints carry their own device
# token; the token panel answers 403 for anyone who is not on this machine; the
# static assets hold no data.
_OPEN_PATHS = {
    "/agent", "/favicon.svg", "/api/agent", "/api/agent/whoami", "/api/agent/targets",
    "/api/agent/info", "/api/agent/devices",
}
_OPEN_PREFIXES = ("/static/", "/api/agent/devices/")
_TOKEN_IN_LOG = re.compile(r"([?&]token=)[^&\s\"']*")


class RedactTokenFilter:
    """Keep ``?token=`` values out of the access log."""

    def filter(self, record) -> bool:  # type: ignore[no-untyped-def]
        if isinstance(record.args, tuple):
            record.args = tuple(
                _TOKEN_IN_LOG.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args
            )
        return True


def _install_log_filter() -> None:
    import logging

    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, RedactTokenFilter) for f in logger.filters):
        logger.addFilter(RedactTokenFilter())


class RemoteReadGate:
    """ASGI middleware: outside this machine, every read needs a valid token."""

    def __init__(self, app, settings: Settings, store: Store) -> None:  # type: ignore[no-untyped-def]
        self.app = app
        self.settings = settings
        self.store = store

    async def _valid(self, token: str) -> bool:
        if not token:
            return False
        expected = await _agent_token(self.store, self.settings)
        if expected and secrets.compare_digest(token, expected):
            return True
        return await self.store.agent_by_token(token) is not None

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        path = request.url.path
        if (
            _is_loopback(request)
            or (self.settings.trust_local_host and _addressed_to_localhost(request))
            or path in _OPEN_PATHS
            or path.startswith(_OPEN_PREFIXES)
        ):
            return await self.app(scope, receive, send)

        auth = request.headers.get("authorization") or ""
        candidates = [
            ("header", request.headers.get("x-agent-token") or ""),
            ("header", auth[7:].strip() if auth.lower().startswith("bearer ") else ""),
            ("query", request.query_params.get("token") or ""),
            ("cookie", request.cookies.get(TOKEN_COOKIE) or ""),
        ]
        for origin, token in candidates:
            if not await self._valid(token):
                continue
            is_page = not path.startswith("/api/")
            if origin == "query" and is_page and request.method == "GET":
                rest = [(k, v) for k, v in request.query_params.multi_items() if k != "token"]
                from urllib.parse import urlencode

                location = path + (f"?{urlencode(rest)}" if rest else "")
                response = PlainTextResponse("", status_code=303, headers={"Location": location})
                response.set_cookie(
                    TOKEN_COOKIE, token, max_age=COOKIE_MAX_AGE, httponly=True,
                    samesite="lax", path="/",
                )
                response.headers["Cache-Control"] = "no-store"
                return await response(scope, receive, send)
            return await self.app(scope, receive, send)

        if path.startswith("/api/"):
            response = JSONResponse({"detail": "token required"}, status_code=401)
        else:
            response = PlainTextResponse(
                "401 - token required. Open this page with ?token=<token>.", status_code=401
            )
        response.headers["Cache-Control"] = "no-store"
        return await response(scope, receive, send)


def _resolve_since(window: str | float | None, since: float | None) -> float:
    if since is not None:
        return float(since)
    if window is None:
        return time.time() - WINDOWS["1h"]
    if isinstance(window, (int, float)):
        return time.time() - float(window)
    key = str(window).strip().lower()
    if key in WINDOWS:
        seconds = WINDOWS[key]
        return 0.0 if seconds == 0 else time.time() - seconds
    seconds = parse_seconds(key)
    if seconds is None:
        seconds = WINDOWS["1h"]
    return 0.0 if seconds <= 0 else time.time() - seconds


def _enrich_incident(row: dict) -> dict:
    row = dict(row)
    if row.get("ongoing"):
        row["duration_s"] = round(max(0.0, time.time() - float(row["started_at"])), 1)
    row["label"] = OUTAGE_LABELS.get(row.get("scope") or "", row.get("scope") or "Connectivity lost")
    row["failed_targets"] = [t for t in (row.get("failed_targets") or "").split(",") if t]
    if isinstance(row.get("detail"), str):
        with contextlib.suppress(json.JSONDecodeError, TypeError):
            row["detail"] = json.loads(row["detail"])
    return row


def create_app(settings: Settings, store: Store, sampler: Sampler) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await store.connect()
        with contextlib.suppress(Exception):
            await store.prune(settings.retention_days)
        if settings.auto_start:
            await sampler.start()
        try:
            yield
        finally:
            if sampler.running:
                await sampler.stop("shutdown")
            await store.close()

    app = FastAPI(
        title="DropTrace",
        version="0.2.0",
        summary="Continuous connectivity monitoring with outage evidence",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.store = store
    app.state.sampler = sampler
    app.add_middleware(RemoteReadGate, settings=settings, store=store)
    _install_log_filter()

    if STATIC_DIR.is_dir():
        app.mount("/static", RevalidatingStaticFiles(directory=STATIC_DIR), name="static")

    # ------------------------------------------------------------------ pages
    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "index.html", headers={"Cache-Control": NO_CACHE}
        )

    @app.get("/stats", include_in_schema=False)
    async def stats_page() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "stats.html", headers={"Cache-Control": NO_CACHE}
        )

    @app.get("/agent", include_in_schema=False)
    async def agent_page() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "agent.html", headers={"Cache-Control": NO_CACHE}
        )

    @app.get("/favicon.svg", include_in_schema=False)
    async def favicon() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "favicon.svg",
            media_type="image/svg+xml",
            headers={"Cache-Control": NO_CACHE},
        )

    # ------------------------------------------------------------------- api
    # ---------------------------------------------------------- read cache
    # A few seconds of cache for the three expensive reads. Two reasons: the
    # probes land every few seconds anyway, so a payload this fresh is what the
    # page would have computed a moment ago; and the dashboard polls, so without
    # this a wide window re-runs a 1.3s aggregation every few seconds and every
    # request queues behind it on the single SQLite connection -- which is how
    # clicking a range turned into a ten-second wait.
    #
    # The past does not change; only the newest rounds do. So the wider the
    # window, the less a few seconds of new probes move any number, and the longer
    # the same aggregation can be reused instead of re-scanning every row. A read
    # is therefore (1) kept for a time that grows with the window, (2) served
    # stale while it is rebuilt behind the request -- nobody waits on a re-scan
    # that only moved the newest rounds -- and (3) built once even when several
    # clients (browser tabs, the phone and Mac agents) ask for it at the same time.
    read_cache: dict[str, tuple[float, Any]] = {}
    inflight: dict[str, asyncio.Task] = {}
    cache_ttl = 6.0
    cache_generation = 0

    def window_ttl(window: str | float | None, since: float | None = None) -> float:
        """Seconds a read of this window stays fresh."""
        if since is not None:
            seconds = max(0.0, time.time() - float(since))
        elif window is None:
            seconds = WINDOWS["1h"]
        elif isinstance(window, (int, float)):
            seconds = float(window)
        else:
            key = str(window).strip().lower()
            seconds = WINDOWS.get(key)
            if seconds is None:
                seconds = parse_seconds(key)
            if seconds is None:
                seconds = WINDOWS["1h"]
            if seconds <= 0:                       # "all"
                seconds = 30 * 86400
        if seconds <= 3600:
            return cache_ttl
        if seconds <= 6 * 3600:
            return 20.0
        if seconds <= 86400:
            return 45.0
        if seconds <= 7 * 86400:
            return 90.0
        return 180.0

    def cache_clear() -> None:
        nonlocal cache_generation
        cache_generation += 1
        read_cache.clear()

    def _build_once(key: str, build) -> asyncio.Task:
        task = inflight.get(key)
        if task is not None and not task.done():
            return task
        generation = cache_generation

        async def run() -> Any:
            try:
                value = await build()
                if generation == cache_generation:          # a reset in between invalidates it
                    if len(read_cache) >= 32:
                        read_cache.pop(min(read_cache, key=lambda k: read_cache[k][0]), None)
                    read_cache[key] = (time.monotonic(), value)
                return value
            finally:
                inflight.pop(key, None)

        task = asyncio.ensure_future(run())
        # A background rebuild nobody awaits must not die silently with an unretrieved exception.
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        inflight[key] = task
        return task

    async def cached(key: str, build, ttl: float | None = None):
        ttl = cache_ttl if ttl is None else ttl
        hit = read_cache.get(key)
        if hit:
            age = time.monotonic() - hit[0]
            if age < ttl:
                return hit[1]
            if age < max(ttl * 10, 120.0):
                _build_once(key, build)                     # refresh behind the request
                return hit[1]
        return await _build_once(key, build)

    @app.get("/api/health")
    async def health() -> dict:
        return {
            "ok": True,
            "running": sampler.running,
            "samples": await store.count(),
            "ts": time.time(),
        }

    @app.get("/api/config")
    async def config() -> dict:
        shown = settings.to_dict()
        shown.pop("agent_token", None)            # never hand the secret to a reader
        return {
            "settings": shown,
            "windows": WINDOWS,
            "updatable": sorted(UPDATABLE),
        }

    @app.get("/api/status")
    async def status() -> dict:
        payload = sampler.snapshot()
        payload["stored"] = {
            "total": await store.count(),
            "latency": await store.count("latency"),
            "speed": await store.count("speed"),
            "first_ts": await store.first_ts(),
        }
        payload["current_incidents"] = [_enrich_incident(r) for r in await store.current_incidents()]
        return payload

    @app.get("/api/targets")
    async def targets() -> dict:
        return {"targets": sampler.targets_snapshot()}

    @app.get("/api/summary")
    async def summary(
        window: str | None = Query(None, description="1m, 5m, 1h, 6h, 24h, 3d, 7d, all or seconds"),
        since: float | None = Query(None, description="Explicit epoch lower bound"),
        until: float | None = Query(None, description="Explicit epoch upper bound"),
    ) -> dict:
        start = _resolve_since(window, since)
        end = _resolve_until(until)
        data = await cached(
            f"summary:{window}:{since}:{until}", lambda: store.summary(start, end),
            ttl=window_ttl(window, since),
        )
        data["window"] = window or "1h"
        data["until"] = end
        data["uptime"]["downtime_pct"] = (
            round(100.0 - data["uptime"]["up_pct"], 3)
            if data["uptime"].get("up_pct") is not None
            else None
        )
        return data

    @app.get("/api/series")
    async def series(
        window: str | None = Query(None),
        since: float | None = Query(None),
        until: float | None = Query(None),
        max_points: int = Query(600, ge=10, le=5000),
    ) -> dict:
        start = _resolve_since(window, since)
        end = _resolve_until(until)

        async def build() -> dict:
            return {
                "since": start,
                "until": end,
                "generated_at": time.time(),
                "raw_cutoff": await store.raw_cutoff(),
                "latency": await store.series("latency", start, max_points, end),
                "speed": await store.series("speed", start, max_points, end),
                "rounds": await store.round_states(start, max_points, end),
                "incidents": [
                    _enrich_incident(r)
                    for r in await store.incidents(start, limit=500, until=end)
                ],
            }

        return await cached(
            f"series:{window}:{since}:{until}:{max_points}", build, ttl=window_ttl(window, since)
        )

    @app.get("/api/samples")
    async def samples(
        kind: str | None = Query(None, pattern="^(latency|speed)$"),
        limit: int = Query(50, ge=1, le=1000),
    ) -> dict:
        return {"samples": await store.recent(kind, limit)}

    @app.get("/api/rounds")
    async def rounds(limit: int = Query(3, ge=1, le=50)) -> dict:
        return {"rounds": await store.recent_rounds(limit)}

    @app.get("/api/incidents")
    async def incidents(
        window: str | None = Query(None),
        since: float | None = Query(None),
        until: float | None = Query(None),
        limit: int = Query(200, ge=1, le=5000),
    ) -> dict:
        start = _resolve_since(window, since)
        end = _resolve_until(until)
        rows = [_enrich_incident(r) for r in await store.incidents(start, limit, end)]
        # An ongoing outage that started before the window is still relevant.
        ongoing = [
            _enrich_incident(r)
            for r in await store.current_incidents()
            if not end or r["started_at"] <= end
        ]
        return {
            "incidents": rows,
            "ongoing": ongoing,
            "stats": await store.incident_stats(start, end),
        }

    @app.get("/api/export.csv")
    async def export_csv(
        window: str | None = Query(None),
        since: float | None = Query(None),
        until: float | None = Query(None),
        kind: str | None = Query(None, pattern="^(latency|speed)$"),
    ) -> PlainTextResponse:
        start = _resolve_since(window, since) if (window or since) else None
        body = await store.to_csv(start, kind, _resolve_until(until))
        stamp = time.strftime("%Y%m%d-%H%M%S")
        return PlainTextResponse(
            body,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="droptrace-samples-{stamp}.csv"'},
        )

    @app.get("/api/incidents.csv")
    async def export_incidents(
        window: str | None = Query(None),
        since: float | None = Query(None),
        until: float | None = Query(None),
    ) -> PlainTextResponse:
        start = _resolve_since(window, since) if (window or since) else 0.0
        body = await store.incidents_to_csv(start, _resolve_until(until))
        stamp = time.strftime("%Y%m%d-%H%M%S")
        return PlainTextResponse(
            body,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="droptrace-outages-{stamp}.csv"'},
        )

    # --------------------------------------------------------------- control
    @app.post("/api/control/start")
    async def control_start(request: Request) -> dict:
        await _guard(request, store, settings)
        await sampler.start()
        return sampler.snapshot()

    @app.post("/api/control/stop")
    async def control_stop(request: Request) -> dict:
        await _guard(request, store, settings)
        await sampler.stop("stopped by user")
        return sampler.snapshot()

    @app.post("/api/control/config")
    async def control_config(request: Request, payload: dict = Body(...)) -> dict:
        """Change cadence / payload size / targets while running."""
        await _guard(request, store, settings)
        applied = sampler.update_settings(payload)
        # Different knobs mean different numbers: do not keep serving the old ones.
        cache_clear()
        rejected = sorted(set(payload) - set(applied))
        shown = settings.to_dict()
        shown.pop("agent_token", None)
        return {"applied": applied, "rejected": rejected, "settings": shown}

    @app.post("/api/probe")
    async def probe(request: Request, kind: str = Query("all", pattern="^(all|latency|speed)$")) -> dict:
        await _guard(request, store, settings)
        if not sampler.running:
            if kind in ("latency", "all"):
                await sampler.run_once("latency")
            if kind in ("speed", "all"):
                await sampler.run_once("speed")
            return {"ran": kind, "running": False}
        sampler.request_run(kind)
        # A manual probe should show up at once, not after the cache expires.
        cache_clear()
        return {"requested": kind, "running": True}

    @app.post("/api/reset")
    async def reset(
        request: Request,
        kind: str | None = Query(None, pattern="^(latency|speed)$"),
        confirm: str | None = Query(None),
    ) -> dict:
        """Delete stored measurements. Requires an explicit confirmation.

        A bare POST here erases the evidence the tool exists to collect, and it is
        one curl away from doing it by accident -- as happened once while testing
        something else. The dashboard sends the flag; a human at a terminal has to
        type it.
        """
        await _guard(request, store, settings)
        if confirm != "yes":
            raise HTTPException(
                status_code=400,
                detail="this deletes stored measurements; repeat with ?confirm=yes",
            )
        removed = await store.clear(kind)
        cache_clear()
        sampler.counts = {"latency": 0, "speed": 0, "errors": 0, "rounds": 0}
        sampler.last_round = None
        sampler.last_speed = None
        sampler.bytes_used = 0
        # The dashboard reads the last test from these two, so leaving them set
        # shows a speed test whose samples were just deleted.
        if kind in (None, "speed"):
            sampler.last_quick = None
            sampler.last_sustained = None
            sampler.speed_progress = None
        sampler._publish({"type": "reset", "removed": removed})
        return {"removed": removed}

    @app.get("/api/traces")
    async def traces(
        window: str | None = Query(None),
        since: float | None = Query(None),
        until: float | None = Query(None),
        trigger: str | None = Query(None, pattern="^(drop|baseline|manual)$"),
        limit: int = Query(50, ge=1, le=500),
    ) -> dict:
        """The hop lists on record, newest first."""
        start = _resolve_since(window, since)
        end = _resolve_until(until)
        rows = await store.traces(start, end, trigger=trigger, limit=limit)
        return {"traces": rows, "total": await store.count_traces()}

    @app.post("/api/trace")
    async def trace_now(request: Request) -> dict:
        """Trace the path right now, and keep it.

        The sampler traces by itself when a drop begins; this is the "do it now"
        for a person who is watching the connection misbehave and wants the hop
        list before it recovers.
        """
        await _guard(request, store, settings)
        if not settings.trace_host:
            raise HTTPException(status_code=400, detail="tracing is off (TRACE_HOST is empty)")
        result = await trace_path(
            settings.trace_host,
            timeout=settings.trace_timeout,
            hop_timeout=settings.trace_hop_timeout,
            max_hops=settings.trace_max_hops,
        )
        result["trigger"] = "manual"
        result["id"] = await store.add_trace(result)
        sampler.last_trace = result
        sampler._publish({"type": "trace", "trace": result})
        return result

    @app.get("/api/failures")
    async def failures(
        window: str | None = Query(None),
        since: float | None = Query(None),
        until: float | None = Query(None),
        limit: int = Query(200, ge=1, le=5000),
    ) -> dict:
        start = _resolve_since(window, since)
        rows = await store.failures(start, _resolve_until(until), limit)
        return {"since": start, "count": len(rows), "failures": rows}

    @app.get("/api/stats")
    async def stats(
        window: str | None = Query(None),
        since: float | None = Query(None),
        until: float | None = Query(None),
    ) -> dict:
        """Consolidated figures for the statistics page, across both tiers."""
        start = _resolve_since(window, since)
        end = _resolve_until(until) or time.time()
        payload = await cached(
            f"stats:{window}:{since}:{until}", lambda: store.stats(start, end),
            ttl=window_ttl(window, since),
        )
        data = build_stats(payload, start, end)
        data["window"]["label"] = window or "1h"
        return data

    @app.get("/api/devices/live")
    async def devices_live() -> dict:
        """Which vantage points reported in the last minute, right now.

        The statistics page polls this every few seconds so the on/off pill
        tracks the devices themselves rather than the last statistics load: with
        auto refresh off (or set to ten minutes) a device that keeps reporting
        would otherwise still go "off" a minute after the page was drawn.
        """
        now = time.time()
        seen = await store.last_seen()
        return {
            "now": now,
            "devices": [
                {"source": source, "last_seen_ago_s": round(max(0.0, now - ts), 1)}
                for source, ts in sorted(seen.items())
            ],
        }

    # ------------------------------------------------------------ vantage points
    def _device_links(source: str, token: str) -> dict:
        """The two ways to attach this device, ready to copy."""
        from .launcher import local_urls

        urls = [
            url.rstrip("/") for _label, url in local_urls(settings.web_port, settings.bind)
            if "127.0.0.1" not in url
        ]
        base = urls[0] if urls else f"http://127.0.0.1:{settings.web_port}"
        return {
            "browser_agent": f"{base}/agent?token={token}",
            "python_agent": (
                f"python3 -m droptrace agent --server {base} --token {token}"
                f" --source {source}"
            ),
        }

    @app.get("/api/agent/info")
    async def agent_info(request: Request) -> dict:
        """The devices you have added, and the token that controls this server.

        Loopback only: it hands out tokens, and a LAN visitor must not be able to
        read them -- otherwise the protection would be pointless.
        """
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="local access only")
        control = await _agent_token(store, settings)
        agents = await store.agents()
        devices = []
        for source, row in sorted(agents.items()):
            token = row.get("token") or ""
            devices.append({
                "source": source,
                "token": token,
                "platform": row.get("platform") or "",
                "agent": row.get("agent") or "",
                "first_seen": row.get("first_seen"),
                "last_seen": row.get("last_seen"),
                "probes": row.get("probes") or 0,
                "links": _device_links(source, token) if token else {},
            })
        return {
            "control_token": control,
            "bind": settings.bind,
            "reachable": settings.bind not in ("127.0.0.1", "localhost"),
            "devices": devices,
        }

    @app.post("/api/agent/devices")
    async def add_device(request: Request, body: dict = Body(...)) -> dict:
        """Add a device (or rotate its token). Localhost only."""
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="local access only")
        source = str(body.get("source") or "").strip()
        if not SOURCE_LABEL.match(source) or source == "local":
            raise HTTPException(
                status_code=422,
                detail="use letters, digits, dot, dash or underscore (max 32)",
            )
        token = secrets.token_urlsafe(18)
        device = await store.add_agent(source, token)
        device["links"] = _device_links(source, token)
        return device

    @app.delete("/api/agent/devices/{source}")
    async def remove_device(request: Request, source: str) -> dict:
        """Revoke a device: its token stops working immediately."""
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="local access only")
        removed = await store.drop_agent(source)
        if not removed:
            raise HTTPException(status_code=404, detail="no such device")
        return {"removed": source}

    @app.get("/api/agent/whoami")
    async def agent_whoami(token: str = Query("")) -> dict:
        """What this token will file measurements under, for the confirm screen."""
        device = await store.agent_by_token(token)
        if not device:
            raise HTTPException(status_code=401, detail="unknown device token")
        return {
            "source": device["source"],
            "platform": device.get("platform") or "",
            "agent": device.get("agent") or "",
            "probes": device.get("probes") or 0,
        }

    @app.get("/api/agent/targets")
    async def agent_targets() -> dict:
        """The probe list, so an agent measures the same things this machine does."""
        if not sampler.targets:
            sampler.refresh_targets()
        return {
            "targets": [
                {
                    "name": t.name, "role": t.role, "kind": t.kind, "host": t.host,
                    "ports": list(t.ports), "probe_name": t.probe_name,
                    "fact_check": t.fact_check,
                }
                for t in sampler.targets if not t.fact_check
            ]
        }

    @app.post("/api/agent")
    async def agent_ingest(request: Request, body: dict = Body(...)) -> dict:
        """Probes reported by another vantage point on the network.

        Stored verbatim with the agent's label and never allowed to decide this
        machine's verdict: a phone on flaky Wi-Fi must not be able to raise an
        outage here, and equally must not be able to hide one.
        """
        supplied = (
            request.headers.get("x-agent-token")
            or request.query_params.get("token")
            or str(body.get("token") or "")
        )
        device = await store.agent_by_token(supplied)
        if not device:
            raise HTTPException(
                status_code=401,
                detail="unknown device token -- add this device from the dashboard first",
            )
        # The label comes from the token, never from the body: a device cannot
        # file measurements under another device's name, by accident or otherwise.
        source = device["source"]
        probes = body.get("probes")
        if not isinstance(probes, list) or not probes:
            raise HTTPException(status_code=422, detail="no probes")
        if len(probes) > MAX_AGENT_PROBES:
            raise HTTPException(status_code=413, detail="too many probes")

        now = time.time()
        rows = []
        for item in probes:
            if not isinstance(item, dict):
                continue
            try:
                ts = float(item.get("ts") or now)
            except (TypeError, ValueError):
                continue
            if abs(ts - now) > AGENT_CLOCK_SLACK_S:
                continue
            ms = item.get("probe_ms")
            try:
                ms = float(ms) if ms is not None else None
            except (TypeError, ValueError):
                ms = None
            rows.append({
                "ts": ts,
                "kind": "latency",
                "source": source,
                "target": str(item.get("target") or "unknown")[:64],
                "role": str(item.get("role") or "internet")[:16],
                "ok": bool(item.get("ok")),
                "probe_ms": ms,
                "error": (str(item.get("error"))[:200] if item.get("error") else None),
                "round_id": int(item.get("round_id") or int(ts * 1000)),
            })
        if not rows:
            raise HTTPException(status_code=422, detail="no usable probes")
        await store.add_many(rows)
        await store.record_agent(
            source,
            platform=str(body.get("platform") or "")[:40],
            agent=str(body.get("agent") or "")[:16],
            probes=len(rows),
        )
        sampler._publish({"type": "remote", "source": source, "probes": len(rows)})
        return {"stored": len(rows), "source": source}

    # ------------------------------------------------------------------- sse
    @app.get("/api/events")
    async def events(request: Request) -> StreamingResponse:
        queue = sampler.subscribe()

        async def stream():
            try:
                yield _sse({"type": "hello", "state": sampler.snapshot(), "ts": time.time()})
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    yield _sse(event)
            except asyncio.CancelledError:
                raise
            finally:
                sampler.unsubscribe(queue)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return app


def _sse(payload: dict) -> str:
    return f"event: {payload.get('type', 'message')}\ndata: {json.dumps(payload)}\n\n"
