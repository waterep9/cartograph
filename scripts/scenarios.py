"""端到端演练（全部走 HTTP 协议，进程内起 ASGI + 手动时钟，可重复运行）。

用法：

    python scripts/scenarios.py            # 跑全部
    python scripts/scenarios.py 3 10       # 只跑编号 3 和 10

每个场景使用独立的临时数据库与时钟，互不污染。Webhook 场景在本地起一个真实
HTTP 接收端校验 HMAC 签名；退避/租约场景用手动时钟推进，不依赖真实等待。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from fastapi.testclient import TestClient  # noqa: E402

from cartograph import security, webhooks  # noqa: E402
from cartograph.api import Settings, create_app  # noqa: E402
from cartograph.clock import ManualClock  # noqa: E402


def col(name, type_="string", nullable=True, default=None, description="", sensitivity=0, tags=None, previous_name=None):
    out = {"name": name, "type": type_, "nullable": nullable, "default": default, "description": description, "sensitivity": sensitivity, "tags": tags or []}
    if previous_name:
        out["previous_name"] = previous_name
    return out


BASE_COLS = [col("id", "bigint", nullable=False), col("email", "string", description="邮箱"), col("amount", "decimal")]


class Sink:
    """本地 HTTP 接收端：记录请求并按预设队列返回状态码。"""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.statuses: list[int] = []
        sink = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                sink.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                status = sink.statuses.pop(0) if sink.statuses else 200
                self.send_response(status)
                self.end_headers()

            def log_message(self, *args):
                return

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/hook"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Drill:
    def __init__(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="cartograph-drill-")
        self.clock = ManualClock()
        self.settings = Settings(
            db_path=os.path.join(self.dir, "drill.db"),
            token_file=os.path.join(self.dir, "admin.token"),
            start_worker=False,
            rate_capacity=1e6,
            rate_refill=1e6,
            backoff_base=2.0,
            backoff_cap=60.0,
            max_attempts=3,
        )
        self.app = create_app(self.settings, self.clock)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.db = self.app.state.db
        self.tokens: dict[str, str] = {"admin": open(self.settings.token_file, encoding="utf-8").read().strip()}
        self._key("alice", ["read", "asset:write", "schema:write", "lineage:write", "classification:write", "waiver:write"])
        self._key("bob", ["read", "schema:approve", "audit", "metrics"])
        self._key("collector", ["read", "asset:write", "schema:write"])
        self._key("reader", ["read"])
        self._key("ops", ["read", "asset:write", "webhook:admin"])

    def _key(self, name: str, scopes: list[str]) -> str:
        key = security.create_api_key(self.db, self.clock.now(), name, scopes)
        self.tokens[name] = key["token"]
        return key["token"]

    def h(self, who: str = "alice", **extra) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[who]}", **extra}

    def create_asset(self, who="alice", namespace="ods.orders", columns=None, **overrides):
        body = {
            "namespace": namespace, "kind": "table", "domain": "trade", "owner": "team-a", "steward": "alice",
            "description": "演练用数据资产表，描述文字足够长。", "tier": "medium", "tags": ["drill"],
            "columns": [dict(c) for c in (columns if columns is not None else BASE_COLS)],
        }
        body.update(overrides)
        res = self.client.post("/api/assets", headers=self.h(who), json=body)
        assert res.status_code == 201, res.text
        return res.json()

    def close(self) -> None:
        try:
            self.client.__exit__(None, None, None)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 场景
# ---------------------------------------------------------------------------


def s01_lifecycle_and_optimistic_lock(d: Drill):
    asset = d.create_asset(namespace="ods.life", lifecycle="proposed")
    r1 = d.client.patch(f"/api/assets/{asset['id']}", headers=d.h("alice"), json={"lifecycle": "active", "expected_revision": 1})
    assert r1.status_code == 200 and r1.json()["revision"] == 2
    stale = d.client.patch(f"/api/assets/{asset['id']}", headers=d.h("alice"), json={"owner": "team-x", "expected_revision": 1})
    assert stale.status_code == 409 and stale.json()["detail"]["current_revision"] == 2
    bad = d.client.patch(f"/api/assets/{asset['id']}", headers=d.h("alice"), json={"lifecycle": "proposed"})
    assert bad.status_code == 422
    r2 = d.client.patch(f"/api/assets/{asset['id']}", headers=d.h("alice"), json={"lifecycle": "archived"})
    assert r2.status_code == 200
    terminal = d.client.patch(f"/api/assets/{asset['id']}", headers=d.h("alice"), json={"lifecycle": "active"})
    assert terminal.status_code == 422
    return "proposed→active→archived，过期 revision 409，终态拒绝回退"


def s02_compatible_schema_evolution(d: Drill):
    asset = d.create_asset(namespace="ods.compat")
    aid = asset["id"]
    r = d.client.put(f"/api/assets/{aid}/schema", headers=d.h("alice"), json={
        "columns": BASE_COLS + [col("channel", "string", description="渠道")], "note": "add nullable channel",
    })
    assert r.status_code == 200 and r.json()["applied"] is True and r.json()["version"] == 2
    # 类型放宽 string→text 兼容
    cols = [col("id", "bigint", nullable=False), col("email", "text"), col("amount", "decimal"), col("channel", "string")]
    r2 = d.client.put(f"/api/assets/{aid}/schema", headers=d.h("alice"), json={"columns": cols})
    assert r2.status_code == 200 and r2.json()["version"] == 3
    assert [x["kind"] for x in r2.json()["diff"]] == ["TYPE_CHANGED"]
    assert r2.json()["backward_ok"] and r2.json()["forward_ok"]
    # 仅改注解：不产生新版本
    annotated = [dict(c) for c in cols]
    annotated[1] = {**annotated[1], "description": "用户邮箱", "sensitivity": 3, "tags": ["pii.email"]}
    r3 = d.client.put(f"/api/assets/{aid}/schema", headers=d.h("alice"), json={"columns": annotated})
    assert r3.status_code == 200 and r3.json()["version"] == 3 and r3.json()["annotations_updated"]
    versions = d.client.get(f"/api/assets/{aid}/schema/versions", headers=d.h("reader")).json()["versions"]
    assert [v["version"] for v in versions] == [3, 2, 1]
    diff = d.client.get(f"/api/assets/{aid}/schema/diff?from=1&to=3", headers=d.h("reader")).json()
    assert {x["kind"] for x in diff["diff"]} == {"ADDED", "TYPE_CHANGED"}
    return "新增可空列/类型放宽自动生效，注解原地更新不产生版本噪音"


def s03_breaking_change_four_eyes_and_stale(d: Drill):
    up = d.create_asset(namespace="dwd.wide", columns=[
        col("id", "bigint", nullable=False), col("email", "string", sensitivity=3, tags=["pii.email"]), col("amount", "decimal"),
    ])
    down = d.create_asset(namespace="dws.rollup", columns=[col("email", "string", sensitivity=3, tags=["pii.email"]), col("total", "decimal")])
    e = d.client.post("/api/lineage/edges", headers=d.h("alice"), json={
        "src_asset": up["id"], "src_column": "email", "dst_asset": down["id"], "dst_column": "email", "kind": "copy", "job": "rollup_daily",
    })
    assert e.status_code == 201
    breaking = d.client.put(f"/api/assets/{up['id']}/schema", headers=d.h("alice"), json={
        "columns": [col("id", "bigint", nullable=False), col("amount", "decimal")], "note": "合规下线 email",
    })
    assert breaking.status_code == 200 and breaking.json()["applied"] is False
    change = breaking.json()["pending_change"]
    assert change["impact"]["total_assets"] == 1
    assert change["impact"]["restricted_columns"][0]["column"] == "email"
    # 申请人自批 403
    assert d.client.post(f"/api/changes/{change['id']}/approve", headers=d.h("alice"), json={"comment": "self"}).status_code == 403
    # 管理员（非申请人）批准
    approved = d.client.post(f"/api/changes/{change['id']}/approve", headers=d.h("admin"), json={"comment": "合规要求，批准"})
    assert approved.status_code == 200
    assert approved.json()["asset"]["schema_version"] == 2
    assert [c["name"] for c in approved.json()["asset"]["columns"]] == ["id", "amount"]
    # 新变更单遇到兼容演进 → stale
    pending = d.client.put(f"/api/assets/{up['id']}/schema", headers=d.h("alice"), json={"columns": [col("id", "bigint", nullable=False)]}).json()["pending_change"]
    compat = d.client.put(f"/api/assets/{up['id']}/schema", headers=d.h("alice"), json={
        "columns": [col("id", "bigint", nullable=False), col("amount", "decimal"), col("memo", "string")],
    })
    assert compat.status_code == 200 and compat.json()["applied"] is True
    stale = d.client.post(f"/api/changes/{pending['id']}/approve", headers=d.h("admin"), json={"comment": "late"})
    assert stale.status_code == 409
    assert d.client.get(f"/api/changes/{pending['id']}", headers=d.h("reader")).json()["status"] == "stale"
    return "不兼容变更携带下游影响面并需二人复核；schema 前进后旧变更自动 stale"


def s04_ingest_batch_atomic_and_idempotent(d: Drill):
    body = {
        "source": "hive", "batch_id": "20261215-01",
        "assets": [
            {"external_id": "db.orders", "namespace": "ods.hive_orders", "kind": "table", "owner": "trade", "steward": "alice", "description": "Hive 采集的订单表，描述足够长。", "columns": [col("id", "bigint", nullable=False), col("email", "string")]},
            {"external_id": "db.users", "namespace": "ods.hive_users", "kind": "table", "owner": "user", "steward": "alice", "description": "Hive 采集的用户表，描述足够长。", "columns": [col("id", "bigint", nullable=False), col("email", "string")]},
        ],
    }
    first = d.client.post("/api/ingest", headers=d.h("collector"), json=body)
    assert first.status_code == 200 and first.json()["created"] == 2
    replay = d.client.post("/api/ingest", headers=d.h("collector"), json=body)
    assert replay.status_code == 200 and replay.json()["replayed"] is True
    changed = json.loads(json.dumps(body))
    changed["assets"][0]["description"] = "内容变化但批次号相同，必须拒绝。"
    conflict = d.client.post("/api/ingest", headers=d.h("collector"), json=changed)
    assert conflict.status_code == 409
    bad = {"source": "hive", "batch_id": "atomic-fail", "assets": [
        {"external_id": "x1", "namespace": "ods.atomic_one", "columns": [col("id", "bigint")]},
        {"external_id": "x2", "namespace": "ods.atomic_two", "columns": [{"name": "bad", "type": "unknown_type"}]},
    ]}
    failed = d.client.post("/api/ingest", headers=d.h("collector"), json=bad)
    assert failed.status_code == 422
    assert d.client.get("/api/assets?limit=100", headers=d.h("reader")).json()["total"] == 2
    # 不兼容 schema 推送走同一审批门禁
    push = {"source": "hive", "batch_id": "20261215-02", "assets": [
        {"external_id": "db.orders", "namespace": "ods.hive_orders", "columns": [col("id", "bigint", nullable=False)]},
    ]}
    res = d.client.post("/api/ingest", headers=d.h("collector"), json=push)
    assert res.status_code == 200 and res.json()["changes_proposed"] == 1
    assert res.json()["items"][0]["schema_action"] == "proposed"
    return "批次幂等 + 同批异体 409 + 整批回滚 + 采集 schema 走审批门禁"


def s05_lineage_cycle_and_precision(d: Drill):
    a = d.create_asset(namespace="ods.src", columns=[col("id", "bigint"), col("email", "string"), col("amount", "decimal")])
    b = d.create_asset(namespace="dwd.mid", columns=[col("src_id", "bigint"), col("user_email", "string", sensitivity=3), col("amount", "decimal")])
    c = d.create_asset(namespace="ads.report", columns=[col("email", "string", sensitivity=3), col("gmv", "decimal")], tier="high")
    for payload in (
        {"src_asset": a["id"], "src_column": "id", "dst_asset": b["id"], "dst_column": "src_id", "job": "j1"},
        {"src_asset": a["id"], "src_column": "email", "dst_asset": b["id"], "dst_column": "user_email", "job": "j1"},
        {"src_asset": b["id"], "src_column": "user_email", "dst_asset": c["id"], "dst_column": "email", "job": "j2"},
        {"src_asset": b["id"], "src_column": "amount", "dst_asset": c["id"], "dst_column": "gmv", "job": "j2"},
    ):
        assert d.client.post("/api/lineage/edges", headers=d.h("alice"), json=payload).status_code == 201
    cycle = d.client.post("/api/lineage/edges", headers=d.h("alice"), json={"src_asset": c["id"], "dst_asset": a["id"], "job": "bad"})
    assert cycle.status_code == 409 and cycle.json()["detail"]["cycle"][0] == cycle.json()["detail"]["cycle"][-1]
    email_impact = d.client.get(f"/api/assets/{a['id']}/impact?column=email", headers=d.h("reader")).json()
    assert [(x["asset_name"], x["column"]) for x in email_impact["impacted_columns"]] == [("dwd.mid", "user_email"), ("ads.report", "email")]
    assert len(email_impact["restricted_columns"]) == 2
    id_impact = d.client.get(f"/api/assets/{a['id']}/impact?column=id", headers=d.h("reader")).json()
    assert [x["asset_name"] for x in id_impact["impacted_assets"]] == ["dwd.mid"]
    whole = d.client.get(f"/api/assets/{a['id']}/impact", headers=d.h("reader")).json()
    assert [x["asset_name"] for x in whole["impacted_assets"]] == ["dwd.mid", "ads.report"]
    assert whole["critical_assets"][0]["asset_name"] == "ads.report"
    return "列级传播只沿同名列/资产级边，资产级起点覆盖全图；成环被拒绝"


def s06_classification_to_governance(d: Drill):
    asset = d.create_asset(namespace="ods.profiles", columns=[
        col("user_id", "bigint", nullable=False), col("email", "string"), col("phone", "string"), col("full_name", "string"),
    ], steward="", owner="team", tier="high")
    before = d.client.get("/api/governance/findings", headers=d.h("reader")).json()
    assert before["summary"]["by_rule"]["ownership_gap"] == 1
    scan = d.client.post(f"/api/assets/{asset['id']}/classification/scan", headers=d.h("alice"))
    assert scan.status_code == 200 and scan.json()["created"] == 3
    d.client.post(f"/api/assets/{asset['id']}/classification/scan", headers=d.h("alice"))
    sugs = d.client.get(f"/api/classification/suggestions?asset_id={asset['id']}", headers=d.h("reader")).json()["items"]
    assert len(sugs) == 3
    for s in sugs:
        assert d.client.post(f"/api/classification/suggestions/{s['id']}/accept", headers=d.h("alice"), json={}).status_code == 200
    # email 为 restricted 且 steward 仍为空 → restricted_unowned
    mid = d.client.get("/api/governance/findings", headers=d.h("reader")).json()
    assert "restricted_unowned" in mid["summary"]["by_rule"]
    assert "sensitive_column_unclassified" not in mid["summary"]["by_rule"]
    d.client.patch(f"/api/assets/{asset['id']}", headers=d.h("alice"), json={"steward": "zhao.min"})
    after = d.client.get("/api/governance/findings", headers=d.h("reader")).json()
    assert after["summary"]["unwaived"] == 0
    # 搜索反映最高敏感级
    res = d.client.get("/api/search?q=profiles&sensitivity=restricted", headers=d.h("reader")).json()
    assert res["total"] == 1
    return "扫描→确认分级→治理发现随事实验证收敛→搜索敏感级分面"


def s07_waiver_expiry(d: Drill):
    asset = d.create_asset(namespace="dwd.legacy", description="短", tier="high")
    findings = d.client.get(f"/api/governance/findings?asset_id={asset['id']}", headers=d.h("reader")).json()
    assert "missing_description" in {f["rule_id"] for f in findings["findings"]}
    w = d.client.post("/api/governance/waivers", headers=d.h("alice"), json={
        "asset_id": asset["id"], "rule_id": "missing_description", "reason": "历史遗留，排期补齐说明", "ttl_seconds": 3600,
    })
    assert w.status_code == 201
    hidden = d.client.get(f"/api/governance/findings?asset_id={asset['id']}", headers=d.h("reader")).json()
    assert "missing_description" not in {f["rule_id"] for f in hidden["findings"]}
    d.clock.advance(3601)
    expired = d.client.get(f"/api/governance/findings?asset_id={asset['id']}", headers=d.h("reader")).json()
    assert "missing_description" in {f["rule_id"] for f in expired["findings"]}
    again = d.client.post("/api/governance/waivers", headers=d.h("alice"), json={
        "asset_id": asset["id"], "rule_id": "missing_description", "reason": "重新评估后再次豁免", "ttl_seconds": 60,
    })
    assert again.status_code == 201 and again.json()["id"] != w.json()["id"]
    return "豁免到期自动失效并允许重新申请（无需 sweeper）"


def s08_webhook_real_delivery_signature(d: Drill):
    sink = Sink()
    try:
        hook = d.client.post("/api/webhooks", headers=d.h("ops"), json={
            "url": sink.url, "events": ["schema.*", "asset.created"], "description": "本地接收端",
        }).json()
        d.create_asset(namespace="ods.hook_demo")
        summary = d.app.state.dispatcher.tick()
        assert summary["delivered"] == 2, summary
        assert len(sink.requests) == 2
        for req in sink.requests:
            sig = req["headers"]["X-Cartograph-Signature"]
            body = req["body"]
            assert webhooks.verify_signature(hook["secret"], sig, body, now=d.clock.now()) is True
            envelope = json.loads(body)
            assert envelope["type"] == req["headers"]["X-Cartograph-Event"]
        types = sorted(json.loads(r["body"])["type"] for r in sink.requests)
        assert types == ["asset.created", "schema.applied"]
        # 篡改 body 后签名校验失败
        sample = sink.requests[0]
        assert webhooks.verify_signature(hook["secret"], sample["headers"]["X-Cartograph-Signature"], sample["body"] + b" ", now=d.clock.now()) is False
        return "真实 HTTP 投递 2 条事件，接收端用 HMAC 校验通过"
    finally:
        sink.close()


def s09_webhook_retry_dead_replay(d: Drill):
    sink = Sink()
    try:
        sink.statuses = [500, 502, 503, 200]
        hook = d.client.post("/api/webhooks", headers=d.h("ops"), json={"url": sink.url, "events": ["asset.created"]}).json()
        d.create_asset(namespace="ods.retry_demo")
        disp = d.app.state.dispatcher
        t0 = d.clock.now()
        s1 = disp.tick()
        assert s1["retried"] == 1 and s1["dead"] == 0
        # 退避未到期不重领
        assert disp.tick(now=t0 + 1.0)["claimed"] == 0
        s2 = disp.tick(now=t0 + 2.0)
        assert s2["retried"] == 1
        s3 = disp.tick(now=t0 + 2.0 + 4.0)
        assert s3["dead"] == 1  # 第 3 次仍 503 → 死信
        dlv = d.client.get(f"/api/webhooks/deliveries?webhook_id={hook['id']}&state=dead", headers=d.h("ops")).json()["items"]
        assert len(dlv) == 1 and dlv[0]["attempts"] == 3
        replay = d.client.post(f"/api/webhooks/deliveries/{dlv[0]['id']}/replay", headers=d.h("ops"))
        assert replay.status_code == 200 and replay.json()["state"] == "pending"
        s4 = disp.tick(now=t0 + 100.0)
        assert s4["delivered"] == 1
        final = d.client.get(f"/api/webhooks/deliveries/{dlv[0]['id']}", headers=d.h("ops")).json()
        assert final["state"] == "delivered" and final["replay_count"] == 1
        return "失败→指数退避→死信→人工重放→成功，attempts/replay_count 可审计"
    finally:
        sink.close()


def s10_webhook_lease_reclaim_fencing(d: Drill):
    d.client.post("/api/webhooks", headers=d.h("ops"), json={"url": "http://127.0.0.1:9/never", "events": ["asset.created"]})
    d.create_asset(namespace="ods.lease_demo")
    w1 = webhooks.Dispatcher(d.db, d.clock, owner="w1", lease_seconds=5.0, max_attempts=3)
    w2 = webhooks.Dispatcher(d.db, d.clock, owner="w2", lease_seconds=5.0, max_attempts=3)
    claimed = w1.claim(d.clock.now(), limit=5)
    assert len(claimed) == 1 and claimed[0]["attempts"] == 1
    rec = w1.reclaim_expired(d.clock.now() + 6.0)
    assert rec["reclaimed"] == 1
    claimed2 = w2.claim(d.clock.now() + 6.0, limit=5)
    assert claimed2 and claimed2[0]["attempts"] == 2 and claimed2[0]["lease_owner"] == "w2"
    # 旧 worker 迟到回执被 fencing 丢弃
    assert w1.deliver(claimed[0], d.clock.now() + 6.5, sender=lambda *a: (200, None)) == "lost"
    assert w2.get(claimed[0]["id"])["state"] == "leased"
    assert w2.deliver(claimed2[0], d.clock.now() + 7.0, sender=lambda *a: (200, None)) == "delivered"
    # 撤销订阅会取消未投递任务
    hook2 = d.client.post("/api/webhooks", headers=d.h("ops"), json={"url": "http://127.0.0.1:9/never2", "events": ["asset.updated"]}).json()
    asset = d.client.get("/api/assets", headers=d.h("reader")).json()["items"][0]
    d.client.patch(f"/api/assets/{asset['id']}", headers=d.h("alice"), json={"owner": "team-z"})
    cancelled = d.client.delete(f"/api/webhooks/{hook2['id']}", headers=d.h("ops")).json()
    assert cancelled["cancelled_deliveries"] == 1
    return "租约回收 + owner fencing + 撤销订阅取消待投递任务"


def s11_idempotency_and_scopes(d: Drill):
    headers = d.h("alice", **{"Idempotency-Key": "create-once"})
    body = {
        "namespace": "ods.idem_demo", "kind": "table", "owner": "team", "steward": "alice",
        "description": "幂等创建演练资产，描述文字足够长。", "columns": BASE_COLS,
    }
    r1 = d.client.post("/api/assets", headers=headers, json=body)
    r2 = d.client.post("/api/assets", headers=headers, json=body)
    assert r1.status_code == 201 and r2.status_code == 201 and r1.json()["id"] == r2.json()["id"]
    other = dict(body, namespace="ods.idem_other")
    r3 = d.client.post("/api/assets", headers=headers, json=other)
    assert r3.status_code == 409
    assert d.client.post("/api/assets", headers=d.h("reader"), json=other).status_code == 403
    assert d.client.get("/api/audit", headers=d.h("reader")).status_code == 403
    assert d.client.post("/api/keys", headers=d.h("alice"), json={"name": "x", "scopes": ["read"]}).status_code == 403
    assert d.client.get("/metrics", headers=d.h("bob")).status_code == 200
    return "幂等键重放/异体 409；作用域最小权限生效"


def s12_audit_tamper_detection(d: Drill):
    asset = d.create_asset(namespace="ods.audit_demo")
    d.client.put(f"/api/assets/{asset['id']}/schema", headers=d.h("alice"), json={"columns": BASE_COLS + [col("note", "string")]})
    ok = d.client.get("/api/audit/verify", headers=d.h("bob")).json()
    assert ok["ok"] is True and ok["checked"] >= 3
    with d.db.write() as conn:
        conn.execute("UPDATE audit SET detail=? WHERE seq=2", (json.dumps({"tampered": True}),))
    broken = d.client.get("/api/audit/verify", headers=d.h("bob")).json()
    assert broken["ok"] is False and broken["broken_at"] == 2
    return f"审计链 {ok['checked']} 条完整；篡改第 2 条被定位"


def s13_concurrent_writes(d: Drill):
    from cartograph import catalog
    from cartograph.errors import Conflict

    asset = d.create_asset(namespace="ods.race")
    barrier = threading.Barrier(5)
    results: list[str] = []
    lock = threading.Lock()

    def service_worker(i: int):
        barrier.wait()
        try:
            catalog.put_schema(d.db, d.clock.now(), f"w{i}", asset["id"], BASE_COLS + [col(f"extra_{i}", "string")])
            outcome = "ok"
        except Conflict:
            outcome = "conflict"
        finally:
            d.db.close()
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=service_worker, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 1 and results.count("conflict") == 4
    assert d.client.get(f"/api/assets/{asset['id']}", headers=d.h("reader")).json()["schema_version"] == 2

    # 并发审批同一变更单
    breaking = d.client.put(f"/api/assets/{asset['id']}/schema", headers=d.h("alice"), json={
        "columns": [col("id", "bigint", nullable=False)],
    }).json()["pending_change"]
    d._key("carol", ["schema:approve"])
    barrier = threading.Barrier(3)
    approvals: list[int] = []

    def approve_worker(who: str):
        barrier.wait()
        try:
            res = d.client.post(f"/api/changes/{breaking['id']}/approve", headers=d.h(who), json={"comment": "race"})
            code = res.status_code
        finally:
            pass
        with lock:
            approvals.append(code)

    threads = [threading.Thread(target=approve_worker, args=(who,)) for who in ("bob", "carol", "admin")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert approvals.count(200) == 1 and approvals.count(409) == 2
    return "5 并发 schema 提交仅 1 成功；3 并发审批仅 1 成功"


def s14_search_facets_cjk_and_cache(d: Drill):
    d.create_asset(namespace="ods.订单明细", columns=[col("id", "bigint"), col("amount", "decimal")], domain="trade", tags=["订单"])
    d.create_asset(namespace="dwd.用户维表", columns=[col("id", "bigint"), col("email", "string")], domain="user", tags=["用户"])
    res = d.client.get("/api/search?q=订单", headers=d.h("reader")).json()
    assert res["total"] == 1 and res["items"][0]["namespace"] == "ods.订单明细"
    assert res["facets"]["domain"] == {"trade": 1}
    assert res["facets"]["kind"] == {"table": 1}
    d.client.patch(f"/api/assets/{res['items'][0]['id']}", headers=d.h("alice"), json={"description": "补充 payment 结算说明"})
    res2 = d.client.get("/api/search?q=payment", headers=d.h("reader")).json()
    assert res2["total"] == 1
    filtered = d.client.get("/api/search?q=&tag=用户&domain=user", headers=d.h("reader")).json()
    assert [i["namespace"] for i in filtered["items"]] == ["dwd.用户维表"]
    stats = d.client.get("/api/search/stats", headers=d.h("reader")).json()
    assert stats["documents"] == 2
    return "CJK bigram 检索、分面容错、revision 缓存失效后立刻可见"


def s15_rate_limit_and_payload_guard():
    tmp = tempfile.mkdtemp(prefix="cartograph-rl-")
    clock = ManualClock()
    settings = Settings(
        db_path=os.path.join(tmp, "rl.db"), token_file=os.path.join(tmp, "rl.token"), start_worker=False,
        rate_capacity=2, rate_refill=0.0, max_body_bytes=300,
    )
    app = create_app(settings, clock)
    with TestClient(app) as client:
        token = open(tmp + "/rl.token", encoding="utf-8").read().strip()
        h = {"Authorization": f"Bearer {token}"}
        codes = [client.get("/api/overview", headers=h).status_code for _ in range(3)]
        assert codes == [200, 200, 429], codes
        big = client.post("/api/assets", headers=h, json={"namespace": "a.b", "description": "x" * 1000})
        assert big.status_code == 413
        assert client.get("/healthz").status_code == 200
    return "令牌桶 429（带 Retry-After）、体积防护 413、健康检查不受限"


SCENARIOS = [
    ("01 生命周期与乐观锁", s01_lifecycle_and_optimistic_lock),
    ("02 兼容 schema 演进", s02_compatible_schema_evolution),
    ("03 不兼容变更审批与 stale", s03_breaking_change_four_eyes_and_stale),
    ("04 批量摄入幂等与回滚", s04_ingest_batch_atomic_and_idempotent),
    ("05 血缘成环与列级精度", s05_lineage_cycle_and_precision),
    ("06 分类扫描到治理收敛", s06_classification_to_governance),
    ("07 豁免到期", s07_waiver_expiry),
    ("08 Webhook 真实签名投递", s08_webhook_real_delivery_signature),
    ("09 重试退避死信重放", s09_webhook_retry_dead_replay),
    ("10 租约回收与 fencing", s10_webhook_lease_reclaim_fencing),
    ("11 幂等键与最小权限", s11_idempotency_and_scopes),
    ("12 审计链篡改定位", s12_audit_tamper_detection),
    ("13 并发写入唯一胜者", s13_concurrent_writes),
    ("14 搜索分面与缓存失效", s14_search_facets_cjk_and_cache),
    ("15 限流与体积防护", s15_rate_limit_and_payload_guard),
]


def main(argv: list[str]) -> int:
    wanted = {int(a) for a in argv if a.isdigit()}
    passed = failed = 0
    results = []
    for index, (name, func) in enumerate(SCENARIOS, start=1):
        if wanted and index not in wanted:
            continue
        if index == 15:
            try:
                note = func()
                passed += 1
                results.append({"scenario": name, "ok": True, "note": note})
                print(f"PASS  {name:<26} {note}")
            except Exception as exc:
                failed += 1
                results.append({"scenario": name, "ok": False, "error": repr(exc)})
                print(f"FAIL  {name:<26} {exc!r}")
                traceback.print_exc()
            continue
        drill = Drill()
        try:
            note = func(drill)
            passed += 1
            results.append({"scenario": name, "ok": True, "note": note})
            print(f"PASS  {name:<26} {note}")
        except Exception as exc:
            failed += 1
            results.append({"scenario": name, "ok": False, "error": repr(exc)})
            print(f"FAIL  {name:<26} {exc!r}")
            traceback.print_exc()
        finally:
            drill.close()
    print(f"\n{passed} passed, {failed} failed (共 {passed + failed} 个场景)")
    out = os.path.join(ROOT, "data", "scenarios.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(results, handle, indent=2, ensure_ascii=False)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
