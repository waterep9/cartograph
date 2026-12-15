from __future__ import annotations

import pytest

from cartograph import lineage
from cartograph.errors import Conflict, Invalid, NotFound
from helpers import add_edge, c, make_asset


def _graph(clock, db):
    a = make_asset(db, clock, "ods.a", columns=[c("id", "bigint", nullable=False), c("email", "string"), c("amount", "decimal")])
    b = make_asset(db, clock, "dwd.b", columns=[c("order_id", "bigint"), c("user_email", "string", sensitivity=3, tags=["pii.email"]), c("total", "decimal")], tier="high")
    c_ = make_asset(db, clock, "dws.c", columns=[c("uid", "bigint"), c("email", "string", sensitivity=3, tags=["pii.email"]), c("gmv", "decimal")], description="汇总层资产用于血缘测试的描述。")
    d = make_asset(db, clock, "ads.d", columns=[c("gmv", "decimal")], description="应用层看板资产用于血缘测试的描述。")
    return a, b, c_, d


def test_add_column_edge_and_idempotent(db, clock):
    a, b, _, _ = _graph(clock, db)
    edge, created = add_edge(db, clock, a["id"], b["id"], src_column="id", dst_column="order_id", kind="copy", job="j1")
    assert created is True
    assert edge["src_asset_name"] == "ods.a" and edge["dst_asset_name"] == "dwd.b"
    assert edge["src_column"] == "id" and edge["dst_column"] == "order_id"
    same, created_again = add_edge(db, clock, a["id"], b["id"], src_column="id", dst_column="order_id", job="j1")
    assert created_again is False and same["id"] == edge["id"]
    assert len(lineage.list_edges(db)) == 1


def test_add_edge_validation_errors(db, clock):
    a, b, _, _ = _graph(clock, db)
    with pytest.raises(NotFound):
        add_edge(db, clock, "ast_missing", b["id"])
    with pytest.raises(NotFound):
        add_edge(db, clock, a["id"], "ast_missing")
    with pytest.raises(Invalid):
        add_edge(db, clock, a["id"], a["id"])
    with pytest.raises(Invalid):
        add_edge(db, clock, a["id"], b["id"], src_column="nope")
    with pytest.raises(Invalid):
        add_edge(db, clock, a["id"], b["id"], dst_column="nope")
    with pytest.raises(Invalid):
        add_edge(db, clock, a["id"], b["id"], kind="telepathy")


def test_cycle_detection_blocks_edge_and_reports_cycle(db, clock):
    a, b, c_, d = _graph(clock, db)
    add_edge(db, clock, a["id"], b["id"], job="j1")
    add_edge(db, clock, b["id"], c_["id"], job="j2")
    with pytest.raises(Conflict) as exc:
        add_edge(db, clock, c_["id"], a["id"], job="j3")
    cycle = exc.value.detail["cycle"]
    assert cycle[0] == "dws.c" and cycle[-1] == "dws.c"
    assert cycle == ["dws.c", "ods.a", "dwd.b", "dws.c"]
    # 反向加边也成环
    with pytest.raises(Conflict):
        add_edge(db, clock, b["id"], a["id"], job="j4")
    assert len(lineage.list_edges(db)) == 2


def test_remove_edge(db, clock):
    a, b, _, _ = _graph(clock, db)
    edge, _ = add_edge(db, clock, a["id"], b["id"], job="j1")
    removed = lineage.remove_edge(db, clock.now(), edge["id"], actor="bob")
    assert removed["removed"] is True
    assert lineage.list_edges(db) == []
    with pytest.raises(NotFound):
        lineage.remove_edge(db, clock.now(), edge["id"])
    events = db.query("SELECT type FROM events ORDER BY seq")
    assert [row["type"] for row in events].count("lineage.edge_removed") == 1


def test_impact_downstream_column_precision(db, clock):
    a, b, c_, d = _graph(clock, db)
    add_edge(db, clock, a["id"], b["id"], src_column="id", dst_column="order_id", job="j1")
    add_edge(db, clock, a["id"], b["id"], src_column="email", dst_column="user_email", kind="derive", job="j1")
    add_edge(db, clock, b["id"], c_["id"], src_column="order_id", dst_column="uid", kind="aggregate", job="j2")
    add_edge(db, clock, b["id"], c_["id"], src_column="user_email", dst_column="email", kind="copy", job="j2")
    add_edge(db, clock, c_["id"], d["id"], src_column="gmv", dst_column="gmv", job="j3")

    res = lineage.impact(db, a["id"], column="email")
    assert [h["asset_name"] for h in res["impacted_assets"]] == ["dwd.b", "dws.c"]
    assert [(c_["asset_name"], c_["column"], c_["sensitivity"]) for c_ in res["impacted_columns"]] == [
        ("dwd.b", "user_email", 3),
        ("dws.c", "email", 3),
    ]
    assert [c_["asset_name"] for c_ in res["restricted_columns"]] == ["dwd.b", "dws.c"]

    res_id = lineage.impact(db, a["id"], column="id")
    assert [h["asset_name"] for h in res_id["impacted_assets"]] == ["dwd.b", "dws.c"]
    assert [(c_["asset_name"], c_["column"], c_["sensitivity"]) for c_ in res_id["impacted_columns"]] == [
        ("dwd.b", "order_id", 0),
        ("dws.c", "uid", 0),
    ]

    # 资产级起点：全部列受影响，且经过 gmv 到达 ads.d
    whole = lineage.impact(db, a["id"])
    assert [h["asset_name"] for h in whole["impacted_assets"]] == ["dwd.b", "dws.c", "ads.d"]
    assert {h["asset_name"]: h["depth"] for h in whole["impacted_assets"]} == {"dwd.b": 1, "dws.c": 2, "ads.d": 3}
    assert whole["critical_assets"] == [{"asset_id": b["id"], "asset_name": "dwd.b", "tier": "high"}]


