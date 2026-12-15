from __future__ import annotations

from cartograph import catalog, classification, search
from helpers import c, make_asset


def test_tokenize_ascii_identifiers_and_cjk():
    assert "order_detail" in search.tokenize("dwd.order_detail")
    tokens = search.tokenize("dwd_order_detail")
    assert {"dwd_order_detail", "dwd", "order", "detail"} <= set(tokens)
    tokens = search.tokenize("订单明细")
    assert "订单" in tokens and "单明" in tokens and "明细" in tokens
    assert search.tokenize("") == []
    # 去重
    assert search.tokenize("order order ORDER") == ["order"]


def test_tokenize_single_cjk_char_kept():
    assert "表" in search.tokenize("表")


def _seed(db, clock):
    orders = make_asset(
        db, clock, "ods.orders",
        description="订单明细原始表，来自订单库同步。",
        columns=[c("order_id", "bigint"), c("user_id", "bigint"), c("pay_amount", "decimal")],
        tags=["ods", "trade"],
    )
    users = make_asset(
        db, clock, "dwd.dim_user",
        domain="user", owner="user-platform", tier="high",
        description="用户维度表，包含邮箱与手机号。",
        columns=[c("user_id", "bigint"), c("email", "string", sensitivity=3, tags=["pii.email"])],
        tags=["dwd", "dim"],
    )
    dash = make_asset(
        db, clock, "bi.trade_dashboard", kind="dashboard", domain="trade", owner="bi-team",
        description="交易看板，展示成交额与订单量。",
        columns=None, tags=["bi"],
    )
    return orders, users, dash


def test_search_by_namespace_column_and_description(db, clock):
    orders, users, _ = _seed(db, clock)
    index = search.SearchIndex(db)
    res = index.query("email")
    assert res["total"] == 1
    assert res["items"][0]["namespace"] == "dwd.dim_user"
    assert "column_name" in res["items"][0]["matched_fields"]
    assert res["items"][0]["score"] > 0

    res2 = index.query("orders")
    assert [i["namespace"] for i in res2["items"]] == ["ods.orders"]

    res3 = index.query("看板")
    assert [i["namespace"] for i in res3["items"]] == ["bi.trade_dashboard"]


def test_search_prefix_match(db, clock):
    _seed(db, clock)
    index = search.SearchIndex(db)
    res = index.query("dash")
    assert [i["namespace"] for i in res["items"]] == ["bi.trade_dashboard"]
    res2 = index.query("ord")
    assert any(i["namespace"] == "ods.orders" for i in res2["items"])


def test_search_empty_query_lists_all_sorted_by_namespace(db, clock):
    _seed(db, clock)
    index = search.SearchIndex(db)
    res = index.query("")
    assert res["total"] == 3
    assert [i["namespace"] for i in res["items"]] == ["bi.trade_dashboard", "dwd.dim_user", "ods.orders"]


def test_search_filters(db, clock):
    _seed(db, clock)
    index = search.SearchIndex(db)
    assert [i["namespace"] for i in index.query("", kind="dashboard")["items"]] == ["bi.trade_dashboard"]
    assert [i["namespace"] for i in index.query("", domain="user")["items"]] == ["dwd.dim_user"]
    assert index.query("", tier="high")["total"] == 1
    assert index.query("", owner="bi-team")["total"] == 1
    assert index.query("", tag="ods")["total"] == 1
    assert index.query("", sensitivity="restricted")["total"] == 1
    assert index.query("", lifecycle="active")["total"] == 3


def test_facets_are_cross_filtered(db, clock):
    _seed(db, clock)
    index = search.SearchIndex(db)
    res = index.query("")
    assert res["facets"]["kind"] == {"table": 2, "dashboard": 1}
    assert res["facets"]["domain"] == {"trade": 2, "user": 1}
    # 选中 kind=table 后：kind 分面仍显示全部 kind 的计数（忽略自身过滤），其它分面随之收窄
    res2 = index.query("", kind="table")
    assert res2["facets"]["kind"] == {"table": 2, "dashboard": 1}
    assert res2["facets"]["domain"] == {"trade": 1, "user": 1}
    assert res2["items"][0]["namespace"] in ("dwd.dim_user", "ods.orders")


