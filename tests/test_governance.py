from __future__ import annotations

import pytest

from cartograph import catalog, governance, lineage
from cartograph.errors import Conflict, Invalid, NotFound
from helpers import add_edge, c, make_asset


GOOD = "这是一段足够长的资产描述文字，用于避免描述缺失规则命中。"


def rules_of(res):
    return sorted(f["rule_id"] for f in res["findings"])


def test_ownership_gap_for_high_tier_active_asset(db, clock):
    asset = make_asset(db, clock, "dws.orders", tier="critical", owner="team", steward="", description=GOOD)
    res = governance.evaluate(db, clock.now())
    assert "ownership_gap" in rules_of(res)
    finding = [f for f in res["findings"] if f["rule_id"] == "ownership_gap"][0]
    assert finding["severity"] == "high"
    assert finding["detail"]["missing"] == ["steward"]
    # 补齐 steward 后发现项消失（重算而非缓存）
    catalog.update_asset(db, clock.now(), "bob", asset["id"], {"steward": "alice"})
    res2 = governance.evaluate(db, clock.now())
    assert "ownership_gap" not in rules_of(res2)


def test_low_tier_missing_owner_not_ownership_gap(db, clock):
    make_asset(db, clock, "dws.low", tier="low", owner="", steward="", description=GOOD)
    res = governance.evaluate(db, clock.now())
    assert "ownership_gap" not in rules_of(res)


def test_restricted_unowned_rule(db, clock):
    asset = make_asset(
        db, clock, "finance.recon",
        steward="", tier="medium", owner="team", description=GOOD,
        columns=[c("id", "bigint"), c("bank_card_no", "string", sensitivity=3, tags=["financial.bank_card"])],
    )
    res = governance.evaluate(db, clock.now())
    finding = [f for f in res["findings"] if f["rule_id"] == "restricted_unowned"][0]
    assert finding["detail"]["columns"] == ["bank_card_no"]
    catalog.update_asset(db, clock.now(), "bob", asset["id"], {"steward": "alice"})
    assert "restricted_unowned" not in rules_of(governance.evaluate(db, clock.now()))


def test_sensitive_unclassified_rule(db, clock):
    asset = make_asset(
        db, clock, "ods.users",
        owner="team", steward="alice", description=GOOD,
        columns=[c("id", "bigint"), c("email", "string"), c("phone", "string", sensitivity=3, tags=["pii.phone"])],
    )
    res = governance.evaluate(db, clock.now())
    finding = [f for f in res["findings"] if f["rule_id"] == "sensitive_column_unclassified"][0]
    assert [c_["column"] for c_ in finding["detail"]["columns"]] == ["email"]
    # 确认分级后消失
    catalog.put_schema(db, clock.now(), "alice", asset["id"], [
        c("id", "bigint"),
        c("email", "string", sensitivity=3, tags=["pii.email"]),
        c("phone", "string", sensitivity=3, tags=["pii.phone"]),
    ])
    assert "sensitive_column_unclassified" not in rules_of(governance.evaluate(db, clock.now()))


def test_deprecated_with_consumers_rule(db, clock):
    old = make_asset(db, clock, "ods.old", owner="team", steward="alice", description=GOOD)
    new = make_asset(db, clock, "dwd.new", owner="team", steward="alice", description=GOOD)
    catalog.update_asset(db, clock.now(), "bob", old["id"], {"lifecycle": "deprecated"})
    # 没有下游时不应命中
    assert "deprecated_with_consumers" not in rules_of(governance.evaluate(db, clock.now()))
    add_edge(db, clock, old["id"], new["id"], job="migrate")
    res = governance.evaluate(db, clock.now())
    finding = [f for f in res["findings"] if f["rule_id"] == "deprecated_with_consumers"][0]
    assert finding["detail"]["downstream_edges"] == 1


def test_schema_missing_rule_only_for_dataset_kinds(db, clock):
    tab = make_asset(db, clock, "ads.scratch", owner="team", steward="alice", description=GOOD, columns=None)
    make_asset(db, clock, "bi.dashboard", kind="dashboard", owner="team", steward="alice", description=GOOD, columns=None)
    res = governance.evaluate(db, clock.now())
    missing = [f for f in res["findings"] if f["rule_id"] == "schema_missing"]
    assert [f["asset_id"] for f in missing] == [tab["id"]]
    catalog.put_schema(db, clock.now(), "alice", tab["id"], [c("id", "bigint")])
    assert "schema_missing" not in rules_of(governance.evaluate(db, clock.now()))


def test_missing_description_rule(db, clock):
    make_asset(db, clock, "dwd.dim_user", owner="team", steward="alice", description="用户维度")
    res = governance.evaluate(db, clock.now())
    finding = [f for f in res["findings"] if f["rule_id"] == "missing_description"][0]
    assert finding["severity"] == "low"
    assert finding["detail"]["description_length"] == 4


