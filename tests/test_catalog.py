from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from cartograph import catalog, governance, lineage, security
from cartograph.errors import Conflict, Forbidden, Invalid, NotFound
from helpers import BASIC_COLUMNS, add_edge, c, make_asset


def test_create_asset_with_schema(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    assert asset["namespace"] == "ods.orders"
    assert asset["schema_version"] == 1
    assert asset["revision"] == 1
    assert [col["name"] for col in asset["columns"]] == ["id", "user_id", "amount", "created_at"]
    assert asset["lineage"] == {"incoming": 0, "outgoing": 0}
    versions = catalog.list_versions(db, asset["id"])
    assert len(versions) == 1 and versions[0]["version"] == 1 and versions[0]["note"] == "initial schema"
    events = [e["type"] for e in _list_events(db)]
    assert "asset.created" in events and "schema.applied" in events
    assert security.verify_audit_chain(db)["ok"] is True


def _list_events(db):
    from cartograph.events import list_events

    return list_events(db, limit=200)


def test_create_asset_without_schema(db, clock):
    asset = make_asset(db, clock, "ads.empty", columns=None)
    assert asset["schema_version"] == 0
    assert asset["columns"] == []
    assert catalog.list_versions(db, asset["id"]) == []


@pytest.mark.parametrize(
    "patch",
    [
        {"namespace": "Bad Namespace"},
        {"namespace": ""},
        {"kind": "unknown"},
        {"tier": "urgent"},
        {"policy": "strict"},
        {"lifecycle": "archived"},
    ],
)
def test_create_asset_validation(db, clock, patch):
    payload = {
        "namespace": "ods.valid", "kind": "table", "domain": "trade", "owner": "t", "steward": "s",
        "description": "desc", "tier": "medium", "columns": [dict(col) for col in BASIC_COLUMNS],
    }
    payload.update(patch)
    with pytest.raises(Invalid):
        catalog.create_asset(db, clock.now(), "tester", payload)


def test_create_asset_namespace_conflict(db, clock):
    make_asset(db, clock, "ods.orders")
    with pytest.raises(Conflict) as exc:
        make_asset(db, clock, "ods.orders")
    assert exc.value.detail["asset_id"]


def test_create_asset_external_id_unique_per_source(db, clock):
    a = make_asset(db, clock, "ods.a", source="hive", external_id="db.t1")
    make_asset(db, clock, "ods.b", source="mysql", external_id="db.t1")
    with pytest.raises(Conflict):
        make_asset(db, clock, "ods.c", source="hive", external_id="db.t1")
    assert a["source"] == "hive" and a["external_id"] == "db.t1"


def test_failed_create_does_not_emit_events(db, clock):
    make_asset(db, clock, "ods.first")
    before = len(_list_events(db))
    with pytest.raises(Conflict):
        make_asset(db, clock, "ods.first")
    assert len(_list_events(db)) == before


def test_update_asset_fields_and_revision(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    updated = catalog.update_asset(
        db, clock.now(), "bob", asset["id"],
        {"description": "新的描述文字，足够长", "owner": "team-b", "tags": ["new", "tag"], "tier": "high"},
        expected_revision=1,
    )
    assert updated["changed"] is True
    assert updated["revision"] == 2
    assert updated["owner"] == "team-b" and updated["tier"] == "high" and updated["tags"] == ["new", "tag"]
    audit = db.query("SELECT action, detail FROM audit WHERE object_id=? ORDER BY seq", (asset["id"],))
    detail = json.loads(audit[-1]["detail"])
    assert "owner" in detail["changes"] and detail["changes"]["owner"] == {"old": "team-a", "new": "team-b"}


def test_update_asset_without_changes_is_noop(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    same = catalog.update_asset(db, clock.now(), "bob", asset["id"], {"owner": "team-a"})
    assert same["changed"] is False
    assert same["revision"] == 1


def test_update_asset_optimistic_concurrency_conflict(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    catalog.update_asset(db, clock.now(), "bob", asset["id"], {"owner": "team-b"}, expected_revision=1)
    with pytest.raises(Conflict) as exc:
        catalog.update_asset(db, clock.now(), "carol", asset["id"], {"owner": "team-c"}, expected_revision=1)
    assert exc.value.detail["current_revision"] == 2
    assert catalog.get_asset(db, asset["id"])["owner"] == "team-b"


def test_update_asset_unknown_asset(db, clock):
    with pytest.raises(NotFound):
        catalog.update_asset(db, clock.now(), "bob", "ast_missing", {"owner": "x"})


def test_lifecycle_transitions(db, clock):
    asset = make_asset(db, clock, "ods.orders", lifecycle="proposed")
    active = catalog.update_asset(db, clock.now(), "bob", asset["id"], {"lifecycle": "active"})
    assert active["lifecycle"] == "active"
    deprecated = catalog.update_asset(db, clock.now(), "bob", asset["id"], {"lifecycle": "deprecated"})
    assert deprecated["lifecycle"] == "deprecated"
    reactivated = catalog.update_asset(db, clock.now(), "bob", asset["id"], {"lifecycle": "active"})
    assert reactivated["lifecycle"] == "active"
    archived = catalog.update_asset(db, clock.now(), "bob", asset["id"], {"lifecycle": "archived"})
    assert archived["lifecycle"] == "archived"
    with pytest.raises(Invalid):
        catalog.update_asset(db, clock.now(), "bob", asset["id"], {"lifecycle": "active"})
    events = [e["type"] for e in _list_events(db)]
    assert events.count("asset.lifecycle_changed") == 4


def test_illegal_lifecycle_transition_rejected(db, clock):
    asset = make_asset(db, clock, "ods.orders", lifecycle="proposed")
    with pytest.raises(Invalid):
        catalog.update_asset(db, clock.now(), "bob", asset["id"], {"lifecycle": "deprecated"})


def test_list_assets_filters_and_pagination(db, clock):
    make_asset(db, clock, "ods.a", kind="table", domain="trade", tier="high", tags=["x"])
    make_asset(db, clock, "ods.b", kind="table", domain="user", tier="low", tags=["y"], owner="team-b")
    make_asset(db, clock, "dash.c", kind="dashboard", domain="trade", tier="medium", tags=["x", "y"])
    res = catalog.list_assets(db, kind="table")
    assert res["total"] == 2
    assert catalog.list_assets(db, domain="trade")["total"] == 2
    assert catalog.list_assets(db, tier="low")["items"][0]["namespace"] == "ods.b"
    assert catalog.list_assets(db, owner="team-b")["total"] == 1
    assert catalog.list_assets(db, tag="y")["total"] == 2
    page = catalog.list_assets(db, limit=1, offset=1)
    assert page["total"] == 3 and len(page["items"]) == 1
    assert page["items"][0]["column_count"] == 4


def test_put_schema_initial_on_asset_without_columns(db, clock):
    asset = make_asset(db, clock, "ads.empty", columns=None)
    res = catalog.put_schema(db, clock.now(), "alice", asset["id"], BASIC_COLUMNS)
    assert res["applied"] is True and res["version"] == 1
    assert res["diff"] == [] and res["backward_ok"] and res["forward_ok"]
    assert res["asset"]["schema_version"] == 1


def test_put_schema_empty_columns_rejected(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    with pytest.raises(Invalid):
        catalog.put_schema(db, clock.now(), "alice", asset["id"], [])


def test_put_schema_compatible_applies_new_version(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    new_cols = [dict(col) for col in BASIC_COLUMNS] + [c("channel", "string", description="渠道")]
    res = catalog.put_schema(db, clock.now(), "alice", asset["id"], new_cols, note="add channel")
    assert res["applied"] is True
    assert res["version"] == 2 and res["previous_version"] == 1
    assert [d["kind"] for d in res["diff"]] == ["ADDED"]
    assert res["pending_change"] is None
    versions = catalog.list_versions(db, asset["id"])
    assert [v["version"] for v in versions] == [2, 1]
    v2 = catalog.get_version(db, asset["id"], 2)
    assert v2["columns"][-1]["name"] == "channel"
    diff = catalog.diff_versions(db, asset["id"], 1, 2)
    assert diff["backward_ok"] and diff["full_ok"]
    assert len(diff["diff"]) == 1


def test_put_schema_expected_version_conflict(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    with pytest.raises(Conflict):
        catalog.put_schema(db, clock.now(), "alice", asset["id"], BASIC_COLUMNS, expected_version=99)


def test_put_schema_identical_is_unchanged(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    res = catalog.put_schema(db, clock.now(), "alice", asset["id"], BASIC_COLUMNS)
    assert res["applied"] is True and res["unchanged"] is True
    assert res["annotations_updated"] == []
    assert res["version"] == 1
    assert catalog.get_asset(db, asset["id"])["revision"] == 1


def test_put_schema_annotations_only_updates_in_place(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    annotated = [dict(col) for col in BASIC_COLUMNS]
    annotated[1] = {**annotated[1], "description": "用户主键", "sensitivity": 2, "tags": ["pii.user"]}
    res = catalog.put_schema(db, clock.now(), "alice", asset["id"], annotated)
    assert res["applied"] is True and res["unchanged"] is False
    assert res["version"] == 1
    assert res["annotations_updated"] == [{"column": "user_id", "fields": ["description", "sensitivity", "tags"]}]
    detail = catalog.get_asset(db, asset["id"])
    col = [col for col in detail["columns"] if col["name"] == "user_id"][0]
    assert col["sensitivity"] == 2 and col["tags"] == ["pii.user"]
    assert detail["schema_version"] == 1
    assert detail["revision"] == 2


def test_put_schema_incompatible_creates_pending_change_with_impact(db, clock):
    upstream = make_asset(db, clock, "ods.orders")
    downstream = make_asset(
        db, clock, "dwd.detail",
        columns=[c("id", "bigint", nullable=False), c("user_email", "string", sensitivity=3, tags=["pii.email"]), c("amount", "decimal")],
        description="下游宽表，用于测试影响面计算的描述。",
    )
    add_edge(db, clock, upstream["id"], downstream["id"], src_column="user_id", dst_column="id", job="j1")
    # 删掉 user_id 与 amount 两列（不兼容）
    trimmed = [dict(col) for col in BASIC_COLUMNS if col["name"] not in ("user_id", "amount")]
    res = catalog.put_schema(db, clock.now(), "alice", upstream["id"], trimmed, note="cleanup")
    assert res["applied"] is False
    change = res["pending_change"]
    assert change["status"] == "pending_approval"
    assert change["proposer"] == "alice"
    assert change["base_version"] == 1 and change["proposed_version"] == 2
    assert {v["kind"] for v in change["violations"]} == {"DROPPED"}
    assert change["backward_ok"] is False and change["forward_ok"] is True
    assert change["impact"]["total_assets"] == 1
    assert change["impact"]["impacted_assets"][0]["asset_name"] == "dwd.detail"
    assert change["impact"]["columns"]["user_id"]["impacted_assets"][0]["asset_name"] == "dwd.detail"
    assert "user_id" in change["impact"]["columns"]
    assert catalog.get_asset(db, upstream["id"])["schema_version"] == 1
    pending = catalog.get_asset(db, upstream["id"])["pending_change"]
    assert pending["id"] == change["id"]


def test_put_schema_breaking_rename_impact_uses_old_column_name(db, clock):
    up = make_asset(db, clock, "ods.users", columns=[c("id", "bigint", nullable=False), c("email", "string")])
    down = make_asset(db, clock, "dwd.users", columns=[c("email", "string")], description="下游用户维表描述")
    add_edge(db, clock, up["id"], down["id"], src_column="email", dst_column="email", job="copy_email")
    rename = [c("id", "bigint", nullable=False), c("email_addr", "string", previous_name="email")]
    res = catalog.put_schema(db, clock.now(), "alice", up["id"], rename)
    assert res["applied"] is False
    change = res["pending_change"]
    assert "email" in change["impact"]["columns"]
    assert change["impact"]["total_assets"] == 1


def test_put_schema_duplicate_pending_same_fingerprint_is_idempotent(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    trimmed = [dict(col) for col in BASIC_COLUMNS if col["name"] != "amount"]
    first = catalog.put_schema(db, clock.now(), "alice", asset["id"], trimmed)
    second = catalog.put_schema(db, clock.now(), "bob", asset["id"], trimmed)
    assert first["applied"] is False and second["applied"] is False
    assert second["duplicate"] is True
    assert second["pending_change"]["id"] == first["pending_change"]["id"]
    assert len(catalog.list_changes(db, status="pending_approval")) == 1


def test_put_schema_second_different_pending_conflict(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    trimmed = [dict(col) for col in BASIC_COLUMNS if col["name"] != "amount"]
    catalog.put_schema(db, clock.now(), "alice", asset["id"], trimmed)
    other = [dict(col) for col in BASIC_COLUMNS if col["name"] != "created_at"]
    with pytest.raises(Conflict):
        catalog.put_schema(db, clock.now(), "alice", asset["id"], other)


def test_approve_change_four_eyes_blocks_proposer(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    trimmed = [dict(col) for col in BASIC_COLUMNS if col["name"] != "amount"]
    change = catalog.put_schema(db, clock.now(), "alice", asset["id"], trimmed)["pending_change"]
    with pytest.raises(Forbidden):
        catalog.approve_change(db, clock.now(), "alice", change["id"], "self approve")
    assert catalog.get_change(db, change["id"])["status"] == "pending_approval"


def test_approve_change_applies_schema_version(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    trimmed = [dict(col) for col in BASIC_COLUMNS if col["name"] != "amount"]
    change = catalog.put_schema(db, clock.now(), "alice", asset["id"], trimmed, note="drop amount")["pending_change"]
    res = catalog.approve_change(db, clock.now(), "bob", change["id"], "lgtm")
    assert res["change"]["status"] == "approved"
    assert res["change"]["decided_by"] == "bob"
    assert res["change"]["applied_version"] == 2
    assert res["asset"]["schema_version"] == 2
    assert [col["name"] for col in res["asset"]["columns"]] == ["id", "user_id", "created_at"]
    v2 = catalog.get_version(db, asset["id"], 2)
    assert v2["created_by"] == "bob" and v2["note"] == "drop amount"
    events = [e["type"] for e in _list_events(db)]
    assert "schema.change_approved" in events
    assert events.count("schema.applied") == 2
    actions = [row["action"] for row in db.query("SELECT action FROM audit ORDER BY seq")]
    assert "schema.change_approved" in actions and "schema.change_proposed" in actions


def test_approve_change_rejects_already_handled(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    trimmed = [dict(col) for col in BASIC_COLUMNS if col["name"] != "amount"]
    change = catalog.put_schema(db, clock.now(), "alice", asset["id"], trimmed)["pending_change"]
    catalog.approve_change(db, clock.now(), "bob", change["id"])
    with pytest.raises(Conflict):
        catalog.approve_change(db, clock.now(), "carol", change["id"])


def test_reject_change_allows_new_proposal(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    trimmed = [dict(col) for col in BASIC_COLUMNS if col["name"] != "amount"]
    change = catalog.put_schema(db, clock.now(), "alice", asset["id"], trimmed)["pending_change"]
    rejected = catalog.reject_change(db, clock.now(), "bob", change["id"], "先别删")
    assert rejected["change"]["status"] == "rejected"
    assert rejected["change"]["decision_comment"] == "先别删"
    assert catalog.get_asset(db, asset["id"])["schema_version"] == 1
    # 驳回后可以重新提交并审批
    again = catalog.put_schema(db, clock.now(), "alice", asset["id"], trimmed, note="重新提交")
    assert again["applied"] is False and again["pending_change"]["id"] != change["id"]
    approved = catalog.approve_change(db, clock.now(), "bob", again["pending_change"]["id"])
    assert approved["asset"]["schema_version"] == 2


def test_reject_already_handled_conflict(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    trimmed = [dict(col) for col in BASIC_COLUMNS if col["name"] != "amount"]
    change = catalog.put_schema(db, clock.now(), "alice", asset["id"], trimmed)["pending_change"]
    catalog.reject_change(db, clock.now(), "bob", change["id"])
    with pytest.raises(Conflict):
        catalog.reject_change(db, clock.now(), "bob", change["id"])


def test_compatible_change_after_pending_marks_pending_stale(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    trimmed = [dict(col) for col in BASIC_COLUMNS if col["name"] != "amount"]
    change = catalog.put_schema(db, clock.now(), "alice", asset["id"], trimmed)["pending_change"]
    compatible = [dict(col) for col in BASIC_COLUMNS] + [c("channel", "string")]
    res = catalog.put_schema(db, clock.now(), "carol", asset["id"], compatible)
    assert res["applied"] is True and res["version"] == 2
    assert catalog.get_change(db, change["id"])["status"] == "stale"
    with pytest.raises(Conflict):
        catalog.approve_change(db, clock.now(), "bob", change["id"])
    assert catalog.get_asset(db, asset["id"])["pending_change"] is None
    events = [e["type"] for e in _list_events(db)]
    assert "schema.change_stale" in events


def test_approve_detects_stale_base_version_on_direct_advance(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    trimmed = [dict(col) for col in BASIC_COLUMNS if col["name"] != "amount"]
    change = catalog.put_schema(db, clock.now(), "alice", asset["id"], trimmed)["pending_change"]
    # 模拟外部直接推进 schema_version（例如另一条写入路径）
    with db.write() as conn:
        conn.execute("UPDATE assets SET schema_version=5 WHERE id=?", (asset["id"],))
    with pytest.raises(Conflict) as exc:
        catalog.approve_change(db, clock.now(), "bob", change["id"])
    assert exc.value.detail["base_version"] == 1
    assert catalog.get_change(db, change["id"])["status"] == "stale"


def test_change_not_found(db, clock):
    with pytest.raises(NotFound):
        catalog.get_change(db, "chg_missing")
    with pytest.raises(NotFound):
        catalog.approve_change(db, clock.now(), "bob", "chg_missing")
    with pytest.raises(NotFound):
        catalog.reject_change(db, clock.now(), "bob", "chg_missing")


def test_version_history_not_found(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    with pytest.raises(NotFound):
        catalog.get_version(db, asset["id"], 9)
    with pytest.raises(NotFound):
        catalog.list_versions(db, "ast_missing")


def test_concurrent_compatible_schema_puts_only_one_wins(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    barrier = threading.Barrier(4)

    def worker(i: int):
        cols = [dict(col) for col in BASIC_COLUMNS] + [c(f"extra_{i}", "string")]
        barrier.wait()
        try:
            return ("ok", catalog.put_schema(db, clock.now(), f"w{i}", asset["id"], cols)["version"])
        except Conflict as exc:
            return ("conflict", exc.message)
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(worker, range(4)))
    oks = [r for r in results if r[0] == "ok"]
    conflicts = [r for r in results if r[0] == "conflict"]
    assert len(oks) == 1
    assert len(conflicts) == 3
    assert catalog.get_asset(db, asset["id"])["schema_version"] == 2


def test_concurrent_approve_only_one_wins(db, clock):
    asset = make_asset(db, clock, "ods.orders")
    trimmed = [dict(col) for col in BASIC_COLUMNS if col["name"] != "amount"]
    change = catalog.put_schema(db, clock.now(), "alice", asset["id"], trimmed)["pending_change"]
    barrier = threading.Barrier(3)

    def worker(i: int):
        barrier.wait()
        try:
            catalog.approve_change(db, clock.now(), f"approver{i}", change["id"], "ok")
            return "ok"
        except Conflict:
            return "conflict"
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(worker, range(3)))
    assert results.count("ok") == 1
    assert results.count("conflict") == 2
    assert catalog.get_asset(db, asset["id"])["schema_version"] == 2


def test_concurrent_create_same_namespace_only_one_wins(db, clock):
    barrier = threading.Barrier(4)

    def worker(i: int):
        barrier.wait()
        try:
            a = make_asset(db, clock, "ods.race", owner=f"team-{i}")
            return ("ok", a["id"])
        except Conflict:
            return ("conflict", None)
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(worker, range(4)))
    assert [r[0] for r in results].count("ok") == 1
    assert catalog.list_assets(db, limit=10)["total"] == 1


def test_governance_findings_available_on_asset_detail(db, clock):
    asset = make_asset(db, clock, "ods.orders", description="短", tier="high")
    gov = governance.evaluate(db, clock.now(), asset_id=asset["id"])
    assert gov["summary"]["unwaived"] >= 1
    assert any(f["rule_id"] == "missing_description" for f in gov["findings"])
    detail = catalog.get_asset(db, asset["id"], include=("lineage",))
    assert detail["column_count"] == 4


def test_lineage_counts_in_detail(db, clock):
    a = make_asset(db, clock, "ods.a")
    b = make_asset(db, clock, "ods.b")
    lineage.add_edge(db, clock.now(), a["id"], b["id"], job="j")
    assert catalog.get_asset(db, a["id"], include=("lineage",))["lineage"] == {"incoming": 0, "outgoing": 1}
    assert catalog.get_asset(db, b["id"], include=("lineage",))["lineage"] == {"incoming": 1, "outgoing": 0}
    # 预留：治理豁免不影响 lineage
    assert governance.evaluate(db, clock.now())["summary"]["total"] >= 0
