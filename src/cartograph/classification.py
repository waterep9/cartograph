"""敏感字段识别（确定性规则）与人工确认闭环。

这不是"AI 猜字段"，而是**可解释的确定性检测器**：每条建议都带 detector / category /
confidence / reason，由数据管家确认（accept）或拒绝（reject）。接受后写回当前列的
`sensitivity` 与 `tags`，不产生新的 schema 版本（注解不是结构变更）。

检测只在列名 + 类型上做判断，规则表可测试、可审计、不会随模型漂移。
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from . import ids, security
from .db import Database, touch_revision
from .errors import Conflict, Invalid, NotFound
from .events import record_event

# detector, category, sensitivity, confidence, name regex, allowed column types
DETECTORS: tuple[dict[str, Any], ...] = (
    {
        "detector": "email",
        "category": "pii.email",
        "sensitivity": 3,
        "confidence": 0.95,
        "regex": r"e_?mail",
        "types": ("string", "text"),
        "reason": "列名形如 email / e_mail，且为字符串类型",
    },
    {
        "detector": "phone",
        "category": "pii.phone",
        "sensitivity": 3,
        "confidence": 0.92,
        "regex": r"(^|_)(phone|mobile|tel|msisdn)(_|$)",
        "types": ("string", "text", "int", "bigint"),
        "reason": "列名含 phone / mobile / tel / msisdn",
    },
    {
        "detector": "government_id",
        "category": "pii.government_id",
        "sensitivity": 3,
        "confidence": 0.95,
        "regex": r"(^|_)(id_?card|idcard|ssn|passport(_?no)?|identity_?(no|num|number)?|national_?id)(_|$)",
        "types": ("string", "text"),
        "reason": "列名形如 id_card / ssn / passport / identity_no",
    },
    {
        "detector": "bank_card",
        "category": "financial.bank_card",
        "sensitivity": 3,
        "confidence": 0.90,
        "regex": r"(^|_)(bank_?card|card_?no|card_?number|iban)(_|$)",
        "types": ("string", "text"),
        "reason": "列名形如 bank_card / card_no / iban",
    },
    {
        "detector": "credential",
        "category": "credential.secret",
        "sensitivity": 3,
        "confidence": 0.93,
        "regex": r"(^|_)(password|passwd|pwd|secret|api_?key|access_?key|private_?key|token)(_|$)",
        "types": ("string", "text"),
        "reason": "列名形如 password / secret / token / api_key",
    },
    {
        "detector": "person_name",
        "category": "pii.name",
        "sensitivity": 2,
        "confidence": 0.85,
        "regex": r"(^|_)(full_?name|real_?name|customer_?name|contact_?name|receiver_?name|first_?name|last_?name)(_|$)",
        "types": ("string", "text"),
        "reason": "列名形如 full_name / real_name / customer_name",
    },
    {
        "detector": "ip_address",
        "category": "pii.ip",
        "sensitivity": 2,
        "confidence": 0.80,
        "regex": r"(^|_)(ip|ip_?addr(ess)?|client_?ip|remote_?ip)(_|$)",
        "types": ("string", "text"),
        "reason": "列名形如 ip / client_ip / ip_address",
    },
    {
        "detector": "address",
        "category": "pii.address",
        "sensitivity": 2,
        "confidence": 0.85,
        "regex": r"(^|_)(address|addr|home_?address|shipping_?address|billing_?address|postal_?code|zip_?code)(_|$)",
        "types": ("string", "text"),
        "reason": "列名形如 address / shipping_address / postal_code",
    },
    {
        "detector": "birthdate",
        "category": "pii.birthdate",
        "sensitivity": 2,
        "confidence": 0.88,
        "regex": r"(^|_)(birth(_?(day|date))?|dob)(_|$)",
        "types": ("date", "timestamp", "string", "text"),
        "reason": "列名形如 birth_date / birthday / dob",
    },
    {
        "detector": "geo",
        "category": "pii.location",
        "sensitivity": 2,
        "confidence": 0.78,
        "regex": r"(^|_)(latitude|longitude|lat|lng|lon|gps(_?(lat|lon))?)(_|$)",
        "types": ("float", "double", "decimal", "string", "text"),
        "reason": "列名形如 latitude / longitude / gps_lat",
    },
    {
        "detector": "income",
        "category": "financial.income",
        "sensitivity": 2,
        "confidence": 0.80,
        "regex": r"(^|_)(salary|income|annual_?salary|compensation)(_|$)",
        "types": ("int", "bigint", "float", "double", "decimal"),
        "reason": "列名形如 salary / income / compensation",
    },
)

CATEGORIES: dict[str, dict[str, Any]] = {
    det["category"]: {
        "detector": det["detector"],
        "sensitivity": det["sensitivity"],
        "label": det["category"].split(".", 1)[-1].replace("_", " "),
    }
    for det in DETECTORS
}

_COMPILED = [(det, re.compile(det["regex"])) for det in DETECTORS]


def detect_column(column: dict[str, Any]) -> dict[str, Any] | None:
    """对单个列做确定性检测，返回首个命中的检测结果或 None。"""
    name = str(column.get("name", "")).lower()
    col_type = str(column.get("type", "")).lower()
    for det, pattern in _COMPILED:
        if col_type not in det["types"]:
            continue
        if pattern.search(name):
            return {
                "detector": det["detector"],
                "category": det["category"],
                "sensitivity": det["sensitivity"],
                "confidence": det["confidence"],
                "reason": det["reason"],
            }
    return None


def suggestion_view(row: sqlite3.Row | dict, asset_name: str | None = None) -> dict:
    view = {
        "id": row["id"],
        "asset_id": row["asset_id"],
        "column_name": row["column_name"],
        "category": row["category"],
        "sensitivity": int(row["sensitivity"]),
        "confidence": float(row["confidence"]),
        "detector": row["detector"],
        "reason": row["reason"],
        "status": row["status"],
        "decided_by": row["decided_by"],
        "decided_at": row["decided_at"],
        "created_at": row["created_at"],
    }
    if asset_name is not None:
        view["asset_name"] = asset_name
    return view


def list_suggestions(
    db: Database, *, asset_id: str | None = None, status: str | None = "open", limit: int = 200
) -> list[dict]:
    limit = max(1, min(int(limit), 500))
    sql = (
        "SELECT s.*, a.namespace AS asset_name FROM classification_suggestions s "
        "LEFT JOIN assets a ON a.id = s.asset_id WHERE 1=1"
    )
    params: list[Any] = []
    if asset_id:
        sql += " AND s.asset_id = ?"
        params.append(asset_id)
    if status:
        sql += " AND s.status = ?"
        params.append(status)
    sql += " ORDER BY s.created_at DESC, s.id DESC LIMIT ?"
    params.append(limit)
    return [suggestion_view(row, row["asset_name"]) for row in db.query(sql, params)]


def _needs_detection(column: dict[str, Any]) -> dict[str, Any] | None:
    hit = detect_column(column)
    if hit is None:
        return None
    # 已人工确认或已打上同类别标签的列不再建议
    if hit["category"] in column.get("tags", []):
        return None
    if int(column.get("sensitivity", 0)) >= hit["sensitivity"]:
        return None
    return hit


def scan_asset(db: Database, now: float, actor: str, asset_id: str) -> dict:
    from .catalog import _asset_row, load_columns

    asset = _asset_row(db, asset_id)
    columns = load_columns(db, asset_id)
    created = 0
    skipped_existing = 0
    scanned = len(columns)
    open_suggestions: list[dict] = []
    with db.write() as conn:
        for col in columns:
            hit = _needs_detection(col)
            if hit is None:
                continue
            existing = conn.execute(
                "SELECT id FROM classification_suggestions WHERE asset_id=? AND column_name=? "
                "AND category=? AND status='open'",
                (asset_id, col["name"], hit["category"]),
            ).fetchone()
            if existing is not None:
                skipped_existing += 1
                open_suggestions.append({"id": existing["id"]})
                continue
            sid = ids.suggestion_id()
            try:
                conn.execute(
                    "INSERT INTO classification_suggestions(id, asset_id, column_name, category, "
                    "sensitivity, confidence, detector, reason, status, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,'open',?)",
                    (
                        sid, asset_id, col["name"], hit["category"], hit["sensitivity"],
                        hit["confidence"], hit["detector"], hit["reason"], float(now),
                    ),
                )
                created += 1
            except sqlite3.IntegrityError:
                skipped_existing += 1
        if created:
            touch_revision(conn)
        security.append_audit(
            db, now, actor, "classification.scanned", "asset", asset_id,
            {"scanned": scanned, "created": created, "existing_open": skipped_existing},
        )
        if created:
            record_event(
                db, now, "classification.scanned", asset_id,
                {
                    "asset_id": asset_id,
                    "namespace": asset["namespace"],
                    "columns_scanned": scanned,
                    "suggestions_created": created,
                },
            )
    return {
        "asset_id": asset_id,
        "asset_name": asset["namespace"],
        "columns_scanned": scanned,
        "created": created,
        "existing_open": skipped_existing,
        "suggestions": list_suggestions(db, asset_id=asset_id, status="open"),
        "already_clean": created == 0 and skipped_existing == 0,
    }


def scan_all(db: Database, now: float, actor: str, asset_ids: list[str] | None = None) -> dict:
    if asset_ids:
        targets = list(asset_ids)
    else:
        targets = [
            row["id"]
            for row in db.query("SELECT id FROM assets WHERE lifecycle != 'archived' ORDER BY namespace")
        ]
    results = []
    total_created = 0
    total_columns = 0
    for aid in targets:
        res = scan_asset(db, now, actor, aid)
        results.append(
            {
                "asset_id": aid,
                "asset_name": res["asset_name"],
                "created": res["created"],
                "columns_scanned": res["columns_scanned"],
            }
        )
        total_created += res["created"]
        total_columns += res["columns_scanned"]
    return {
        "assets_scanned": len(results),
        "columns_scanned": total_columns,
        "suggestions_created": total_created,
        "results": results,
    }


def accept_suggestion(
    db: Database, now: float, actor: str, suggestion_id: str, *, sensitivity: int | None = None
) -> dict:
    row = db.one("SELECT * FROM classification_suggestions WHERE id=?", (suggestion_id,))
    if row is None:
        raise NotFound("分类建议不存在", suggestion_id=suggestion_id)
    target_sens = int(row["sensitivity"]) if sensitivity is None else int(sensitivity)
    if target_sens < 0 or target_sens > 3:
        raise Invalid("sensitivity 必须在 0-3 之间")
    with db.write() as conn:
        cur = conn.execute(
            "UPDATE classification_suggestions SET status='accepted', decided_by=?, decided_at=? "
            "WHERE id=? AND status='open'",
            (actor, float(now), suggestion_id),
        )
        if cur.rowcount == 0:
            raise Conflict(
                f"分类建议已处理（当前状态 {row['status']}）", suggestion_id=suggestion_id
            )
        col = conn.execute(
            "SELECT sensitivity, tags FROM columns WHERE asset_id=? AND name=?",
            (row["asset_id"], row["column_name"]),
        ).fetchone()
        if col is None:
            raise Conflict(
                "目标列已不存在（schema 可能已变更），建议无法落地",
                suggestion_id=suggestion_id,
                column=row["column_name"],
            )
        tags = json.loads(col["tags"])
        if row["category"] not in tags:
            tags.append(row["category"])
        new_sens = max(int(col["sensitivity"]), target_sens)
        conn.execute(
            "UPDATE columns SET sensitivity=?, tags=? WHERE asset_id=? AND name=?",
            (new_sens, json.dumps(tags, ensure_ascii=False), row["asset_id"], row["column_name"]),
        )
        conn.execute(
            "UPDATE assets SET revision=revision+1, updated_at=? WHERE id=?",
            (float(now), row["asset_id"]),
        )
        touch_revision(conn)
        security.append_audit(
            db, now, actor, "classification.accepted", "suggestion", suggestion_id,
            {
                "asset_id": row["asset_id"],
                "column": row["column_name"],
                "category": row["category"],
                "sensitivity": new_sens,
            },
        )
        record_event(
            db, now, "classification.accepted", row["asset_id"],
            {
                "suggestion_id": suggestion_id,
                "asset_id": row["asset_id"],
                "column": row["column_name"],
                "category": row["category"],
                "sensitivity": new_sens,
            },
        )
    updated = db.one("SELECT * FROM classification_suggestions WHERE id=?", (suggestion_id,))
    return {
        "suggestion": suggestion_view(updated),
        "column": {"asset_id": row["asset_id"], "name": row["column_name"], "sensitivity": new_sens, "tags": tags},
    }


def reject_suggestion(db: Database, now: float, actor: str, suggestion_id: str) -> dict:
    row = db.one("SELECT * FROM classification_suggestions WHERE id=?", (suggestion_id,))
    if row is None:
        raise NotFound("分类建议不存在", suggestion_id=suggestion_id)
    with db.write() as conn:
        cur = conn.execute(
            "UPDATE classification_suggestions SET status='rejected', decided_by=?, decided_at=? "
            "WHERE id=? AND status='open'",
            (actor, float(now), suggestion_id),
        )
        if cur.rowcount == 0:
            raise Conflict(
                f"分类建议已处理（当前状态 {row['status']}）", suggestion_id=suggestion_id
            )
        touch_revision(conn)
        security.append_audit(
            db, now, actor, "classification.rejected", "suggestion", suggestion_id,
            {"asset_id": row["asset_id"], "column": row["column_name"], "category": row["category"]},
        )
        record_event(
            db, now, "classification.rejected", row["asset_id"],
            {
                "suggestion_id": suggestion_id,
                "asset_id": row["asset_id"],
                "column": row["column_name"],
                "category": row["category"],
            },
        )
    updated = db.one("SELECT * FROM classification_suggestions WHERE id=?", (suggestion_id,))
    return {"suggestion": suggestion_view(updated)}
