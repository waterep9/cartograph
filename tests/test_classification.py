from __future__ import annotations

import pytest

from cartograph import catalog, classification, security
from cartograph.errors import Conflict, Invalid, NotFound
from helpers import c, make_asset


@pytest.mark.parametrize(
    "name,col_type,category,sensitivity",
    [
        ("email", "string", "pii.email", 3),
        ("user_email", "string", "pii.email", 3),
        ("e_mail", "text", "pii.email", 3),
        ("phone", "string", "pii.phone", 3),
        ("mobile_no", "string", "pii.phone", 3),
        ("user_phone", "bigint", "pii.phone", 3),
        ("id_card", "string", "pii.government_id", 3),
        ("idcard_no", "string", "pii.government_id", 3),
        ("passport_no", "string", "pii.government_id", 3),
        ("ssn", "string", "pii.government_id", 3),
        ("bank_card_no", "string", "financial.bank_card", 3),
        ("card_no", "string", "financial.bank_card", 3),
        ("password_hash", "string", "credential.secret", 3),
        ("api_key", "string", "credential.secret", 3),
        ("access_token", "string", "credential.secret", 3),
        ("full_name", "string", "pii.name", 2),
        ("receiver_name", "string", "pii.name", 2),
        ("shipping_address", "string", "pii.address", 2),
        ("postal_code", "string", "pii.address", 2),
        ("birth_date", "date", "pii.birthdate", 2),
        ("dob", "date", "pii.birthdate", 2),
        ("client_ip", "string", "pii.ip", 2),
        ("ip_address", "string", "pii.ip", 2),
        ("latitude", "double", "pii.location", 2),
        ("gps_lat", "double", "pii.location", 2),
        ("annual_salary", "decimal", "financial.income", 2),
        ("income", "decimal", "financial.income", 2),
    ],
)
def test_detectors_hit_expected_columns(name, col_type, category, sensitivity):
    hit = classification.detect_column({"name": name, "type": col_type})
    assert hit is not None, name
    assert hit["category"] == category
    assert hit["sensitivity"] == sensitivity
    assert 0 < hit["confidence"] <= 1
    assert hit["reason"]


@pytest.mark.parametrize(
    "name,col_type",
    [
        ("email_verified", "boolean"),
        ("phone_verified", "boolean"),
        ("order_id", "bigint"),
        ("username", "string"),
        ("amount", "decimal"),
        ("created_at", "timestamp"),
        ("password_reset_at", "timestamp"),
        ("full_name_len", "int"),
        ("hotel_id", "bigint"),
        ("token_count", "int"),
        ("address_id", "bigint"),
    ],
)
def test_detectors_skip_non_matching_or_wrong_type(name, col_type):
    assert classification.detect_column({"name": name, "type": col_type}) is None


def test_scan_creates_suggestions_and_is_idempotent(db, clock):
    asset = make_asset(
        db, clock, "ods.users",
        columns=[
            c("user_id", "bigint", nullable=False),
            c("email", "string"),
            c("phone", "string"),
            c("full_name", "string"),
            c("created_at", "timestamp"),
        ],
        owner="u", steward="s", description="用户表，包含邮箱手机号与姓名等字段。",
    )
    before_rev = db.revision()
    res = classification.scan_asset(db, clock.now(), "alice", asset["id"])
    assert res["columns_scanned"] == 5
    assert res["created"] == 3
    assert sorted(s["column_name"] for s in res["suggestions"]) == ["email", "full_name", "phone"]
    assert db.revision() > before_rev

    again = classification.scan_asset(db, clock.now(), "alice", asset["id"])
    assert again["created"] == 0
    assert again["existing_open"] == 3
    assert again["already_clean"] is False
    assert len(classification.list_suggestions(db, asset_id=asset["id"])) == 3


def test_scan_skips_columns_already_classified(db, clock):
    asset = make_asset(
        db, clock, "ods.users",
        columns=[
            c("email", "string", sensitivity=3, tags=["pii.email"]),
            c("phone", "string", sensitivity=3),
            c("full_name", "string", sensitivity=0),
        ],
        owner="u", steward="s", description="用户表，包含邮箱手机号与姓名等字段。",
    )
    res = classification.scan_asset(db, clock.now(), "alice", asset["id"])
    assert [s["column_name"] for s in res["suggestions"]] == ["full_name"]


def test_scan_clean_asset_reports_already_clean(db, clock):
    asset = make_asset(db, clock, "ods.orders", owner="team", steward="s", description="普通订单表，没有敏感字段。")
    res = classification.scan_asset(db, clock.now(), "alice", asset["id"])
    assert res["created"] == 0 and res["already_clean"] is True


def test_scan_unknown_asset(db, clock):
    with pytest.raises(NotFound):
        classification.scan_asset(db, clock.now(), "alice", "ast_missing")


