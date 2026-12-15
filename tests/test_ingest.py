from __future__ import annotations

import pytest

from cartograph import catalog, ingest
from cartograph.errors import Conflict, Invalid
from helpers import c, make_asset


def payload(batch_id="b1", assets=None, source="hive"):
    if assets is None:
        assets = [
            {
                "external_id": "warehouse.ods.orders",
                "namespace": "ods.orders",
                "kind": "table",
                "domain": "trade",
                "owner": "trade-data",
                "steward": "lin.wei",
                "tier": "high",
                "description": "订单原始表，来自 Hive 采集器注册。",
                "columns": [c("order_id", "bigint", nullable=False), c("user_id", "bigint"), c("amount", "decimal")],
            },
            {
                "external_id": "warehouse.ods.users",
                "namespace": "ods.users",
                "kind": "table",
                "domain": "user",
                "owner": "user-platform",
                "steward": "zhao.min",
                "description": "用户原始表，包含邮箱等个人信息字段。",
                "columns": [c("user_id", "bigint", nullable=False), c("email", "string")],
            },
        ]
    return {"source": source, "batch_id": batch_id, "assets": assets}


def test_ingest_creates_assets_and_schemas(db, clock):
    res = ingest.ingest_batch(db, clock.now(), "collector", payload())
    assert res["replayed"] is False
    assert res["created"] == 2 and res["count"] == 2 and res["schema_applied"] == 2
    assert res["changes_proposed"] == 0
    assert res["items"][0]["action"] == "created" and res["items"][0]["schema_action"] == "initial"
    assets = catalog.list_assets(db, limit=10)
    assert assets["total"] == 2
    orders = [a for a in assets["items"] if a["namespace"] == "ods.orders"][0]
    detail = catalog.get_asset(db, orders["id"])
    assert detail["source"] == "hive" and detail["external_id"] == "warehouse.ods.orders"
    assert detail["schema_version"] == 1
    events = [row["type"] for row in db.query("SELECT type FROM events")]
    assert events.count("ingest.completed") == 1


def test_ingest_batch_replay_is_idempotent(db, clock):
    body = payload()
    first = ingest.ingest_batch(db, clock.now(), "collector", body)
    rev = db.revision()
    event_count = int(db.scalar("SELECT COUNT(*) FROM events"))
    second = ingest.ingest_batch(db, clock.now(), "collector", body)
    assert second["replayed"] is True
    assert second["created"] == first["created"]
    assert second["batch_sha256"] == first["batch_sha256"]
    assert db.revision() == rev
    assert int(db.scalar("SELECT COUNT(*) FROM events")) == event_count
    assert catalog.list_assets(db, limit=10)["total"] == 2


def test_ingest_same_batch_id_different_payload_conflict(db, clock):
    body = payload()
    ingest.ingest_batch(db, clock.now(), "collector", body)
    changed = payload()
    changed["assets"][0]["description"] = "内容改了但批次号没变，必须拒绝。"
    with pytest.raises(Conflict) as exc:
        ingest.ingest_batch(db, clock.now(), "collector", changed)
    assert exc.value.detail["batch_id"] == "b1"
    # 原批次仍然可以正常重放
    assert ingest.ingest_batch(db, clock.now(), "collector", body)["replayed"] is True


def test_ingest_different_source_same_batch_id_allowed_with_new_namespace(db, clock):
    ingest.ingest_batch(db, clock.now(), "collector", payload())
    other = payload(assets=[{
        "external_id": "e2", "namespace": "ods.other", "kind": "table", "owner": "t", "steward": "s",
        "description": "另一个来源的表，命名空间不同。", "columns": [c("id", "bigint")],
    }], source="mysql")
    res = ingest.ingest_batch(db, clock.now(), "collector", other)
    assert res["created"] == 1
    assert res["replayed"] is False


def test_ingest_validates_payload(db, clock):
    with pytest.raises(Invalid):
        ingest.ingest_batch(db, clock.now(), "c", {"source": "", "batch_id": "b", "assets": []})
    with pytest.raises(Invalid):
        ingest.ingest_batch(db, clock.now(), "c", {"source": "s", "batch_id": "", "assets": [{"external_id": "e", "namespace": "a.b"}]})
    with pytest.raises(Invalid):
        ingest.ingest_batch(db, clock.now(), "c", {"source": "s", "batch_id": "b", "assets": []})
    with pytest.raises(Invalid):
        ingest.ingest_batch(db, clock.now(), "c", {"source": "s", "batch_id": "b", "assets": [{"namespace": "a.b"}]})
    with pytest.raises(Invalid):
        ingest.ingest_batch(db, clock.now(), "c", {"source": "s", "batch_id": "b", "assets": [{"external_id": "e"}]})


def test_ingest_rejects_duplicate_external_id_inside_batch(db, clock):
    body = payload(assets=[
        {"external_id": "dup", "namespace": "a.one", "columns": [c("id", "bigint")]},
        {"external_id": "dup", "namespace": "a.two", "columns": [c("id", "bigint")]},
    ])
    with pytest.raises(Invalid):
        ingest.ingest_batch(db, clock.now(), "c", body)
    assert catalog.list_assets(db, limit=10)["total"] == 0