def test_pagination(db, clock):
    _seed(db, clock)
    index = search.SearchIndex(db)
    page1 = index.query("", limit=2, offset=0)
    page2 = index.query("", limit=2, offset=2)
    assert page1["total"] == 3 and len(page1["items"]) == 2 and len(page2["items"]) == 1
    assert not ({i["id"] for i in page1["items"]} & {i["id"] for i in page2["items"]})


def test_index_cache_invalidates_on_revision_change(db, clock):
    _seed(db, clock)
    index = search.SearchIndex(db)
    assert index.query("payment")["total"] == 0
    orders = db.one("SELECT id FROM assets WHERE namespace='ods.orders'")["id"]
    catalog.update_asset(db, clock.now(), "bob", orders, {"description": "订单表，新增 payment 结算说明。"})
    assert index.query("payment")["total"] == 1
    stats = index.stats()
    assert stats["documents"] == 3 and stats["terms"] > 0 and stats["revision"] == db.revision()


def test_annotation_update_visible_in_search(db, clock):
    users = make_asset(
        db, clock, "ods.users", description="用户注册表。",
        columns=[c("contact", "string", description="联系方式")],
    )
    index = search.SearchIndex(db)
    assert index.query("mobile")["total"] == 0
    catalog.put_schema(db, clock.now(), "alice", users["id"], [
        c("contact", "string", description="手机号 mobile phone"),
    ])
    assert index.query("mobile")["total"] == 1
    # 分类确认后的敏感级也反映在摘要上
    classification.scan_asset(db, clock.now(), "alice", users["id"])
    res = index.query("users")
    assert res["items"][0]["sensitivity"] == "public"


def test_suggest_columns(db, clock):
    _seed(db, clock)
    index = search.SearchIndex(db)
    suggestions = index.propose_columns("pay", limit=5)
    assert suggestions and suggestions[0]["column"] == "pay_amount"
    assert suggestions[0]["asset_name"] == "ods.orders"
    assert index.propose_columns("") == []
    assert index.propose_columns("zzzznomatch") == []


def test_field_weights_rank_name_above_description(db, clock):
    make_asset(db, clock, "ods.a", description="nothing special here", columns=[c("id", "bigint")])
    make_asset(db, clock, "x.y", description="keyword alpha appears only in description", columns=[c("id", "bigint")])
    make_asset(db, clock, "alpha.table", description="unrelated description text", columns=[c("id", "bigint")])
    index = search.SearchIndex(db)
    res = index.query("alpha")
    assert res["items"][0]["namespace"] == "alpha.table"
    assert {i["namespace"] for i in res["items"]} == {"alpha.table", "x.y"}


def test_sensitivity_filter_and_facet_labels(db, clock):
    make_asset(db, clock, "a.public", description="公开表描述", columns=[c("id", "bigint")])
    make_asset(db, clock, "a.secret", description="含敏感字段表描述", columns=[c("email", "string", sensitivity=3)])
    index = search.SearchIndex(db)
    res = index.query("表")
    assert res["facets"]["sensitivity"]["public"] == 1
    assert res["facets"]["sensitivity"]["restricted"] == 1
    restricted = index.query("", sensitivity="restricted")
    assert [i["namespace"] for i in restricted["items"]] == ["a.secret"]
    assert restricted["items"][0]["max_sensitivity"] == 3


def test_archived_assets_still_searchable_with_filter(db, clock):
    a = make_asset(db, clock, "ods.old", description="已归档的旧订单表，仅保留元数据。")
    catalog.update_asset(db, clock.now(), "bob", a["id"], {"lifecycle": "archived"})
    index = search.SearchIndex(db)
    assert index.query("old", lifecycle="archived")["total"] == 1
    assert index.query("old", lifecycle="active")["total"] == 0
    assert index.query("old")["total"] == 1
