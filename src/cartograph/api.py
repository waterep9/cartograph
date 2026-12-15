"""FastAPI 接口层。

分层约定：**路由只做参数校验、鉴权与幂等封装，业务全部下沉到 service 模块**，
同一套能力可被 CLI / 演练脚本 / 单测直接调用，不依赖 HTTP。
"""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from . import catalog, classification, events, governance, ingest, lineage, metrics as metrics_mod, search, security, webhooks
from .clock import Clock
from .db import Database
from .errors import CartographError, PayloadTooLarge, RateLimited, Unauthorized
from .metrics import MetricRegistry


@dataclass
class Settings:
    db_path: str = os.environ.get("CARTOGRAPH_DB", "data/cartograph.db")
    token_file: str = os.environ.get("CARTOGRAPH_TOKEN_FILE", "data/admin.token")
    start_worker: bool = os.environ.get("CARTOGRAPH_WORKER", "1") not in ("0", "false", "no")
    worker_interval: float = float(os.environ.get("CARTOGRAPH_WORKER_INTERVAL", "0.3"))
    rate_capacity: float = float(os.environ.get("CARTOGRAPH_RATE_CAPACITY", "600"))
    rate_refill: float = float(os.environ.get("CARTOGRAPH_RATE_REFILL", "300"))
    max_body_bytes: int = int(os.environ.get("CARTOGRAPH_MAX_BODY_BYTES", str(2 * 1024 * 1024)))
    lease_seconds: float = float(os.environ.get("CARTOGRAPH_DELIVERY_LEASE", "30"))
    max_attempts: int = int(os.environ.get("CARTOGRAPH_DELIVERY_MAX_ATTEMPTS", "5"))
    backoff_base: float = float(os.environ.get("CARTOGRAPH_DELIVERY_BACKOFF_BASE", "2.0"))
    backoff_cap: float = float(os.environ.get("CARTOGRAPH_DELIVERY_BACKOFF_CAP", "300"))
    delivery_timeout: float = float(os.environ.get("CARTOGRAPH_DELIVERY_TIMEOUT", "3.0"))
    webhook_allowed_hosts: list[str] = field(
        default_factory=lambda: [
            h.strip()
            for h in os.environ.get("CARTOGRAPH_WEBHOOK_ALLOWED_HOSTS", "").split(",")
            if h.strip()
        ]
    )
    static_dir: str = field(default_factory=lambda: os.path.join(os.path.dirname(__file__), "static"))


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------


class KeyIn(BaseModel):
    name: str
    scopes: list[str]


class AssetIn(BaseModel):
    namespace: str
    kind: str = "table"
    domain: str = ""
    owner: str = ""
    steward: str = ""
    description: str = ""
    tier: str = "medium"
    lifecycle: str = "active"
    policy: str = "backward"
    tags: list[str] = Field(default_factory=list)
    source: str = ""
    external_id: str = ""
    columns: list[dict[str, Any]] | None = None


class AssetPatch(BaseModel):
    description: str | None = None
    owner: str | None = None
    steward: str | None = None
    domain: str | None = None
    tier: str | None = None
    tags: list[str] | None = None
    policy: str | None = None
    lifecycle: str | None = None
    expected_revision: int | None = None


class SchemaIn(BaseModel):
    columns: list[dict[str, Any]]
    note: str = ""
    expected_version: int | None = None


class LineageIn(BaseModel):
    src_asset: str
    dst_asset: str
    src_column: str = ""
    dst_column: str = ""
    kind: str = "copy"
    job: str = ""


class CommentIn(BaseModel):
    comment: str = ""


class SuggestionDecisionIn(BaseModel):
    sensitivity: int | None = None


class WaiverIn(BaseModel):
    asset_id: str
    rule_id: str
    reason: str
    expires_at: float | None = None
    ttl_seconds: float | None = None


class WebhookIn(BaseModel):
    url: str
    events: list[str] = Field(default_factory=lambda: ["*"])
    secret: str | None = None
    description: str = ""


class IngestIn(BaseModel):
    source: str
    batch_id: str
    assets: list[dict[str, Any]]


class ScanIn(BaseModel):
    asset_ids: list[str] | None = None


# ---------------------------------------------------------------------------
# 依赖与辅助
# ---------------------------------------------------------------------------