def test_ingest_update_metadata_only(db, clock):
    ingest.ingest_batch(db, clock.now(), "c", payload())
    update = payload(batch_id="b2", assets=[{
        "external_id": "warehouse.ods.orders",
        "namespace": "ods.orders",
        "description": "订单原始表，补充了 owner 信息并更新描述。",
        "owner": "trade-platform",
        "tier": "critical",
    }])
    res = ingest.ingest_batch(db, clock.now(), "c", update)
    assert res["updated"] == 1 and res["unchanged"] == 0
    assert res["items"][0]["action"] == "updated"
    assert res["items"][0]["schema_action"] == "none"
    orders = [a for a in catalog.list_assets(db, limit=10)["items"] if a["namespace"] == "ods.orders"][0]
    assert orders["owner"] == "trade-platform" and orders["tier"] == "critical"
    # 再次推送相同内容 → unchanged
    res2 = ingest.ingest_batch(db, clock.now(), "c", payload(batch_id="b3", assets=[{
        "external_id": "warehouse.ods.orders",
        "namespace": "ods.orders",
        "description": "订单原始表，补充了 owner 信息并更新描述。",
        "owner": "trade-platform",
        "tier": "critical",
    }]))
    assert res2["unchanged"] == 1 and res2["updated"] == 0


def test_ingest_compatible_and_incompatible_schema_changes(db, clock):
    ingest.ingest_batch(db, clock.now(), "c", payload())
    # 兼容：加可空列
    compat = payload(batch_id="b2", assets=[{
        "external_id": "warehouse.ods.orders", "namespace": "ods.orders",
        "columns": [c("order_id", "bigint", nullable=False), c("user_id", "bigint"), c("amount", "decimal"), c("channel", "string")],
    }])
    res = ingest.ingest_batch(db, clock.now(), "c", compat)
    assert res["schema_applied"] == 1 and res["changes_proposed"] == 0
    assert res["items"][0]["schema_action"] == "applied" and res["items"][0]["schema_version"] == 2
    assert res["unchanged"] == 1  # metadata 未变
    # 不兼容：删掉 amount
    breaking = payload(batch_id="b3", assets=[{
        "external_id": "warehouse.ods.orders", "namespace": "ods.orders",
        "columns": [c("order_id", "bigint", nullable=False), c("user_id", "bigint")],
    }])
    res2 = ingest.ingest_batch(db, clock.now(), "c", breaking)
    assert res2["changes_proposed"] == 1 and res2["schema_applied"] == 0
    assert res2["items"][0]["schema_action"] == "proposed"
    assert res2["items"][0]["schema_version"] == 2
    assert res2["items"][0]["change_id"]
    change = catalog.get_change(db, res2["items"][0]["change_id"])
    assert change["status"] == "pending_approval" and change["proposer"] == "c"


def test_ingest_namespace_mismatch_for_existing_external_id(db, clock):
    ingest.ingest_batch(db, clock.now(), "c", payload())
    bad = payload(batch_id="b2", assets=[{
        "external_id": "warehouse.ods.orders", "namespace": "ods.renamed", "columns": [c("id", "bigint")],
    }])
    with pytest.raises(Invalid):
        ingest.ingest_batch(db, clock.now(), "c", bad)


def test_ingest_is_atomic_on_error_and_retry_succeeds(db, clock):
    bad = payload(batch_id="atomic", assets=[
        {"external_id": "e1", "namespace": "ods.good", "columns": [c("id", "bigint")]},
        {"external_id": "e2", "namespace": "ods.bad", "columns": [{"name": "x", "type": "not_a_type"}]},
    ])
    with pytest.raises(Invalid):
        ingest.ingest_batch(db, clock.now(), "c", bad)
    # 整批回滚：既没有资产，也没有批次记录与事件
    assert catalog.list_assets(db, limit=10)["total"] == 0
    assert db.scalar("SELECT COUNT(*) FROM ingest_batches", default=0) == 0
    assert db.scalar("SELECT COUNT(*) FROM events", default=0) == 0
    fixed = payload(batch_id="atomic", assets=[
        {"external_id": "e1", "namespace": "ods.good", "columns": [c("id", "bigint")]},
        {"external_id": "e2", "namespace": "ods.fixed", "columns": [c("id", "bigint")]},
    ])
    res = ingest.ingest_batch(db, clock.now(), "c", fixed)
    assert res["created"] == 2 and res["replayed"] is False


def test_ingest_requires_idempotency_of_batch_under_concurrency(db, clock):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    barrier = threading.Barrier(3)
    body = payload(batch_id="race")

    def worker(i: int):
        barrier.wait()
        try:
            return ingest.ingest_batch(db, clock.now(), f"c{i}", body)["replayed"]
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(worker, range(3)))
    assert results.count(True) == 2
    assert results.count(False) == 1
    assert catalog.list_assets(db, limit=10)["total"] == 2


def test_ingest_new_asset_without_columns(db, clock):
    make_asset(db, clock, "ods.existing")
    body = payload(batch_id="nocols", assets=[{
        "external_id": "x1", "namespace": "ods.nocols", "kind": "table", "description": "没有列定义的表，稍后补。",
    }])
    res = ingest.ingest_batch(db, clock.now(), "c", body)
    assert res["created"] == 1 and res["schema_applied"] == 0
    assert res["items"][0]["schema_action"] == "none"
    assert res["items"][0]["schema_version"] == 0