def test_waiver_hides_finding_until_expired(db, clock):
    asset = make_asset(db, clock, "dwd.dim_user", owner="team", steward="alice", description="用户维度")
    waiver = governance.create_waiver(db, clock.now(), "admin", asset["id"], "missing_description", "历史遗留，排期补齐说明", ttl_seconds=3600)
    assert waiver["active"] is True
    res = governance.evaluate(db, clock.now())
    assert "missing_description" not in rules_of(res)
    assert res["summary"]["waived"] == 1
    with_waived = governance.evaluate(db, clock.now(), include_waived=True)
    assert any(f["rule_id"] == "missing_description" and f["waived"] for f in with_waived["findings"])

    clock.advance(3601)
    res_after = governance.evaluate(db, clock.now())
    assert "missing_description" in rules_of(res_after)
    assert res_after["summary"]["waived"] == 0
    assert governance.list_waivers(db, clock.now()) == []
    assert len(governance.list_waivers(db, clock.now(), include_inactive=True)) == 1
    # 过期后可以重新申请豁免
    again = governance.create_waiver(db, clock.now(), "admin", asset["id"], "missing_description", "再次豁免：等待重构完成", ttl_seconds=60)
    assert again["id"] != waiver["id"]


def test_waiver_expires_at_and_validation(db, clock):
    asset = make_asset(db, clock, "dwd.dim_user", owner="team", steward="alice", description="用户维度")
    now = clock.now()
    with pytest.raises(Invalid):
        governance.create_waiver(db, now, "admin", asset["id"], "unknown_rule", "理由足够长")
    with pytest.raises(NotFound):
        governance.create_waiver(db, now, "admin", "ast_missing", "missing_description", "理由足够长")
    with pytest.raises(Invalid):
        governance.create_waiver(db, now, "admin", asset["id"], "missing_description", "短")
    with pytest.raises(Invalid):
        governance.create_waiver(db, now, "admin", asset["id"], "missing_description", "理由足够长", expires_at=now - 10)
    with pytest.raises(Invalid):
        governance.create_waiver(db, now, "admin", asset["id"], "missing_description", "理由足够长", ttl_seconds=0)
    # 没有该规则发现项的资产不能豁免
    clean = make_asset(db, clock, "ods.clean", owner="team", steward="alice", description=GOOD)
    with pytest.raises(Invalid):
        governance.create_waiver(db, now, "admin", clean["id"], "missing_description", "理由足够长")
    w = governance.create_waiver(db, now, "admin", asset["id"], "missing_description", "理由足够长", expires_at=now + 100)
    assert w["expires_at"] == now + 100
    with pytest.raises(Conflict):
        governance.create_waiver(db, now, "admin", asset["id"], "missing_description", "再来一条有效豁免", ttl_seconds=50)


def test_revoke_waiver_is_idempotent(db, clock):
    asset = make_asset(db, clock, "dwd.dim_user", owner="team", steward="alice", description="用户维度")
    w = governance.create_waiver(db, clock.now(), "admin", asset["id"], "missing_description", "理由足够长", ttl_seconds=3600)
    first = governance.revoke_waiver(db, clock.now(), "admin", w["id"])
    assert first["already_revoked"] is False
    assert first["waiver"]["active"] is False
    second = governance.revoke_waiver(db, clock.now(), "admin", w["id"])
    assert second["already_revoked"] is True
    assert "missing_description" in rules_of(governance.evaluate(db, clock.now()))
    with pytest.raises(NotFound):
        governance.revoke_waiver(db, clock.now(), "admin", "wvr_missing")
    # 撤销后可重新申请
    w2 = governance.create_waiver(db, clock.now(), "admin", asset["id"], "missing_description", "理由足够长", ttl_seconds=60)
    assert w2["id"] != w["id"]
    events = [row["type"] for row in db.query("SELECT type FROM events")]
    assert events.count("governance.waiver_created") == 2
    assert events.count("governance.waiver_revoked") == 1


def test_findings_filters_and_rules_catalog(db, clock):
    make_asset(db, clock, "dw.a", tier="high", steward="", owner="team", description=GOOD)
    make_asset(db, clock, "dw.b", tier="medium", steward="alice", owner="", description=GOOD)
    res = governance.evaluate(db, clock.now(), severity="high")
    assert len(res["findings"]) >= 1
    assert all(f["severity"] == "high" for f in res["findings"])
    assert res["summary"]["by_severity"]["high"] >= 1
    assert res["summary"]["by_severity"]["medium"] == 0
    rules = governance.evaluate(db, clock.now())["rules"]
    assert {r["id"] for r in rules} == set(governance.RULES)
    with pytest.raises(Invalid):
        governance.evaluate(db, clock.now(), rule_id="nope")
    with pytest.raises(Invalid):
        governance.evaluate(db, clock.now(), rule_id="nope", asset_id="x")


def test_lineage_independence_in_governance(db, clock):
    old = make_asset(db, clock, "ods.old", owner="team", steward="alice", description=GOOD)
    new = make_asset(db, clock, "dwd.new", owner="team", steward="alice", description=GOOD)
    add_edge(db, clock, old["id"], new["id"], job="j")
    assert lineage.lineage_summary(db)["edges"] == 1
    catalog.update_asset(db, clock.now(), "bob", old["id"], {"lifecycle": "archived"})
    assert "deprecated_with_consumers" in rules_of(governance.evaluate(db, clock.now()))
