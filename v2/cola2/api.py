import os
import sqlite3
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import (
    agent,
    attendance,
    catalog,
    cleanup,
    connections,
    connectors,
    delivery,
    identity,
    maintenance,
    media,
    protection,
    reclaim,
    refill,
    seed_issues,
    seed_sync,
    sites,
    subscriptions,
    tasks,
    watches,
)
from .common import digest, fail, now, token
from .db import ROOT, Database, Unavailable
from .fence import ENV, Fence


def error(req, status, code, message):
    return JSONResponse(
        {
            "code": code,
            "message": message,
            "requestId": req.state.trace,
            "fieldErrors": {},
            "allowedActions": [],
        },
        status_code=status,
    )


def build(root=ROOT / ".runtime", sink=None, assets=ROOT / "web" / "dist", hub=None):
    production = os.getenv("COLA2_PROFILE") == "production"
    store = Database(root)

    @asynccontextmanager
    async def lifespan(app):
        end = observer = maintain = worker = seeds = gate = None
        try:
            try:
                if production and not os.environ.get(ENV):
                    raise Unavailable("WRITER_FENCED")
                if os.environ.get(ENV):
                    try:
                        gate = Fence(os.environ[ENV])
                        owner = gate.read()
                        if owner["writer"] != "v2" or not store.file.is_file():
                            raise Unavailable("WRITER_FENCED")
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        raise Unavailable("WRITER_FENCED") from exc
                store.start()
                with store.transaction() as db:
                    imported = db.execute("SELECT * FROM legacy_import").fetchone()
                    handoff = db.execute("SELECT * FROM handover").fetchone()
                    if gate or handoff:
                        if not (
                            gate
                            and handoff
                            and imported
                            and handoff["owner"] == imported["owner"]
                            and handoff["generation"] == owner.get("generation")
                        ):
                            raise Unavailable("WRITER_FENCED")
                    app.state.writer_gate = gate
                app.state.writer_generation = handoff["generation"] if handoff else None
                app.state.rehearsal = bool(imported and not handoff)
                if app.state.rehearsal:
                    # Never load operator credentials or start any external worker.
                    app.state.hub = connectors.Hub()
                else:
                    app.state.hub = connections.load(store, hub)
                    if production:
                        from .release import NoSandbox, validate

                        validate(store, app.state.hub)
                        app.state.sink = NoSandbox()
                    else:
                        app.state.sink = sink or delivery.Sandbox(
                            root / "sandbox.sqlite3"
                        )
                    subscriptions.restore_bindings(store, app.state.hub)
                    delivery.recover(store, app.state.sink, app.state.hub)
                    app.state.receiver = attendance.Client()
                    observer = tasks.start(
                        store, app.state.hub, app.state.sink, app.state.receiver
                    )
                    maintain = maintenance.start(store, app.state.hub)
                    seeds = seed_sync.start(store, app.state.receiver)
                    worker = media.start(store, app.state.hub)
                    end = subscriptions.start_worker(
                        store, app.state.hub, app.state.sink
                    )
            except (ValueError, TypeError, KeyError, connectors.Problem):
                store.reason = "CONNECTOR_CONFIG"
            except Unavailable as err:
                store.reason = str(err)
                if store.reason == "WRITER_FENCED" and gate:
                    # A fenced health endpoint must not block the authorized writer.
                    gate.close()
            except (OSError, sqlite3.Error):
                store.reason = "STORAGE_UNAVAILABLE"
            async with agent.serve(app, store):
                yield
        finally:
            if seeds:
                seeds()
            if worker:
                worker()
            if maintain:
                maintain()
            if end:
                end()
            if observer:
                observer()
            store.close()
            if gate:
                gate.close()

    app = FastAPI(
        title="Cola 2" if production else "Cola 2 · 本地开发",
        version="2.0.0-rc19" if production else "2.0.0-dev",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.store = store
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost"]
        if production
        else ["127.0.0.1", "localhost", "testserver"],
    )

    @app.middleware("http")
    async def boundary(req: Request, call_next):
        req.state.trace = token()
        response = await call_next(req)
        response.headers["X-Request-ID"] = req.state.trace
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"
        )
        response.headers["Cache-Control"] = (
            "public,max-age=31536000,immutable"
            if req.url.path.startswith("/assets/") and response.status_code == 200
            else "no-store"
        )
        return response

    @app.exception_handler(HTTPException)
    async def http(req, exc):
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        return error(
            req,
            exc.status_code,
            detail.get("code", "HTTP_ERROR"),
            detail.get("message", "请求的资源不可用"),
        )

    @app.exception_handler(RequestValidationError)
    async def validation(req, exc):
        hints = {
            "id": "站点 ID 需为 2–31 位，以小写字母开头，只包含小写字母、数字和下划线",
            "priority": "优先级需为 1–9999 的整数",
            "category": "请输入有效的站内分类编号",
            "episode": "请重新选择集数",
            "Idempotency-Key": "请求编号无效，请返回列表重新选择资源",
            "query": "片名需为 1–80 个字符",
            "password": "请检查密码长度",
            "username": "请检查用户名格式",
            "sites": "一次最多查询 32 个站点",
        }
        key = exc.errors()[0]["loc"][-1]
        return error(
            req, 422, "INVALID_INPUT", hints.get(key, "请检查必填项和字段格式")
        )

    @app.exception_handler(sqlite3.Error)
    async def storage(req, exc):
        return error(req, 503, "STORAGE", "存储暂不可用，请稍后核对结果")

    @app.get("/healthz")
    def health():
        return JSONResponse(
            {
                "mode": "diagnostic"
                if store.reason
                else "rehearsal"
                if app.state.rehearsal
                else "connected"
                if app.state.hub.sites
                else "sandbox",
                "reason": store.reason,
            },
            status_code=503 if store.reason else 200,
        )

    def protect(req: Request):

        if store.reason:
            fail(503, store.reason, "实例处于诊断模式，业务访问已关闭")
        if req.method not in ("GET", "HEAD") and (
            req.headers.get("origin") != str(req.base_url).rstrip("/")
            or req.headers.get("x-cola-request") != "v2"
        ):
            fail(403, "ORIGIN", "请求来源无效")
        if (
            app.state.rehearsal
            and (req.method, req.url.path)
            not in {
                ("GET", "/api/v2/bootstrap/status"),
                ("POST", "/api/v2/sessions"),
                ("DELETE", "/api/v2/sessions/current"),
                ("GET", "/api/v2/me"),
                ("GET", "/api/v2/me/subscriptions"),
                ("GET", "/api/v2/me/records"),
                ("GET", "/api/v2/admin/migration"),
                ("GET", "/api/v2/admin/seed-issues"),
            }
            and not (
                req.method == "GET"
                and req.scope.get("endpoint")
                in (delivery.record, delivery.subscription_detail, seed_issues.detail)
            )
        ):
            fail(409, "REHEARSAL", "旧库演练仅供核对，未开启任务执行")
        sid = req.cookies.get(identity.COOKIE)
        if sid:
            with store.transaction() as db:
                row = db.execute(
                    "SELECT seen,idle FROM sessions WHERE digest=?", (digest(sid),)
                ).fetchone()
            if row and row["seen"] < now() - 60 and row["seen"] + row["idle"] > now():
                with store.transaction(True) as db:
                    db.execute(
                        "UPDATE sessions SET seen=? WHERE digest=? AND seen+idle>? AND expires>?",
                        (now(), digest(sid), now(), now()),
                    )

    for router in [
        identity.router,
        agent.router,
        sites.router,
        connections.router,
        catalog.router,
        delivery.router,
        subscriptions.router,
        protection.router,
        tasks.router,
        cleanup.router,
        watches.router,
        reclaim.router,
        seed_issues.router,
        refill.router,
        media.router,
        attendance.router,
    ]:
        app.include_router(router, prefix="/api/v2", dependencies=[Depends(protect)])
    app.router.routes.append(agent.route(app, store))
    if (assets / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=assets / "assets"))

    @app.get("/{route:path}", include_in_schema=False)
    def index(route: str):
        if route not in {
            "",
            "setup",
            "login",
            "activate",
            "home",
            "search",
            "records",
            "subscriptions",
            "tasks/me",
            "tasks/system",
            "account",
            "admin/users",
            "admin/sites",
            "admin/connections",
            "watches",
            "cleanup",
            "admin/reclaim",
            "admin/seed-issues",
            "admin/refill",
            "metadata",
            "subtitles",
            "notifications",
            "admin/scrape",
            "admin/notifications",
        }:
            raise HTTPException(404)
        if not (assets / "index.html").is_file():
            raise HTTPException(503)
        return FileResponse(assets / "index.html")

    return app


app = build()