def test_scan_all_and_accept_flow(db, clock):
    users = make_asset(
        db, clock, "ods.users",
        columns=[c("user_id", "bigint"), c("email", "string"), c("phone", "string")],
        owner="u", steward="s", description="用户表，包含邮箱手机号等敏感字段。",
    )
    orders = make_asset(
        db, clock, "ods.orders",
        columns=[c("order_id", "bigint"), c("client_ip", "string")],
        owner="u", steward="s", description="订单表，记录下单客户端 IP 地址。",
    )
    res = classification.scan_all(db, clock.now(), "alice")
    assert res["assets_scanned"] == 2
    assert res["suggestions_created"] == 3
    sugs = classification.list_suggestions(db, asset_id=users["id"])
    email_sug = [s for s in sugs if s["column_name"] == "email"][0]

    accepted = classification.accept_suggestion(db, clock.now(), "steward", email_sug["id"])
    assert accepted["suggestion"]["status"] == "accepted"
    assert accepted["column"]["sensitivity"] == 3
    assert accepted["column"]["tags"] == ["pii.email"]
    cols = {col["name"]: col for col in catalog.get_asset(db, users["id"])["columns"]}
    assert cols["email"]["sensitivity"] == 3
    assert cols["email"]["tags"] == ["pii.email"]
    assert cols["phone"]["sensitivity"] == 0
    # 注解更新不产生新 schema 版本
    assert catalog.get_asset(db, users["id"])["schema_version"] == 1

    # 重新扫描：已确认的列不再产生建议；手机号建议保留
    scan_again = classification.scan_asset(db, clock.now(), "alice", users["id"])
    assert scan_again["created"] == 0
    assert [s["column_name"] for s in scan_again["suggestions"]] == ["phone"]

    with pytest.raises(Conflict):
        classification.accept_suggestion(db, clock.now(), "steward", email_sug["id"])
    actions = [row["action"] for row in db.query("SELECT action FROM audit ORDER BY seq")]
    assert "classification.accepted" in actions and "classification.scanned" in actions
    assert security.verify_audit_chain(db)["ok"] is True
    assert orders["id"]


def test_accept_with_sensitivity_override(db, clock):
    asset = make_asset(
        db, clock, "ods.users",
        columns=[c("full_name", "string")],
        owner="u", steward="s", description="用户表，包含姓名字段用于测试重写。",
    )
    classification.scan_asset(db, clock.now(), "alice", asset["id"])
    sug = classification.list_suggestions(db, asset_id=asset["id"])[0]
    out = classification.accept_suggestion(db, clock.now(), "steward", sug["id"], sensitivity=3)
    assert out["suggestion"]["sensitivity"] == 2  # 建议本身的敏感级不变
    assert out["column"]["sensitivity"] == 3  # 人工上调敏感级
    with pytest.raises(Invalid):
        # 已处理的建议再次 accept 先撞 409
        classification.accept_suggestion(db, clock.now(), "steward", sug["id"], sensitivity=9)


def test_accept_invalid_override_sensitivity(db, clock):
    asset = make_asset(
        db, clock, "ods.users",
        columns=[c("email", "string")],
        owner="u", steward="s", description="用户表，包含邮箱字段用于测试非法参数。",
    )
    classification.scan_asset(db, clock.now(), "alice", asset["id"])
    sug = classification.list_suggestions(db, asset_id=asset["id"])[0]
    with pytest.raises(Invalid):
        classification.accept_suggestion(db, clock.now(), "steward", sug["id"], sensitivity=5)


def test_reject_suggestion_and_conflicts(db, clock):
    asset = make_asset(
        db, clock, "ods.users",
        columns=[c("phone", "string")],
        owner="u", steward="s", description="用户表，包含手机号字段用于测试驳回流程。",
    )
    classification.scan_asset(db, clock.now(), "alice", asset["id"])
    sug = classification.list_suggestions(db, asset_id=asset["id"])[0]
    res = classification.reject_suggestion(db, clock.now(), "steward", sug["id"])
    assert res["suggestion"]["status"] == "rejected"
    with pytest.raises(Conflict):
        classification.reject_suggestion(db, clock.now(), "steward", sug["id"])
    with pytest.raises(Conflict):
        classification.accept_suggestion(db, clock.now(), "steward", sug["id"])
    # 驳回后再次扫描会重新建议（因为该列仍未确认分级）
    rescan = classification.scan_asset(db, clock.now(), "alice", asset["id"])
    assert rescan["created"] == 1


def test_accept_after_column_removed_conflict(db, clock):
    asset = make_asset(
        db, clock, "ods.users",
        columns=[c("phone", "string"), c("user_id", "bigint")],
        owner="u", steward="s", description="用户表，包含手机号字段用于测试列变更冲突。",
    )
    classification.scan_asset(db, clock.now(), "alice", asset["id"])
    sug = classification.list_suggestions(db, asset_id=asset["id"])[0]
    # 通过 schema 变更移除 phone 列（由可空列改为不存在 → 需要审批，先直接改库模拟并发）
    with db.write() as conn:
        conn.execute("DELETE FROM columns WHERE asset_id=? AND name='phone'", (asset["id"],))
    with pytest.raises(Conflict):
        classification.accept_suggestion(db, clock.now(), "steward", sug["id"])


def test_suggestion_not_found(db, clock):
    with pytest.raises(NotFound):
        classification.accept_suggestion(db, clock.now(), "a", "sug_missing")
    with pytest.raises(NotFound):
        classification.reject_suggestion(db, clock.now(), "a", "sug_missing")