def test_impact_asset_level_edge_applies_to_any_column(db, clock):
    a, b, _, _ = _graph(clock, db)
    add_edge(db, clock, a["id"], b["id"], job="whole_table")
    res = lineage.impact(db, a["id"], column="amount")
    assert [h["asset_name"] for h in res["impacted_assets"]] == ["dwd.b"]
    assert res["impacted_columns"] == []


def test_impact_upstream_direction(db, clock):
    a, b, c_, _ = _graph(clock, db)
    add_edge(db, clock, a["id"], b["id"], src_column="id", dst_column="order_id", job="j1")
    add_edge(db, clock, b["id"], c_["id"], src_column="order_id", dst_column="uid", job="j2")
    res = lineage.impact(db, c_["id"], column="uid", direction="upstream")
    assert [h["asset_name"] for h in res["impacted_assets"]] == ["dwd.b", "ods.a"]
    assert res["depth"] == 6
    assert res["direction"] == "upstream"


def test_impact_depth_limit(db, clock):
    a, b, c_, d = _graph(clock, db)
    add_edge(db, clock, a["id"], b["id"], job="j1")
    add_edge(db, clock, b["id"], c_["id"], job="j2")
    add_edge(db, clock, c_["id"], d["id"], job="j3")
    res = lineage.impact(db, a["id"], depth=2)
    assert [h["asset_name"] for h in res["impacted_assets"]] == ["dwd.b", "dws.c"]


def test_impact_validation(db, clock):
    a, _, _, _ = _graph(clock, db)
    with pytest.raises(Invalid):
        lineage.impact(db, a["id"], column="missing")
    with pytest.raises(Invalid):
        lineage.impact(db, a["id"], direction="sideways")
    with pytest.raises(NotFound):
        lineage.impact(db, "ast_missing")


def test_impact_for_columns_merges_downstream(db, clock):
    a, b, c_, _ = _graph(clock, db)
    add_edge(db, clock, a["id"], b["id"], src_column="id", dst_column="order_id", job="j1")
    add_edge(db, clock, a["id"], b["id"], src_column="email", dst_column="user_email", job="j1")
    add_edge(db, clock, b["id"], c_["id"], src_column="user_email", dst_column="email", job="j2")
    res = lineage.impact_for_columns(db, a["id"], ["id", "email"])
    assert set(res["columns"].keys()) == {"id", "email"}
    assert res["total_assets"] == 2
    assert {c_["column"] for c_ in res["restricted_columns"]} == {"user_email", "email"}
    merged = {x["asset_name"]: x for x in res["impacted_assets"]}
    assert merged["dwd.b"]["depth"] == 1 and merged["dws.c"]["depth"] == 2


def test_graph_both_directions_with_depth(db, clock):
    a, b, c_, d = _graph(clock, db)
    add_edge(db, clock, a["id"], b["id"], job="j1")
    add_edge(db, clock, b["id"], c_["id"], job="j2")
    add_edge(db, clock, c_["id"], d["id"], job="j3")
    g = lineage.graph(db, b["id"], depth=1)
    assert {n["namespace"] for n in g["nodes"]} == {"ods.a", "dwd.b", "dws.c"}
    assert len(g["edges"]) == 2
    g_down = lineage.graph(db, b["id"], depth=2, direction="downstream")
    assert {n["namespace"] for n in g_down["nodes"]} == {"dwd.b", "dws.c", "ads.d"}
    g_up = lineage.graph(db, b["id"], depth=1, direction="upstream")
    assert {n["namespace"] for n in g_up["nodes"]} == {"ods.a", "dwd.b"}


def test_graph_not_found_and_invalid_direction(db, clock):
    a, _, _, _ = _graph(clock, db)
    with pytest.raises(Invalid):
        lineage.graph(db, a["id"], direction="left")
    with pytest.raises(NotFound):
        lineage.graph(db, "ast_missing")


def test_lineage_summary(db, clock):
    a, b, c_, _ = _graph(clock, db)
    add_edge(db, clock, a["id"], b["id"], job="j1")
    summary = lineage.lineage_summary(db)
    assert summary == {"edges": 1, "assets_with_lineage": 2, "assets_without_lineage": 2}


def test_list_edges_filters_by_asset(db, clock):
    a, b, c_, _ = _graph(clock, db)
    add_edge(db, clock, a["id"], b["id"], job="j1")
    add_edge(db, clock, b["id"], c_["id"], job="j2")
    assert len(lineage.list_edges(db, asset_id=b["id"])) == 2
    assert len(lineage.list_edges(db, asset_id=a["id"])) == 1
    assert len(lineage.list_edges(db)) == 2


def test_diamond_graph_no_infinite_loop(db, clock):
    a, b, c_, d = _graph(clock, db)
    add_edge(db, clock, a["id"], b["id"], job="j1")
    add_edge(db, clock, a["id"], c_["id"], job="j2")
    add_edge(db, clock, b["id"], d["id"], job="j3")
    add_edge(db, clock, c_["id"], d["id"], job="j4")
    res = lineage.impact(db, a["id"])
    assert [h["asset_name"] for h in res["impacted_assets"]] == ["dwd.b", "dws.c", "ads.d"]
    assert [h["depth"] for h in res["impacted_assets"]] == [1, 1, 2]