def authenticate(request: Request) -> security.Principal:
    state = request.app.state
    header = request.headers.get("authorization") or ""
    if not header.lower().startswith("bearer "):
        raise Unauthorized("缺少 Bearer 令牌")
    principal = security.resolve_token(state.db, header[7:].strip())
    allowed, _ = state.buckets.allow(principal.key_id, 1.0, time.time())
    if not allowed:
        state.metrics.inc("cartograph_http_rate_limited_total", {"key": principal.name})
        raise RateLimited("请求过于频繁", retry_after=1.0)
    request.state.principal = principal
    return principal


def guard(principal: security.Principal, *scopes: str) -> security.Principal:
    security.require(principal, *scopes)
    return principal


def bootstrap_admin(db: Database, now: float, settings: Settings) -> str:
    """确保存在引导管理员密钥，并把明文令牌写入 token 文件（只存摘要）。"""
    token_path = Path(settings.token_file)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    row = db.one("SELECT id, revoked_at FROM api_keys WHERE name='bootstrap-admin'")
    if row is not None and row["revoked_at"] is None and token_path.exists():
        text = token_path.read_text(encoding="utf-8").strip()
        if text:
            return text
    if row is None:
        created = security.create_api_key(db, now, "bootstrap-admin", ["*"])
        token = created["token"]
    else:
        # 令牌文件丢失：轮换 bootstrap-admin 的密钥材料
        import hashlib

        token = "sk_" + os.urandom(4).hex() + "." + os.urandom(24).hex()
        prefix = token[3:].split(".", 1)[0]
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with db.write() as conn:
            conn.execute(
                "UPDATE api_keys SET prefix=?, digest=?, revoked_at=NULL WHERE id=?",
                (prefix, digest, row["id"]),
            )
    token_path.write_text(token + "\n", encoding="utf-8")
    try:
        os.chmod(token_path, 0o600)
    except OSError:  # pragma: no cover - Windows 上可能不支持
        pass
    return token


def _idempotent(request: Request, method: str, path: str, body: Any, produce) -> JSONResponse:
    """幂等封装：produce(now) -> (status, body_dict)。同键同体返回首次响应，同键异体 409。"""
    state = request.app.state
    now = state.clock.now()
    key = (request.headers.get("idempotency-key") or "").strip()[:200]
    if key:
        cached = security.idempotent_lookup(state.db, key, method, path, body)
        if cached is not None:
            status, cached_body = cached
            return JSONResponse(status_code=status, content=cached_body)
    status, result = produce(now)
    if key:
        security.idempotent_store(state.db, now, key, method, path, status, result, request_body=body)
    return JSONResponse(status_code=status, content=result)


