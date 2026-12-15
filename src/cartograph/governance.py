"""治理规则与豁免（waiver）。

规则是**纯函数式**的：每次按当前库内事实重新计算发现项，不做状态缓存，避免
"资产已补齐 owner 但治理面板还挂着旧告警"。豁免绑定 (asset_id, rule_id)，
必须写明理由，可选到期时间；到期后自动重新出现在未豁免列表里（不需要 sweeper）。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import classification, ids, security
from .db import Database, touch_revision
from .errors import Conflict, Invalid, NotFound
from .events import record_event

RULES: dict[str, dict[str, Any]] = {
    "ownership_gap": {
        "severity": "high",
        "title": "核心资产缺少负责人或数据管家",
        "description": "critical/high 分级的活跃资产必须同时有 owner（团队）与 steward（个人）。",
    },
    "restricted_unowned": {
        "severity": "high",
        "title": "受限字段所在资产缺少数据管家",
        "description": "包含 restricted（敏感级 3）字段的资产必须有 steward 负责访问与脱敏。",
    },
    "sensitive_column_unclassified": {
        "severity": "high",
        "title": "疑似敏感字段尚未确认分级",
        "description": "检测器命中敏感字段（敏感级 >= 2），但该列敏感级/标签尚未确认。",
    },
    "deprecated_with_consumers": {
        "severity": "medium",
        "title": "已下线资产仍有下游消费者",
        "description": "资产处于 deprecated/archived，但血缘图上仍有下游出边，消费者需迁移。",
    },
    "schema_missing": {
        "severity": "medium",
        "title": "活跃资产缺少 Schema",
        "description": "活跃资产尚未登记任何列定义，无法做契约治理与影响分析。",
    },
    "missing_description": {
        "severity": "low",
        "title": "资产描述缺失或过短",
        "description": "活跃资产描述少于 10 个字符，不利于发现与理解。",
    },
}

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}


def finding_id(asset_id: str, rule_id: str) -> str:
    return f"{asset_id}:{rule_id}"


def _active_waivers(db: Database, now: float) -> dict[tuple[str, str], dict]:
    out: dict[tuple[str, str], dict] = {}
    rows = db.query("SELECT * FROM waivers WHERE revoked_at IS NULL")
    for row in rows:
        if row["expires_at"] is not None and float(row["expires_at"]) <= float(now):
            continue
        out[(row["asset_id"], row["rule_id"])] = dict(row)
    return out


def _waiver_view(row: dict) -> dict:
    return {
        "id": row["id"],
        "asset_id": row["asset_id"],
        "rule_id": row["rule_id"],
        "reason": row["reason"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "revoked_at": row["revoked_at"],
        "revoked_by": row["revoked_by"],
    }


def _compute_findings(db: Database) -> list[dict]:
    assets = [dict(row) for row in db.query("SELECT * FROM assets ORDER BY namespace")]
    columns_by_asset: dict[str, list[dict]] = {}
    for row in db.query("SELECT * FROM columns ORDER BY asset_id, ordinal"):
        columns_by_asset.setdefault(row["asset_id"], []).append(
            {
                "name": row["name"],
                "type": row["type"],
                "sensitivity": int(row["sensitivity"]),
                "tags": json.loads(row["tags"]),
            }
        )
    out_edges: dict[str, int] = {}
    for row in db.query("SELECT src_asset, COUNT(*) AS n FROM lineage_edges GROUP BY src_asset"):
        out_edges[row["src_asset"]] = int(row["n"])

    findings: list[dict] = []

    def add(asset: dict, rule_id: str, message: str, detail: dict | None = None) -> None:
        meta = RULES[rule_id]
        findings.append(
            {
                "id": finding_id(asset["id"], rule_id),
                "rule_id": rule_id,
                "rule_title": meta["title"],
                "severity": meta["severity"],
                "asset_id": asset["id"],
                "asset_name": asset["namespace"],
                "message": message,
                "detail": detail or {},
            }
        )

    for asset in assets:
        aid = asset["id"]
        cols = columns_by_asset.get(aid, [])
        active = asset["lifecycle"] == "active"

        if active and asset["tier"] in ("critical", "high"):
            missing = [field for field in ("owner", "steward") if not asset[field]]
            if missing:
                add(
                    asset, "ownership_gap",
                    f"{asset['tier']} 资产 {asset['namespace']} 缺少 {'/'.join(missing)}",
                    {"missing": missing},
                )

        restricted_cols = [c["name"] for c in cols if c["sensitivity"] >= 3]
        if restricted_cols and not asset["steward"] and asset["lifecycle"] != "archived":
            add(
                asset, "restricted_unowned",
                f"资产 {asset['namespace']} 含 restricted 字段（{', '.join(restricted_cols[:5])}）但没有 steward",
                {"columns": restricted_cols},
            )

        unclassified: list[dict] = []
        for col in cols:
            hit = classification._needs_detection(col)
            if hit is not None and hit["sensitivity"] >= 2:
                unclassified.append(
                    {
                        "column": col["name"],
                        "category": hit["category"],
                        "suggested_sensitivity": hit["sensitivity"],
                    }
                )
        if unclassified:
            add(
                asset, "sensitive_column_unclassified",
                f"资产 {asset['namespace']} 有 {len(unclassified)} 个疑似敏感字段未确认分级",
                {"columns": unclassified},
            )

        if asset["lifecycle"] in ("deprecated", "archived") and out_edges.get(aid, 0) > 0:
            add(
                asset, "deprecated_with_consumers",
                f"已下线资产 {asset['namespace']} 仍有 {out_edges[aid]} 条下游依赖边",
                {"downstream_edges": out_edges[aid]},
            )

        if active and asset["kind"] in ("table", "view", "topic") and int(asset["schema_version"]) == 0:
            add(asset, "schema_missing", f"活跃资产 {asset['namespace']} 尚未登记 schema", {})

        if active and len((asset["description"] or "").strip()) < 10:
            add(
                asset, "missing_description",
                f"活跃资产 {asset['namespace']} 缺少描述（少于 10 字符）",
                {"description_length": len((asset["description"] or "").strip())},
            )
    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 9), f["asset_name"], f["rule_id"]))
    return findings


def evaluate(
    db: Database,
    now: float,
    *,
    asset_id: str | None = None,
    rule_id: str | None = None,
    severity: str | None = None,
    include_waived: bool = False,
) -> dict:
    if rule_id and rule_id not in RULES:
        raise Invalid(f"未知治理规则: {rule_id}", allowed=sorted(RULES))
    findings = _compute_findings(db)
    waivers = _active_waivers(db, now)
    annotated: list[dict] = []
    for finding in findings:
        waiver = waivers.get((finding["asset_id"], finding["rule_id"]))
        item = dict(finding)
        item["waived"] = waiver is not None
        item["waiver"] = (
            {
                "id": waiver["id"],
                "reason": waiver["reason"],
                "expires_at": waiver["expires_at"],
                "created_by": waiver["created_by"],
            }
            if waiver
            else None
        )
        annotated.append(item)

    filtered = annotated
    if asset_id:
        filtered = [f for f in filtered if f["asset_id"] == asset_id]
    if rule_id:
        filtered = [f for f in filtered if f["rule_id"] == rule_id]
    if severity:
        filtered = [f for f in filtered if f["severity"] == severity]

    by_rule: dict[str, int] = {}
    by_severity: dict[str, int] = {"high": 0, "medium": 0, "low": 0}
    unwaived_count = 0
    for finding in filtered:
        if finding["waived"]:
            continue
        unwaived_count += 1
        by_rule[finding["rule_id"]] = by_rule.get(finding["rule_id"], 0) + 1
        by_severity[finding["severity"]] = by_severity.get(finding["severity"], 0) + 1
    visible = filtered if include_waived else [f for f in filtered if not f["waived"]]
    return {
        "findings": visible,
        "summary": {
            "total": len(filtered),
            "unwaived": unwaived_count,
            "waived": len(filtered) - unwaived_count,
            "by_rule": by_rule,
            "by_severity": by_severity,
        },
        "rules": [
            {"id": rid, "severity": meta["severity"], "title": meta["title"], "description": meta["description"]}
            for rid, meta in RULES.items()
        ],
    }


def waiver_view(row: sqlite3.Row | dict, now: float | None = None) -> dict:
    view = _waiver_view(dict(row))
    if now is not None:
        view["active"] = (
            view["revoked_at"] is None
            and (view["expires_at"] is None or float(view["expires_at"]) > float(now))
        )
    return view


def create_waiver(
    db: Database,
    now: float,
    actor: str,
    asset_id: str,
    rule_id: str,
    reason: str,
    *,
    expires_at: float | None = None,
    ttl_seconds: float | None = None,
) -> dict:
    if rule_id not in RULES:
        raise Invalid(f"未知治理规则: {rule_id}", allowed=sorted(RULES))
    asset = db.one("SELECT id, namespace FROM assets WHERE id=?", (asset_id,))
    if asset is None:
        raise NotFound("资产不存在", asset_id=asset_id)
    reason = str(reason or "").strip()
    if len(reason) < 5:
        raise Invalid("豁免理由至少 5 个字符")
    if len(reason) > 500:
        raise Invalid("豁免理由过长（最多 500 字符）")
    if ttl_seconds is not None:
        ttl = float(ttl_seconds)
        if ttl <= 0:
            raise Invalid("ttl_seconds 必须大于 0")
        expires_at = float(now) + ttl
    if expires_at is not None and float(expires_at) <= float(now):
        raise Invalid("expires_at 必须晚于当前时间")

    existing_active = db.one(
        "SELECT id, expires_at FROM waivers WHERE asset_id=? AND rule_id=? AND revoked_at IS NULL",
        (asset_id, rule_id),
    )
    if existing_active is not None and (
        existing_active["expires_at"] is None or float(existing_active["expires_at"]) > float(now)
    ):
        raise Conflict(
            "该资产此规则已有生效中的豁免",
            asset_id=asset_id,
            rule_id=rule_id,
            waiver_id=existing_active["id"],
        )
    if existing_active is not None:
        # 已自然过期的旧豁免：撤销后允许重新申请（部分唯一索引只约束未撤销记录）
        with db.write() as conn:
            conn.execute(
                "UPDATE waivers SET revoked_at=?, revoked_by='system:expired' WHERE id=?",
                (float(now), existing_active["id"]),
            )
    current = evaluate(db, now, asset_id=asset_id, rule_id=rule_id)
    if not current["findings"]:
        raise Invalid("该资产当前不存在此规则的未豁免发现项", asset_id=asset_id, rule_id=rule_id)

    wid = ids.waiver_id()
    try:
        with db.write() as conn:
            conn.execute(
                "INSERT INTO waivers(id, asset_id, rule_id, reason, created_by, created_at, expires_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (wid, asset_id, rule_id, reason, actor, float(now), expires_at),
            )
            touch_revision(conn)
            security.append_audit(
                db, now, actor, "governance.waiver_created", "waiver", wid,
                {"asset_id": asset_id, "rule_id": rule_id, "expires_at": expires_at, "reason": reason},
            )
            record_event(
                db, now, "governance.waiver_created", asset_id,
                {
                    "waiver_id": wid,
                    "asset_id": asset_id,
                    "namespace": asset["namespace"],
                    "rule_id": rule_id,
                    "expires_at": expires_at,
                },
            )
    except sqlite3.IntegrityError as exc:
        raise Conflict("该资产此规则已有生效中的豁免", asset_id=asset_id, rule_id=rule_id) from exc
    row = db.one("SELECT * FROM waivers WHERE id=?", (wid,))
    return waiver_view(row, now)


def revoke_waiver(db: Database, now: float, actor: str, waiver_id: str) -> dict:
    row = db.one("SELECT * FROM waivers WHERE id=?", (waiver_id,))
    if row is None:
        raise NotFound("豁免不存在", waiver_id=waiver_id)
    if row["revoked_at"] is not None:
        return {"waiver": waiver_view(row, now), "already_revoked": True}
    with db.write() as conn:
        cur = conn.execute(
            "UPDATE waivers SET revoked_at=?, revoked_by=? WHERE id=? AND revoked_at IS NULL",
            (float(now), actor, waiver_id),
        )
        if cur.rowcount == 0:
            row = db.one("SELECT * FROM waivers WHERE id=?", (waiver_id,))
            return {"waiver": waiver_view(row, now), "already_revoked": True}
        touch_revision(conn)
        security.append_audit(
            db, now, actor, "governance.waiver_revoked", "waiver", waiver_id,
            {"asset_id": row["asset_id"], "rule_id": row["rule_id"]},
        )
        record_event(
            db, now, "governance.waiver_revoked", row["asset_id"],
            {"waiver_id": waiver_id, "asset_id": row["asset_id"], "rule_id": row["rule_id"]},
        )
    fresh = db.one("SELECT * FROM waivers WHERE id=?", (waiver_id,))
    return {"waiver": waiver_view(fresh, now), "already_revoked": False}


def list_waivers(db: Database, now: float, *, asset_id: str | None = None, include_inactive: bool = False) -> list[dict]:
    sql = "SELECT * FROM waivers WHERE 1=1"
    params: list[Any] = []
    if asset_id:
        sql += " AND asset_id=?"
        params.append(asset_id)
    sql += " ORDER BY created_at DESC, id DESC"
    out = []
    for row in db.query(sql, params):
        view = waiver_view(row, now)
        if not include_inactive and not view["active"]:
            continue
        out.append(view)
    return out
