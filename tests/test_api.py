from __future__ import annotations

from cartograph.api import Settings, create_app
from cartograph.clock import ManualClock
from helpers import c


def colspec():
    return [
        c("id", "bigint", nullable=False, description="主键"),
        c("email", "string", description="邮箱"),
        c("amount", "decimal", description="金额"),
    ]


def create_asset_api(client, headers, namespace="ods.orders", **overrides):
    body = {
        "namespace": namespace,
        "kind": "table",
        "domain": "trade",
        "owner": "team-a",
        "steward": "alice",
        "description": "通过 API 创建的测试资产，描述文字足够长。",
        "tier": "medium",
        "tags": ["api"],
        "columns": colspec(),
    }
    body.update(overrides)
    return client.post("/api/assets", headers=headers, json=body)


def test_healthz_is_public(client):
    res = client.get("/healthz")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok" and body["worker_running"] is False


def test_auth_required_and_invalid_token(client):
    assert client.get("/api/assets").status_code == 401
    assert client.get("/api/assets", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/assets", headers={"Authorization": "Basic abc"}).status_code == 401


def test_scope_enforcement(client, make_headers, admin_headers):
    reader = make_headers("reader", ["read"])
    writer = make_headers("writer", ["asset:write"])
    assert client.get("/api/assets", headers=reader).status_code == 200
    assert create_asset_api(client, reader).status_code == 403
    assert create_asset_api(client, writer).status_code == 201
    assert client.get("/metrics", headers=reader).status_code == 403
    assert client.get("/api/audit", headers=reader).status_code == 403
    assert client.get("/api/webhooks", headers=reader).status_code == 403
    assert client.get("/api/keys", headers=reader).status_code == 403
    assert client.get("/api/assets", headers=admin_headers).status_code == 200


def test_key_management_endpoints(client, admin_headers, make_headers):
    res = client.post("/api/keys", headers=admin_headers, json={"name": "ci-bot", "scopes": ["read", "metrics"]})
    assert res.status_code == 201
    created = res.json()
    assert created["token"].startswith("sk_") and created["scopes"] == ["read", "metrics"]
    listed = client.get("/api/keys", headers=admin_headers).json()["items"]
    assert any(k["name"] == "ci-bot" for k in listed)
    assert all("token" not in k for k in listed)
    bad = client.post("/api/keys", headers=admin_headers, json={"name": "bad", "scopes": ["hack"]})
    assert bad.status_code == 403
    h = {"Authorization": f"Bearer {created['token']}"}
    assert client.get("/metrics", headers=h).status_code == 200
    assert client.delete(f"/api/keys/{created['key_id']}", headers=admin_headers).status_code == 200
    assert client.get("/metrics", headers=h).status_code == 401
    assert client.delete(f"/api/keys/{created['key_id']}", headers=admin_headers).status_code == 404


def test_rate_limit_returns_429_with_retry_after(tmp_path):
    settings = Settings(
        db_path=str(tmp_path / "rl.db"),
        token_file=str(tmp_path / "rl.token"),
        start_worker=False,
        rate_capacity=1,
        rate_refill=0.0,
    )
    app = create_app(settings, ManualClock())
    from fastapi.testclient import TestClient

    with TestClient(app) as c_:
        token = (tmp_path / "rl.token").read_text(encoding="utf-8").strip()
        headers = {"Authorization": f"Bearer {token}"}
        assert c_.get("/api/overview", headers=headers).status_code == 200
        second = c_.get("/api/overview", headers=headers)
        assert second.status_code == 429
        assert second.headers.get("Retry-After") == "1"
        assert second.json()["error"] == "rate_limited"
        # 健康检查不受限流影响
        assert c_.get("/healthz").status_code == 200


def test_body_size_limit_returns_413(tmp_path):
    settings = Settings(
        db_path=str(tmp_path / "big.db"),
        token_file=str(tmp_path / "big.token"),
        start_worker=False,
        max_body_bytes=200,
        rate_capacity=1000,
        rate_refill=1000,
    )
    app = create_app(settings, ManualClock())
    from fastapi.testclient import TestClient

    with TestClient(app) as c_:
        token = (tmp_path / "big.token").read_text(encoding="utf-8").strip()
        res = c_.post("/api/assets", headers={"Authorization": f"Bearer {token}"}, json={"namespace": "a.b", "description": "x" * 500})
        assert res.status_code == 413
        assert res.json()["error"] == "payload_too_large"


def test_create_asset_and_get_detail(client, make_headers):
    writer = make_headers("writer", ["read", "asset:write"])
    res = create_asset_api(client, writer)
    assert res.status_code == 201
    asset = res.json()
    assert asset["schema_version"] == 1 and asset["revision"] == 1
    detail = client.get(f"/api/assets/{asset['id']}", headers=writer)
    assert detail.status_code == 200
    body = detail.json()
    assert body["lineage"] == {"incoming": 0, "outgoing": 0}
    assert "governance" in body
    assert len(body["columns"]) == 3
    listing = client.get("/api/assets?kind=table&domain=trade", headers=writer).json()
    assert listing["total"] == 1
    assert client.get("/api/assets/ast_missing", headers=writer).status_code == 404
    # Pydantic 校验失败
    assert client.post("/api/assets", headers=writer, json={"kind": "table"}).status_code == 422


def test_create_asset_idempotency_key(client, make_headers):
    writer = make_headers("writer", ["read", "asset:write"])
    headers = {**writer, "Idempotency-Key": "create-1"}
    first = create_asset_api(client, headers, namespace="ods.idem")
    assert first.status_code == 201
    replay = create_asset_api(client, headers, namespace="ods.idem")
    assert replay.status_code == 201
    assert replay.json()["id"] == first.json()["id"]
    conflict = create_asset_api(client, headers, namespace="ods.other")
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "conflict"
    listing = client.get("/api/assets", headers=writer).json()
    assert listing["total"] == 1


def test_patch_asset_with_expected_revision(client, make_headers):
    writer = make_headers("writer", ["read", "asset:write"])
    asset = create_asset_api(client, writer, namespace="ods.patch").json()
    res = client.patch(f"/api/assets/{asset['id']}", headers=writer, json={"owner": "team-b", "expected_revision": 1})
    assert res.status_code == 200
    assert res.json()["owner"] == "team-b" and res.json()["revision"] == 2
    stale = client.patch(f"/api/assets/{asset['id']}", headers=writer, json={"owner": "team-c", "expected_revision": 1})
    assert stale.status_code == 409
    assert stale.json()["detail"]["current_revision"] == 2
    bad_lifecycle = client.patch(f"/api/assets/{asset['id']}", headers=writer, json={"lifecycle": "archived"})
    assert bad_lifecycle.status_code == 200
    # archived 是终态
    again = client.patch(f"/api/assets/{asset['id']}", headers=writer, json={"lifecycle": "active"})
    assert again.status_code == 422


def test_full_schema_change_approval_flow_via_api(client, make_headers):
    alice = make_headers("alice", ["read", "asset:write", "schema:write"])
    bob = make_headers("bob", ["read", "schema:approve"])
    asset = create_asset_api(client, alice, namespace="ods.dwd").json()
    aid = asset["id"]

    # 兼容变更：直接生效 v2
    compat = client.put(f"/api/assets/{aid}/schema", headers=alice, json={
        "columns": colspec() + [c("channel", "string", description="渠道")],
        "note": "add channel",
    })
    assert compat.status_code == 200
    assert compat.json()["applied"] is True and compat.json()["version"] == 2

    # 不兼容变更：删列 → 生成待审批变更单
    breaking = client.put(f"/api/assets/{aid}/schema", headers=alice, json={
        "columns": [c("id", "bigint", nullable=False), c("email", "string")],
        "note": "drop amount & channel",
        "expected_version": 2,
    })
    assert breaking.status_code == 200
    body = breaking.json()
    assert body["applied"] is False
    change_id = body["pending_change"]["id"]
    assert body["pending_change"]["status"] == "pending_approval"
    assert body["pending_change"]["proposer"] == "alice"

    listed = client.get("/api/changes?status=pending_approval", headers=alice).json()["items"]
    assert [c_["id"] for c_ in listed] == [change_id]
    assert client.get(f"/api/changes/{change_id}", headers=alice).status_code == 200

    # 申请人不能自批
    self_approve = client.post(f"/api/changes/{change_id}/approve", headers=alice, json={"comment": "self"})
    assert self_approve.status_code == 403
    # 无 approve 作用域不能审批
    assert client.post(f"/api/changes/{change_id}/reject", headers=alice, json={"comment": "x"}).status_code == 403

    approved = client.post(f"/api/changes/{change_id}/approve", headers=bob, json={"comment": "LGTM"})
    assert approved.status_code == 200
    assert approved.json()["change"]["status"] == "approved"
    assert approved.json()["asset"]["schema_version"] == 3
    assert [col["name"] for col in approved.json()["asset"]["columns"]] == ["id", "email"]

    # 重复审批冲突
    assert client.post(f"/api/changes/{change_id}/approve", headers=bob, json={"comment": "again"}).status_code == 409

    versions = client.get(f"/api/assets/{aid}/schema/versions", headers=alice).json()["versions"]
    assert [v["version"] for v in versions] == [3, 2, 1]
    assert client.get(f"/api/assets/{aid}/schema/versions/2", headers=alice).json()["columns"][-1]["name"] == "channel"
    diff_1_2 = client.get(f"/api/assets/{aid}/schema/diff?from=1&to=2", headers=alice).json()
    assert [d["kind"] for d in diff_1_2["diff"]] == ["ADDED"]
    diff = client.get(f"/api/assets/{aid}/schema/diff?from=2&to=3", headers=alice).json()
    assert {d["kind"] for d in diff["diff"]} == {"DROPPED"}
    assert diff["backward_ok"] is False and diff["forward_ok"] is True
    assert client.get(f"/api/assets/{aid}/schema/versions/99", headers=alice).status_code == 404


def test_reject_change_via_api(client, make_headers):
    alice = make_headers("alice", ["read", "asset:write", "schema:write"])
    bob = make_headers("bob", ["read", "schema:approve"])
    asset = create_asset_api(client, alice, namespace="ods.rej").json()
    res = client.put(f"/api/assets/{asset['id']}/schema", headers=alice, json={
        "columns": [c("id", "bigint", nullable=False)],
    }).json()
    change_id = res["pending_change"]["id"]
    rej = client.post(f"/api/changes/{change_id}/reject", headers=bob, json={"comment": "先保留 email"})
    assert rej.status_code == 200
    assert rej.json()["change"]["status"] == "rejected"
    assert client.get(f"/api/assets/{asset['id']}", headers=alice).json()["pending_change"] is None


def test_schema_put_idempotency(client, make_headers):
    alice = make_headers("alice", ["read", "asset:write", "schema:write"])
    asset = create_asset_api(client, alice).json()
    headers = {**alice, "Idempotency-Key": "schema-1"}
    body = {"columns": colspec() + [c("extra", "string")]}
    first = client.put(f"/api/assets/{asset['id']}/schema", headers=headers, json=body)
    assert first.status_code == 200 and first.json()["version"] == 2
    replay = client.put(f"/api/assets/{asset['id']}/schema", headers=headers, json=body)
    assert replay.status_code == 200
    assert replay.json() == first.json()
    versions = client.get(f"/api/assets/{asset['id']}/schema/versions", headers=alice).json()["versions"]
    assert len(versions) == 2


def test_lineage_api_flow(client, make_headers):
    writer = make_headers("writer", ["read", "asset:write", "lineage:write"])
    up = create_asset_api(client, writer, namespace="ods.up").json()
    down = create_asset_api(client, writer, namespace="dwd.down", columns=[
        c("id", "bigint", nullable=False), c("email", "string", sensitivity=3, tags=["pii.email"]), c("amount", "decimal"),
    ]).json()
    res = client.post("/api/lineage/edges", headers=writer, json={
        "src_asset": up["id"], "src_column": "email", "dst_asset": down["id"], "dst_column": "email", "kind": "copy", "job": "etl_1",
    })
    assert res.status_code == 201
    edge = res.json()["edge"]
    assert res.json()["created"] is True
    again = client.post("/api/lineage/edges", headers=writer, json={
        "src_asset": up["id"], "src_column": "email", "dst_asset": down["id"], "dst_column": "email", "kind": "copy", "job": "etl_1",
    })
    assert again.status_code == 200 and again.json()["created"] is False
    # 成环
    cycle = client.post("/api/lineage/edges", headers=writer, json={"src_asset": down["id"], "dst_asset": up["id"]})
    assert cycle.status_code == 409
    listing = client.get(f"/api/lineage/edges?asset_id={up['id']}", headers=writer).json()["items"]
    assert len(listing) == 1
    graph = client.get(f"/api/assets/{up['id']}/lineage?depth=2", headers=writer).json()
    assert {n["namespace"] for n in graph["nodes"]} == {"ods.up", "dwd.down"}
    impact = client.get(f"/api/assets/{up['id']}/impact?column=email", headers=writer).json()
    assert impact["impacted_assets"][0]["asset_name"] == "dwd.down"
    assert impact["restricted_columns"][0]["column"] == "email"
    delete = client.delete(f"/api/lineage/edges/{edge['id']}", headers=writer)
    assert delete.status_code == 200
    assert client.delete(f"/api/lineage/edges/{edge['id']}", headers=writer).status_code == 404
    assert client.post("/api/lineage/edges", headers=writer, json={"src_asset": up["id"], "dst_asset": "ast_x"}).status_code == 404


def test_classification_api_flow(client, make_headers):
    writer = make_headers("writer", ["read", "asset:write", "classification:write"])
    asset = create_asset_api(client, writer, namespace="ods.users", columns=[
        c("user_id", "bigint", nullable=False), c("email", "string"), c("phone", "string"),
    ]).json()
    scan = client.post(f"/api/assets/{asset['id']}/classification/scan", headers=writer)
    assert scan.status_code == 200
    assert scan.json()["created"] == 2
    sugs = client.get(f"/api/classification/suggestions?asset_id={asset['id']}", headers=writer).json()["items"]
    assert len(sugs) == 2
    email_sug = [s for s in sugs if s["column_name"] == "email"][0]
    accepted = client.post(f"/api/classification/suggestions/{email_sug['id']}/accept", headers=writer, json={})
    assert accepted.status_code == 200
    assert accepted.json()["column"]["sensitivity"] == 3
    reject_id = [s for s in sugs if s["column_name"] == "phone"][0]["id"]
    rejected = client.post(f"/api/classification/suggestions/{reject_id}/reject", headers=writer)
    assert rejected.status_code == 200
    assert client.post(f"/api/classification/suggestions/{reject_id}/reject", headers=writer).status_code == 409
    all_scan = client.post("/api/classification/scan", headers=writer, json={})
    assert all_scan.status_code == 200
    assert all_scan.json()["suggestions_created"] == 1  # phone 重新出现建议
    assert client.get("/api/classification/suggestions?status=accepted", headers=writer).json()["items"][0]["column_name"] == "email"


def test_governance_api_flow(client, make_headers):
    writer = make_headers("writer", ["read", "asset:write", "waiver:write"])
    asset = create_asset_api(client, writer, namespace="dwd.short", tier="high", steward="", owner="team", description="短").json()
    rules = client.get("/api/governance/rules", headers=writer).json()
    assert len(rules) == 6
    findings = client.get(f"/api/governance/findings?asset_id={asset['id']}", headers=writer).json()
    rule_ids = {f["rule_id"] for f in findings["findings"]}
    assert {"ownership_gap", "missing_description"} <= rule_ids
    waiver = client.post("/api/governance/waivers", headers=writer, json={
        "asset_id": asset["id"], "rule_id": "missing_description", "reason": "历史原因，稍后补齐描述", "ttl_seconds": 3600,
    })
    assert waiver.status_code == 201
    waivered = waiver.json()
    remaining = client.get(f"/api/governance/findings?asset_id={asset['id']}", headers=writer).json()
    assert "missing_description" not in {f["rule_id"] for f in remaining["findings"]}
    with_waived = client.get(f"/api/governance/findings?asset_id={asset['id']}&include_waived=true", headers=writer).json()
    assert any(f["waived"] for f in with_waived["findings"])
    listed = client.get(f"/api/governance/waivers?asset_id={asset['id']}", headers=writer).json()["items"]
    assert len(listed) == 1
    dup = client.post("/api/governance/waivers", headers=writer, json={
        "asset_id": asset["id"], "rule_id": "missing_description", "reason": "重复豁免理由文字", "ttl_seconds": 60,
    })
    assert dup.status_code == 409
    revoked = client.post(f"/api/governance/waivers/{waivered['id']}/revoke", headers=writer)
    assert revoked.status_code == 200 and revoked.json()["waiver"]["active"] is False


def test_search_api(client, make_headers):
    writer = make_headers("writer", ["read", "asset:write"])
    create_asset_api(
        client, writer, namespace="ods.orders", description="订单原始表，包含支付金额字段。",
        columns=[c("id", "bigint", nullable=False), c("pay_amount", "decimal", description="支付金额")],
    )
    create_asset_api(client, writer, namespace="dwd.dim_user", domain="user", description="用户维度表，包含邮箱字段。", tags=["dim"])
    res = client.get("/api/search?q=email", headers=writer)
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 1
    assert body["items"][0]["namespace"] == "dwd.dim_user"
    assert "facets" in body and "kind" in body["facets"]
    filtered = client.get("/api/search?q=&domain=user&tag=dim", headers=writer).json()
    assert [i["namespace"] for i in filtered["items"]] == ["dwd.dim_user"]
    suggest = client.get("/api/search/suggest?q=pay", headers=writer).json()["items"]
    assert suggest and suggest[0]["column"] == "pay_amount"
    stats = client.get("/api/search/stats", headers=writer).json()
    assert stats["documents"] == 2


def test_webhook_api_flow_and_replay(client, app, make_headers):
    admin = make_headers("ops", ["read", "asset:write", "webhook:admin"])
    hook = client.post("/api/webhooks", headers=admin, json={
        "url": "http://127.0.0.1:9999/sink", "events": ["asset.*"], "description": "测试接收端",
    })
    assert hook.status_code == 201
    hook_body = hook.json()
    assert hook_body["secret"].startswith("whsec_")
    listed = client.get("/api/webhooks", headers=admin).json()["items"]
    assert len(listed) == 1 and "secret" not in listed[0]
    create_asset_api(client, admin, namespace="ods.hooked")
    deliveries = client.get(f"/api/webhooks/deliveries?webhook_id={hook_body['id']}", headers=admin).json()["items"]
    assert [d["event_type"] for d in deliveries] == ["asset.created"]
    assert deliveries[0]["state"] == "pending"
    # 用注入 sender 驱动 dispatcher 完成投递
    disp = app.state.dispatcher
    clock = app.state.clock
    summary = disp.tick(sender=lambda url, headers, body, timeout: (200, None))
    assert summary["delivered"] == 1
    delivered = client.get(f"/api/webhooks/deliveries/{deliveries[0]['id']}", headers=admin).json()
    assert delivered["state"] == "delivered" and delivered["last_status"] == 200
    replay = client.post(f"/api/webhooks/deliveries/{deliveries[0]['id']}/replay", headers=admin)
    assert replay.status_code == 200
    assert replay.json()["state"] == "pending" and replay.json()["replay_count"] == 1
    # 未投递/未死信的状态不能重放（再次领取为 leased）
    assert client.post(f"/api/webhooks/deliveries/{deliveries[0]['id']}/replay", headers=admin).status_code == 409
    revoked = client.delete(f"/api/webhooks/{hook_body['id']}", headers=admin)
    assert revoked.status_code == 200
    assert client.get("/api/webhooks", headers=admin).json()["items"] == []
    assert client.get("/api/webhooks/deliveries/dlv_missing", headers=admin).status_code == 404
    assert clock.now() >= 0


def test_events_audit_overview_metrics(client, make_headers):
    writer = make_headers("writer", ["read", "asset:write", "schema:write", "audit", "metrics"])
    asset = create_asset_api(client, writer, namespace="ods.metrics", description="用于指标测试的资产表，描述足够长。").json()
    events = client.get("/api/events?limit=10", headers=writer).json()["items"]
    assert {"asset.created", "schema.applied"} <= {e["type"] for e in events}
    only_created = client.get("/api/events?type=asset.created", headers=writer).json()["items"]
    assert [e["type"] for e in only_created] == ["asset.created"]
    assert only_created[0]["data"]["namespace"] == "ods.metrics"

    audit = client.get("/api/audit?limit=100", headers=writer).json()["items"]
    assert any(a["action"] == "asset.created" for a in audit)
    assert "hash" in audit[0] and "prev_hash" in audit[0]
    filtered = client.get("/api/audit?action=asset.created", headers=writer).json()["items"]
    assert all(a["action"] == "asset.created" for a in filtered)
    verified = client.get("/api/audit/verify", headers=writer).json()
    assert verified["ok"] is True and verified["checked"] >= 2

    overview = client.get("/api/overview", headers=writer).json()
    assert overview["assets"]["total"] == 1
    assert overview["assets"]["by_kind"]["table"] == 1
    assert overview["schema"]["versions"] == 1
    assert overview["schema"]["pending_changes"] == 0
    assert "governance" in overview and "deliveries" in overview and overview["revision"] >= 1

    metrics_text = client.get("/metrics", headers=writer).text
    assert 'cartograph_assets_total{kind="table",lifecycle="active"} 1' in metrics_text
    assert 'cartograph_schema_versions_total 1' in metrics_text
    assert "cartograph_http_requests_total{" in metrics_text
    assert "cartograph_governance_findings{severity=" in metrics_text
    assert asset["id"]


def test_ingest_api_requires_both_scopes_and_is_idempotent(client, make_headers):
    only_asset = make_headers("only-asset", ["asset:write", "read"])
    both = make_headers("ingester", ["asset:write", "schema:write", "read"])
    body = {
        "source": "hive", "batch_id": "api-batch-1",
        "assets": [{
            "external_id": "db.t1", "namespace": "ods.api_ingest", "kind": "table", "owner": "team", "steward": "alice",
            "description": "通过 API 批量摄入的资产表，描述足够长。", "columns": [c("id", "bigint", nullable=False), c("email", "string")],
        }],
    }
    assert client.post("/api/ingest", headers=only_asset, json=body).status_code == 403
    headers = {**both, "Idempotency-Key": "ingest-1"}
    first = client.post("/api/ingest", headers=headers, json=body)
    assert first.status_code == 200
    assert first.json()["created"] == 1 and first.json()["replayed"] is False
    replay = client.post("/api/ingest", headers=headers, json=body)
    assert replay.status_code == 200
    assert replay.json() == first.json()  # HTTP 幂等键重放：返回首次响应
    without_key = client.post("/api/ingest", headers=both, json=body)
    assert without_key.status_code == 200
    assert without_key.json()["replayed"] is True  # 批次级幂等
    assert client.get("/api/assets", headers=both).json()["total"] == 1


def test_console_served(client):
    res = client.get("/")
    assert res.status_code == 200
    assert "text/html" in res.headers["content-type"]
    assert "Cartograph" in res.text