def create_app(settings: Settings | None = None, clock: Clock | None = None) -> FastAPI:
    settings = settings or Settings()
    clock = clock or Clock()
    db = Database(settings.db_path)
    metrics = MetricRegistry()
    buckets = security.TokenBucket(settings.rate_capacity, settings.rate_refill)
    dispatcher = webhooks.Dispatcher(
        db,
        clock,
        lease_seconds=settings.lease_seconds,
        max_attempts=settings.max_attempts,
        backoff_base=settings.backoff_base,
        backoff_cap=settings.backoff_cap,
        timeout=settings.delivery_timeout,
        allowed_hosts=settings.webhook_allowed_hosts or None,
    )
    index = search.SearchIndex(db)
    stop_event = threading.Event()
    worker_thread: threading.Thread | None = None

    def worker_loop() -> None:
        while not stop_event.is_set():
            try:
                summary = dispatcher.tick(clock.now())
                for key in ("delivered", "retried", "dead", "lost", "reclaimed", "dead_reclaimed"):
                    if summary.get(key):
                        metrics.inc("cartograph_delivery_attempts_total", {"outcome": key}, summary[key])
            except Exception as exc:  # pragma: no cover - 后台线程守护
                metrics.inc("cartograph_worker_errors_total", {"error": type(exc).__name__})
                try:
                    db.set_meta("worker.last_error", repr(exc)[:300])
                except Exception:
                    pass
            stop_event.wait(settings.worker_interval)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal worker_thread
        bootstrap_admin(db, clock.now(), settings)
        if settings.start_worker:
            stop_event.clear()
            worker_thread = threading.Thread(target=worker_loop, name="cartograph-worker", daemon=True)
            worker_thread.start()
        try:
            yield
        finally:
            stop_event.set()
            if worker_thread is not None:
                worker_thread.join(timeout=3.0)

    app = FastAPI(
        title="Cartograph",
        version="1.0.0",
        description="数据目录与元数据治理平台：Schema 契约、字段级血缘、分级治理、变更审批、事件投递",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.db = db
    app.state.clock = clock
    app.state.metrics = metrics
    app.state.buckets = buckets
    app.state.dispatcher = dispatcher
    app.state.index = index

    # -- 异常与横切 --------------------------------------------------------
    @app.exception_handler(CartographError)
    async def handle_error(request: Request, exc: CartographError):
        headers = {"Retry-After": "1"} if isinstance(exc, RateLimited) else None
        return JSONResponse(status_code=exc.status, content=exc.as_dict(), headers=headers)

    @app.middleware("http")
    async def observe(request: Request, call_next):
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > settings.max_body_bytes:
            return JSONResponse(
                status_code=413,
                content={"error": PayloadTooLarge.code, "message": "请求体超过大小限制", "detail": {"max_bytes": settings.max_body_bytes}},
            )
        response = await call_next(request)
        try:
            metrics.inc(
                "cartograph_http_requests_total",
                {"method": request.method, "status": str(response.status_code)},
            )
        except Exception:
            pass
        return response

    # -- 基础 --------------------------------------------------------------
    @app.get("/healthz")
    def healthz(request: Request):
        return {
            "status": "ok",
            "db": "ok",
            "revision": db.revision(),
            "worker_running": bool(worker_thread and worker_thread.is_alive()),
            "time": clock.now(),
        }

    @app.get("/metrics")
    def prometheus_metrics(request: Request, principal: security.Principal = Depends(authenticate)):
        guard(principal, "metrics")
        return PlainTextResponse(metrics.render(db, clock.now()), media_type="text/plain; version=0.0.4")

    @app.get("/")
    def console(request: Request):
        index_path = os.path.join(settings.static_dir, "index.html")
        if os.path.exists(index_path):
            return FileResponse(index_path, media_type="text/html; charset=utf-8")
        return JSONResponse({"name": "Cartograph", "message": "控制台静态资源未找到，请直接使用 /api/* 接口"})

    # -- 密钥管理 ----------------------------------------------------------
    @app.post("/api/keys", status_code=201)
    def create_key(payload: KeyIn, request: Request, principal: security.Principal = Depends(authenticate)):
        guard(principal, "admin")
        now = clock.now()
        created = security.create_api_key(db, now, payload.name, payload.scopes)
        security.append_audit(db, now, principal.name, "key.created", "key", created["key_id"], {"name": payload.name, "scopes": created["scopes"]})
        return created

    @app.get("/api/keys")
    def get_keys(principal: security.Principal = Depends(authenticate)):
        guard(principal, "admin")
        return {"items": security.list_keys(db)}

    @app.delete("/api/keys/{key_id}")
    def delete_key(key_id: str, principal: security.Principal = Depends(authenticate)):
        guard(principal, "admin")
        now = clock.now()
        security.revoke_key(db, now, key_id)
        security.append_audit(db, now, principal.name, "key.revoked", "key", key_id, {})
        return {"key_id": key_id, "revoked": True}

    # -- 资产 --------------------------------------------------------------
    @app.post("/api/assets", status_code=201)
    def create_asset(payload: AssetIn, request: Request, principal: security.Principal = Depends(authenticate)):
        guard(principal, "asset:write")
        body = payload.model_dump()

        def produce(now: float):
            asset = catalog.create_asset(db, now, principal.name, body)
            return 201, asset

        return _idempotent(request, "POST", "/api/assets", body, produce)

    @app.get("/api/assets")
    def get_assets(
        kind: str | None = None,
        domain: str | None = None,
        lifecycle: str | None = None,
        tier: str | None = None,
        owner: str | None = None,
        tag: str | None = None,
        limit: int = 50,
        offset: int = 0,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "read")
        return catalog.list_assets(
            db, kind=kind, domain=domain, lifecycle=lifecycle, tier=tier, owner=owner, tag=tag, limit=limit, offset=offset
        )

    @app.get("/api/assets/{asset_id}")
    def get_asset(asset_id: str, principal: security.Principal = Depends(authenticate)):
        guard(principal, "read")
        asset = catalog.get_asset(db, asset_id, include=("lineage",))
        gov = governance.evaluate(db, clock.now(), asset_id=asset_id)
        asset["governance"] = {"findings": gov["findings"], "summary": gov["summary"]}
        return asset

    @app.patch("/api/assets/{asset_id}")
    def patch_asset(
        asset_id: str,
        payload: AssetPatch,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "asset:write")
        data = payload.model_dump(exclude_unset=True)
        expected = data.pop("expected_revision", None)
        return catalog.update_asset(db, clock.now(), principal.name, asset_id, data, expected_revision=expected)

    @app.put("/api/assets/{asset_id}/schema")
    def put_schema(
        asset_id: str,
        payload: SchemaIn,
        request: Request,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "schema:write")
        body = payload.model_dump()

        def produce(now: float):
            result = catalog.put_schema(
                db,
                now,
                principal.name,
                asset_id,
                body["columns"],
                note=body.get("note", ""),
                expected_version=body.get("expected_version"),
            )
            return 200, result

        return _idempotent(request, "PUT", f"/api/assets/{asset_id}/schema", body, produce)

    @app.get("/api/assets/{asset_id}/schema/versions")
    def get_versions(asset_id: str, principal: security.Principal = Depends(authenticate)):
        guard(principal, "read")
        return {"asset_id": asset_id, "versions": catalog.list_versions(db, asset_id)}

    @app.get("/api/assets/{asset_id}/schema/versions/{version}")
    def get_version(asset_id: str, version: int, principal: security.Principal = Depends(authenticate)):
        guard(principal, "read")
        return catalog.get_version(db, asset_id, version)

    @app.get("/api/assets/{asset_id}/schema/diff")
    def schema_diff(
        asset_id: str,
        from_ver: int = Query(..., alias="from"),
        to_ver: int = Query(..., alias="to"),
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "read")
        return catalog.diff_versions(db, asset_id, from_ver, to_ver)

    @app.post("/api/assets/{asset_id}/classification/scan")
    def scan_asset(asset_id: str, principal: security.Principal = Depends(authenticate)):
        guard(principal, "classification:write")
        return classification.scan_asset(db, clock.now(), principal.name, asset_id)

    @app.get("/api/assets/{asset_id}/lineage")
    def asset_lineage(
        asset_id: str,
        depth: int = 3,
        direction: str = "both",
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "read")
        return lineage.graph(db, asset_id, depth=depth, direction=direction)

    @app.get("/api/assets/{asset_id}/impact")
    def asset_impact(
        asset_id: str,
        column: str = "",
        direction: str = "downstream",
        depth: int = 6,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "read")
        return lineage.impact(db, asset_id, column=column, direction=direction, depth=depth)

    # -- 变更单 ------------------------------------------------------------
    @app.get("/api/changes")
    def get_changes(
        status: str | None = None,
        asset_id: str | None = None,
        limit: int = 50,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "read")
        return {"items": catalog.list_changes(db, status=status, asset_id=asset_id, limit=limit)}

    @app.get("/api/changes/{change_id}")
    def get_change(change_id: str, principal: security.Principal = Depends(authenticate)):
        guard(principal, "read")
        return catalog.get_change(db, change_id)

    @app.post("/api/changes/{change_id}/approve")
    def approve_change(
        change_id: str,
        payload: CommentIn,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "schema:approve")
        return catalog.approve_change(db, clock.now(), principal.name, change_id, comment=payload.comment)

    @app.post("/api/changes/{change_id}/reject")
    def reject_change(
        change_id: str,
        payload: CommentIn,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "schema:approve")
        return catalog.reject_change(db, clock.now(), principal.name, change_id, comment=payload.comment)

    # -- 血缘 --------------------------------------------------------------
    @app.post("/api/lineage/edges", status_code=201)
    def create_edge(payload: LineageIn, principal: security.Principal = Depends(authenticate)):
        guard(principal, "lineage:write")
        edge, created = lineage.add_edge(
            db,
            clock.now(),
            payload.src_asset,
            payload.dst_asset,
            src_column=payload.src_column,
            dst_column=payload.dst_column,
            kind=payload.kind,
            job=payload.job,
            actor=principal.name,
        )
        return JSONResponse(status_code=201 if created else 200, content={"edge": edge, "created": created})

    @app.get("/api/lineage/edges")
    def get_edges(asset_id: str | None = None, principal: security.Principal = Depends(authenticate)):
        guard(principal, "read")
        return {"items": lineage.list_edges(db, asset_id=asset_id)}

    @app.delete("/api/lineage/edges/{edge_id}")
    def delete_edge(edge_id: str, principal: security.Principal = Depends(authenticate)):
        guard(principal, "lineage:write")
        return lineage.remove_edge(db, clock.now(), edge_id, actor=principal.name)

    # -- 分类建议 ----------------------------------------------------------
    @app.get("/api/classification/suggestions")
    def get_suggestions(
        asset_id: str | None = None,
        status: str | None = "open",
        limit: int = 200,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "read")
        return {"items": classification.list_suggestions(db, asset_id=asset_id, status=status, limit=limit)}

    @app.post("/api/classification/suggestions/{suggestion_id}/accept")
    def accept_suggestion(
        suggestion_id: str,
        payload: SuggestionDecisionIn | None = None,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "classification:write")
        sensitivity = payload.sensitivity if payload else None
        return classification.accept_suggestion(
            db, clock.now(), principal.name, suggestion_id, sensitivity=sensitivity
        )

    @app.post("/api/classification/suggestions/{suggestion_id}/reject")
    def reject_suggestion(suggestion_id: str, principal: security.Principal = Depends(authenticate)):
        guard(principal, "classification:write")
        return classification.reject_suggestion(db, clock.now(), principal.name, suggestion_id)

    @app.post("/api/classification/scan")
    def scan_all(payload: ScanIn | None = None, principal: security.Principal = Depends(authenticate)):
        guard(principal, "classification:write")
        asset_ids = payload.asset_ids if payload else None
        return classification.scan_all(db, clock.now(), principal.name, asset_ids)

    # -- 治理 --------------------------------------------------------------
    @app.get("/api/governance/rules")
    def get_rules(principal: security.Principal = Depends(authenticate)):
        guard(principal, "read")
        return governance.evaluate(db, clock.now())["rules"]

    @app.get("/api/governance/findings")
    def get_findings(
        asset_id: str | None = None,
        rule_id: str | None = None,
        severity: str | None = None,
        include_waived: bool = False,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "read")
        return governance.evaluate(
            db, clock.now(), asset_id=asset_id, rule_id=rule_id, severity=severity, include_waived=include_waived
        )

    @app.post("/api/governance/waivers", status_code=201)
    def create_waiver(payload: WaiverIn, principal: security.Principal = Depends(authenticate)):
        guard(principal, "waiver:write")
        created = governance.create_waiver(
            db,
            clock.now(),
            principal.name,
            payload.asset_id,
            payload.rule_id,
            payload.reason,
            expires_at=payload.expires_at,
            ttl_seconds=payload.ttl_seconds,
        )
        return JSONResponse(status_code=201, content=created)

    @app.get("/api/governance/waivers")
    def get_waivers(
        asset_id: str | None = None,
        include_inactive: bool = False,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "read")
        return {"items": governance.list_waivers(db, clock.now(), asset_id=asset_id, include_inactive=include_inactive)}

    @app.post("/api/governance/waivers/{waiver_id}/revoke")
    def revoke_waiver(waiver_id: str, principal: security.Principal = Depends(authenticate)):
        guard(principal, "waiver:write")
        return governance.revoke_waiver(db, clock.now(), principal.name, waiver_id)

    # -- 搜索 --------------------------------------------------------------
    @app.get("/api/search")
    def do_search(
        q: str = "",
        kind: str | None = None,
        domain: str | None = None,
        lifecycle: str | None = None,
        tier: str | None = None,
        owner: str | None = None,
        tag: str | None = None,
        sensitivity: str | None = None,
        limit: int = 20,
        offset: int = 0,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "read")
        return index.query(
            q,
            kind=kind,
            domain=domain,
            lifecycle=lifecycle,
            tier=tier,
            owner=owner,
            tag=tag,
            sensitivity=sensitivity,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/search/suggest")
    def suggest_columns(q: str, limit: int = 5, principal: security.Principal = Depends(authenticate)):
        guard(principal, "read")
        return {"items": index.propose_columns(q, limit=limit)}

    @app.get("/api/search/stats")
    def search_stats(principal: security.Principal = Depends(authenticate)):
        guard(principal, "read")
        return index.stats()

    # -- Webhook -----------------------------------------------------------
    @app.post("/api/webhooks", status_code=201)
    def create_webhook(payload: WebhookIn, principal: security.Principal = Depends(authenticate)):
        guard(principal, "webhook:admin")
        created = webhooks.create_webhook(
            db,
            clock.now(),
            payload.url,
            events=payload.events,
            secret=payload.secret,
            description=payload.description,
            actor=principal.name,
            allowed_hosts=settings.webhook_allowed_hosts or None,
        )
        return created

    @app.get("/api/webhooks")
    def get_webhooks(include_revoked: bool = False, principal: security.Principal = Depends(authenticate)):
        guard(principal, "webhook:admin")
        return {"items": webhooks.list_webhooks(db, include_revoked=include_revoked)}

    @app.delete("/api/webhooks/{webhook_id}")
    def delete_webhook(webhook_id: str, principal: security.Principal = Depends(authenticate)):
        guard(principal, "webhook:admin")
        return webhooks.revoke_webhook(db, clock.now(), webhook_id, actor=principal.name)

    @app.get("/api/webhooks/deliveries")
    def get_deliveries(
        webhook_id: str | None = None,
        state: str | None = None,
        limit: int = 50,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "webhook:admin")
        return {"items": dispatcher.list(webhook_id=webhook_id, state=state, limit=limit)}

    @app.get("/api/webhooks/deliveries/{delivery_id}")
    def get_delivery(delivery_id: str, principal: security.Principal = Depends(authenticate)):
        guard(principal, "webhook:admin")
        return dispatcher.get(delivery_id)

    @app.post("/api/webhooks/deliveries/{delivery_id}/replay")
    def replay_delivery(delivery_id: str, principal: security.Principal = Depends(authenticate)):
        guard(principal, "webhook:admin")
        return dispatcher.replay(clock.now(), delivery_id, actor=principal.name)

    # -- 事件 / 审计 / 总览 -------------------------------------------------
    @app.get("/api/events")
    def get_events(
        after_seq: int = 0,
        limit: int = 50,
        type: str | None = None,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "read")
        return {"items": events.list_events(db, after_seq=after_seq, limit=limit, event_type=type)}

    @app.get("/api/audit")
    def get_audit(
        limit: int = 50,
        action: str | None = None,
        object_type: str | None = None,
        object_id: str | None = None,
        actor: str | None = None,
        principal: security.Principal = Depends(authenticate),
    ):
        guard(principal, "audit")
        limit = max(1, min(int(limit), 500))
        sql = "SELECT seq, ts, actor, action, object_type, object_id, detail, prev_hash, hash FROM audit WHERE 1=1"
        params: list[Any] = []
        for column, value in (("action", action), ("object_type", object_type), ("object_id", object_id), ("actor", actor)):
            if value:
                sql += f" AND {column}=?"
                params.append(value)
        sql += " ORDER BY seq DESC LIMIT ?"
        params.append(limit)
        items = []
        for row in db.query(sql, params):
            items.append(
                {
                    "seq": int(row["seq"]),
                    "ts": row["ts"],
                    "actor": row["actor"],
                    "action": row["action"],
                    "object_type": row["object_type"],
                    "object_id": row["object_id"],
                    "detail": json.loads(row["detail"]),
                    "prev_hash": row["prev_hash"],
                    "hash": row["hash"],
                }
            )
        return {"items": items}

    @app.get("/api/audit/verify")
    def verify_audit(principal: security.Principal = Depends(authenticate)):
        guard(principal, "audit")
        return security.verify_audit_chain(db)

    @app.get("/api/overview")
    def get_overview(principal: security.Principal = Depends(authenticate)):
        guard(principal, "read")
        return metrics_mod.overview(db, clock.now())

    # -- 批量摄入 ----------------------------------------------------------
    @app.post("/api/ingest")
    def ingest_assets(payload: IngestIn, request: Request, principal: security.Principal = Depends(authenticate)):
        security.require(principal, "asset:write")
        security.require(principal, "schema:write")
        body = payload.model_dump()

        def produce(now: float):
            return 200, ingest.ingest_batch(db, now, principal.name, body)

        return _idempotent(request, "POST", "/api/ingest", body, produce)

    return app
