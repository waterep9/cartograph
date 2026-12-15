"""资产目录与 Schema 契约服务层。

职责：

* 资产注册、元数据更新（乐观并发 revision）、生命周期状态机；
* Schema 提交：结构相同 → 注解原地更新；兼容 → 直接产生新版本；不兼容 → 生成待审批变更单
  并附带**下游影响面**（字段级血缘）；审批通过后再次校验基准版本（stale 检测）；
* 所有变更与事件/审计/修订号在同一事务提交。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import lineage, security
from .clock import Clock
from .db import Database, touch_revision
from .errors import Conflict, Forbidden, Invalid, NotFound
from .events import record_event
from .ids import asset_id as new_asset_id
from .ids import change_id as new_change_id
from .schema_engine import (
    POLICIES,
    SENSITIVITY_LABELS,
    annotation_changes,
    diff_schemas,
    evaluate_schema,
    fingerprint,
    normalize_schema,
    summarize,
)

KINDS = ("table", "view", "topic", "dashboard", "metric", "file")
TIERS = ("critical", "high", "medium", "low")
LIFECYCLES = ("proposed", "active", "deprecated", "archived")
TRANSITIONS: dict[str, tuple[str, ...]] = {
    "proposed": ("active", "archived"),
    "active": ("deprecated", "archived"),
    "deprecated": ("active", "archived"),
    "archived": (),
}
NAMESPACE_MAX = 200


def _norm_namespace(value: Any) -> str:
    ns = str(value or "").strip().lower()
    if not ns or len(ns) > NAMESPACE_MAX:
        raise Invalid("namespace 不能为空且不超过 200 字符")
    for ch in ns:
        if not (ch.isalnum() or ch in "_.-"):
            raise Invalid(f"namespace 含非法字符: {ch!r}")
    if not (ns[0].isalnum() or ns[0] == "_"):
        raise Invalid("namespace 必须以字母/数字/下划线开头")
    return ns


def _norm_text(value: Any, field: str, limit: int = 200) -> str:
    text = str(value if value is not None else "").strip()
    if len(text) > limit:
        raise Invalid(f"{field} 超过长度上限 {limit}")
    return text


def _norm_tags(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise Invalid("tags 必须是字符串数组")
    out: list[str] = []
    for tag in value:
        text = str(tag).strip().lower()
        if not text:
            continue
        if len(text) > 64:
            raise Invalid("tag 超过 64 字符")
        if text not in out:
            out.append(text)
    if len(out) > 30:
        raise Invalid("tags 数量超过上限 30")
    return out


def _check_kind(kind: str) -> str:
    kind = str(kind or "").strip().lower()
    if kind not in KINDS:
        raise Invalid(f"未知资产类型: {kind}", allowed=list(KINDS))
    return kind


def _check_tier(tier: str) -> str:
    tier = str(tier or "").strip().lower()
    if tier not in TIERS:
        raise Invalid(f"未知资产分级: {tier}", allowed=list(TIERS))
    return tier


def _check_policy(policy: str) -> str:
    policy = str(policy or "").strip().lower()
    if policy not in POLICIES:
        raise Invalid(f"未知 schema 策略: {policy}", allowed=list(POLICIES))
    return policy


# ---------------------------------------------------------------------------
# 视图
# ---------------------------------------------------------------------------


def column_view(row: dict | sqlite3.Row) -> dict:
    sens = int(row["sensitivity"])
    return {
        "name": row["name"],
        "ordinal": int(row["ordinal"]),
        "type": row["type"],
        "nullable": bool(row["nullable"]),
        "default": row["default_value"],
        "description": row["description"],
        "sensitivity": sens,
        "sensitivity_label": SENSITIVITY_LABELS.get(sens, "unknown"),
        "tags": json.loads(row["tags"]),
    }


def asset_view(row: sqlite3.Row | dict) -> dict:
    return {
        "id": row["id"],
        "namespace": row["namespace"],
        "kind": row["kind"],
        "domain": row["domain"],
        "owner": row["owner"],
        "steward": row["steward"],
        "description": row["description"],
        "tier": row["tier"],
        "lifecycle": row["lifecycle"],
        "policy": row["policy"],
        "schema_version": int(row["schema_version"]),
        "tags": json.loads(row["tags"]),
        "source": row["source"],
        "external_id": row["external_id"],
        "revision": int(row["revision"]),
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _asset_row(db: Database, asset_id: str) -> sqlite3.Row:
    row = db.one("SELECT * FROM assets WHERE id=?", (asset_id,))
    if row is None:
        raise NotFound("资产不存在", asset_id=asset_id)
    return row


def load_columns(db: Database, asset_id: str) -> list[dict]:
    rows = db.query(
        "SELECT name, ordinal, type, nullable, default_value, description, sensitivity, tags "
        "FROM columns WHERE asset_id=? ORDER BY ordinal, name",
        (asset_id,),
    )
    out = []
    for row in rows:
        out.append(
            {
                "name": row["name"],
                "ordinal": int(row["ordinal"]),
                "type": row["type"],
                "nullable": bool(row["nullable"]),
                "default": row["default_value"],
                "description": row["description"],
                "sensitivity": int(row["sensitivity"]),
                "tags": json.loads(row["tags"]),
            }
        )
    return out


def get_asset(db: Database, asset_id: str, include: tuple[str, ...] = ()) -> dict:
    row = _asset_row(db, asset_id)
    view = asset_view(row)
    view["columns"] = load_columns(db, asset_id)
    view["column_count"] = len(view["columns"])
    view["max_sensitivity"] = max((c["sensitivity"] for c in view["columns"]), default=0)
    view["open_suggestions"] = int(
        db.scalar(
            "SELECT COUNT(*) FROM classification_suggestions WHERE asset_id=? AND status='open'",
            (asset_id,),
            default=0,
        )
    )
    pending = db.one(
        "SELECT id, created_at, proposer, note FROM schema_changes "
        "WHERE asset_id=? AND status='pending_approval'",
        (asset_id,),
    )
    view["pending_change"] = (
        {"id": pending["id"], "proposer": pending["proposer"], "created_at": pending["created_at"], "note": pending["note"]}
        if pending
        else None
    )
    if "lineage" in include:
        incoming = int(db.scalar("SELECT COUNT(*) FROM lineage_edges WHERE dst_asset=?", (asset_id,), default=0))
        outgoing = int(db.scalar("SELECT COUNT(*) FROM lineage_edges WHERE src_asset=?", (asset_id,), default=0))
        view["lineage"] = {"incoming": incoming, "outgoing": outgoing}
    return view


def list_assets(
    db: Database,
    *,
    kind: str | None = None,
    domain: str | None = None,
    lifecycle: str | None = None,
    tier: str | None = None,
    owner: str | None = None,
    tag: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    where = ["1=1"]
    params: list[Any] = []
    if kind:
        where.append("kind = ?")
        params.append(kind.lower())
    if domain:
        where.append("domain = ?")
        params.append(domain.lower())
    if lifecycle:
        where.append("lifecycle = ?")
        params.append(lifecycle.lower())
    if tier:
        where.append("tier = ?")
        params.append(tier.lower())
    if owner:
        where.append("owner = ?")
        params.append(owner)
    if tag:
        where.append("EXISTS (SELECT 1 FROM json_each(assets.tags) WHERE value = ?)")
        params.append(tag.lower())
    clause = " AND ".join(where)
    total = int(db.scalar(f"SELECT COUNT(*) FROM assets WHERE {clause}", params, default=0))
    rows = db.query(
        f"SELECT * FROM assets WHERE {clause} ORDER BY namespace LIMIT ? OFFSET ?",
        params + [limit, offset],
    )
    items = []
    for row in rows:
        item = asset_view(row)
        agg = db.one(
            "SELECT COUNT(*) AS n, COALESCE(MAX(sensitivity),0) AS m FROM columns WHERE asset_id=?",
            (row["id"],),
        )
        item["column_count"] = int(agg["n"])
        item["max_sensitivity"] = int(agg["m"])
        items.append(item)
    return {"items": items, "total": total, "limit": limit, "offset": offset}


# ---------------------------------------------------------------------------
# 创建 / 更新
# ---------------------------------------------------------------------------


def create_asset(db: Database, now: float, actor: str, payload: dict[str, Any]) -> dict:
    namespace = _norm_namespace(payload.get("namespace"))
    kind = _check_kind(payload.get("kind", "table"))
    tier = _check_tier(payload.get("tier", "medium"))
    policy = _check_policy(payload.get("policy", "backward"))
    lifecycle = str(payload.get("lifecycle", "active")).strip().lower()
    if lifecycle not in ("proposed", "active"):
        raise Invalid("新建资产的生命周期只能是 proposed 或 active")
    domain = _norm_text(payload.get("domain"), "domain").lower()
    owner = _norm_text(payload.get("owner"), "owner")
    steward = _norm_text(payload.get("steward"), "steward")
    description = _norm_text(payload.get("description"), "description", 4000)
    tags = _norm_tags(payload.get("tags"))
    source = _norm_text(payload.get("source"), "source")
    external_id = _norm_text(payload.get("external_id"), "external_id")
    columns = normalize_schema(payload.get("columns"))

    aid = new_asset_id()
    fp = fingerprint(columns) if columns else ""
    try:
        with db.write() as conn:
            dup = conn.execute("SELECT id FROM assets WHERE namespace=?", (namespace,)).fetchone()
            if dup is not None:
                raise Conflict("资产 namespace 已存在", namespace=namespace, asset_id=dup["id"])
            if external_id:
                dup2 = conn.execute(
                    "SELECT id FROM assets WHERE source=? AND external_id=?", (source, external_id)
                ).fetchone()
                if dup2 is not None:
                    raise Conflict(
                        "同一来源的 external_id 已绑定其它资产",
                        source=source,
                        external_id=external_id,
                        asset_id=dup2["id"],
                    )
            conn.execute(
                "INSERT INTO assets(id, namespace, kind, domain, owner, steward, description, tier, "
                "lifecycle, policy, schema_version, tags, source, external_id, revision, created_by, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?)",
                (
                    aid, namespace, kind, domain, owner, steward, description, tier, lifecycle, policy,
                    len(columns) > 0 and 1 or 0, json.dumps(tags, ensure_ascii=False), source,
                    external_id, actor, float(now), float(now),
                ),
            )
            if columns:
                _write_columns(conn, aid, columns)
                conn.execute(
                    "INSERT INTO schema_versions(asset_id, version, fingerprint, columns_json, summary_json, "
                    "created_by, created_at, note) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        aid, 1, fp,
                        json.dumps(columns, ensure_ascii=False),
                        json.dumps(summarize(columns, []), ensure_ascii=False),
                        actor, float(now), "initial schema",
                    ),
                )
            touch_revision(conn)
            security.append_audit(
                db, now, actor, "asset.created", "asset", aid,
                {"namespace": namespace, "kind": kind, "tier": tier, "columns": len(columns)},
            )
            record_event(
                db, now, "asset.created", aid,
                {
                    "asset_id": aid,
                    "namespace": namespace,
                    "kind": kind,
                    "domain": domain,
                    "lifecycle": lifecycle,
                    "schema_version": len(columns) > 0 and 1 or 0,
                },
            )
            if columns:
                security.append_audit(
                    db, now, actor, "schema.applied", "asset", aid,
                    {"version": 1, "reason": "initial", "columns": len(columns)},
                )
                record_event(
                    db, now, "schema.applied", aid,
                    {
                        "asset_id": aid,
                        "namespace": namespace,
                        "version": 1,
                        "backward_ok": True,
                        "forward_ok": True,
                        "changes": 0,
                        "column_count": len(columns),
                    },
                )
    except sqlite3.IntegrityError as exc:
        raise Conflict("资产冲突（namespace 或外部标识重复）", detail=str(exc)[:200]) from exc
    return get_asset(db, aid, include=("lineage",))


def update_asset(
    db: Database,
    now: float,
    actor: str,
    asset_id: str,
    patch: dict[str, Any],
    expected_revision: int | None = None,
) -> dict:
    row = _asset_row(db, asset_id)
    current = asset_view(row)
    if expected_revision is not None and int(expected_revision) != current["revision"]:
        raise Conflict(
            "资产已被其它写入修改（revision 不匹配）",
            current_revision=current["revision"],
            expected_revision=int(expected_revision),
        )

    updates: dict[str, Any] = {}
    changes: dict[str, dict] = {}
    if "description" in patch and patch["description"] is not None:
        value = _norm_text(patch["description"], "description", 4000)
        if value != current["description"]:
            updates["description"] = value
            changes["description"] = {"old": current["description"], "new": value}
    if "owner" in patch and patch["owner"] is not None:
        value = _norm_text(patch["owner"], "owner")
        if value != current["owner"]:
            updates["owner"] = value
            changes["owner"] = {"old": current["owner"], "new": value}
    if "steward" in patch and patch["steward"] is not None:
        value = _norm_text(patch["steward"], "steward")
        if value != current["steward"]:
            updates["steward"] = value
            changes["steward"] = {"old": current["steward"], "new": value}
    if "domain" in patch and patch["domain"] is not None:
        value = _norm_text(patch["domain"], "domain").lower()
        if value != current["domain"]:
            updates["domain"] = value
            changes["domain"] = {"old": current["domain"], "new": value}
    if "tier" in patch and patch["tier"] is not None:
        value = _check_tier(patch["tier"])
        if value != current["tier"]:
            updates["tier"] = value
            changes["tier"] = {"old": current["tier"], "new": value}
    if "policy" in patch and patch["policy"] is not None:
        value = _check_policy(patch["policy"])
        if value != current["policy"]:
            updates["policy"] = value
            changes["policy"] = {"old": current["policy"], "new": value}
    if "tags" in patch and patch["tags"] is not None:
        value = _norm_tags(patch["tags"])
        if value != current["tags"]:
            updates["tags"] = json.dumps(value, ensure_ascii=False)
            changes["tags"] = {"old": current["tags"], "new": value}
    lifecycle_changed = False
    if "lifecycle" in patch and patch["lifecycle"] is not None:
        target = str(patch["lifecycle"]).strip().lower()
        if target not in LIFECYCLES:
            raise Invalid(f"未知生命周期状态: {target}", allowed=list(LIFECYCLES))
        if target != current["lifecycle"]:
            allowed = TRANSITIONS.get(current["lifecycle"], ())
            if target not in allowed:
                raise Invalid(
                    f"非法生命周期迁移: {current['lifecycle']} → {target}",
                    allowed=list(allowed),
                )
            updates["lifecycle"] = target
            changes["lifecycle"] = {"old": current["lifecycle"], "new": target}
            lifecycle_changed = True

    if not updates:
        view = get_asset(db, asset_id)
        view["changed"] = False
        return view

    updates["revision"] = current["revision"] + 1
    updates["updated_at"] = float(now)
    set_clause = ", ".join(f"{key}=?" for key in updates)
    with db.write() as conn:
        cur = conn.execute(
            f"UPDATE assets SET {set_clause} WHERE id=? AND revision=?",
            list(updates.values()) + [asset_id, current["revision"]],
        )
        if cur.rowcount == 0:
            raise Conflict("资产已被其它写入修改（并发更新）", asset_id=asset_id)
        touch_revision(conn)
        security.append_audit(db, now, actor, "asset.updated", "asset", asset_id, {"changes": changes})
        record_event(
            db, now, "asset.updated", asset_id,
            {"asset_id": asset_id, "namespace": current["namespace"], "changes": changes},
        )
        if lifecycle_changed:
            security.append_audit(
                db, now, actor, "asset.lifecycle_changed", "asset", asset_id,
                {"from": current["lifecycle"], "to": updates["lifecycle"]},
            )
            record_event(
                db, now, "asset.lifecycle_changed", asset_id,
                {
                    "asset_id": asset_id,
                    "namespace": current["namespace"],
                    "from": current["lifecycle"],
                    "to": updates["lifecycle"],
                },
            )
    view = get_asset(db, asset_id)
    view["changed"] = True
    return view


# ---------------------------------------------------------------------------
# Schema 写入与变更单
# ---------------------------------------------------------------------------


def _write_columns(conn: sqlite3.Connection, aid: str, columns: list[dict]) -> None:
    conn.execute("DELETE FROM columns WHERE asset_id=?", (aid,))
    for ordinal, col in enumerate(columns):
        conn.execute(
            "INSERT INTO columns(asset_id, name, ordinal, type, nullable, default_value, description, "
            "sensitivity, tags) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                aid, col["name"], ordinal, col["type"], 1 if col["nullable"] else 0,
                col.get("default"), col.get("description", ""), int(col.get("sensitivity", 0)),
                json.dumps(col.get("tags", []), ensure_ascii=False),
            ),
        )


def change_view(row: sqlite3.Row | dict, asset_name: str | None = None) -> dict:
    view = {
        "id": row["id"],
        "asset_id": row["asset_id"],
        "proposer": row["proposer"],
        "base_version": int(row["base_version"]),
        "proposed_version": int(row["proposed_version"]),
        "fingerprint": row["fingerprint"],
        "diff": json.loads(row["diff_json"]),
        "violations": json.loads(row["violations_json"]),
        "impact": json.loads(row["impact_json"]),
        "backward_ok": bool(row["backward_ok"]),
        "forward_ok": bool(row["forward_ok"]),
        "policy": row["policy"],
        "status": row["status"],
        "note": row["note"],
        "decided_by": row["decided_by"],
        "decided_at": row["decided_at"],
        "decision_comment": row["decision_comment"],
        "applied_version": row["applied_version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if asset_name is not None:
        view["asset_name"] = asset_name
    return view


def _columns_snapshot(columns: list[dict]) -> list[dict]:
    """快照只保留可序列化字段（去掉内部字段）。"""
    return [
        {
            "name": col["name"],
            "ordinal": index,
            "type": col["type"],
            "nullable": bool(col["nullable"]),
            "default": col.get("default"),
            "description": col.get("description", ""),
            "sensitivity": int(col.get("sensitivity", 0)),
            "tags": list(col.get("tags", [])),
        }
        for index, col in enumerate(columns)
    ]


def _apply_schema_locked(
    db: Database,
    now: float,
    actor: str,
    asset_row: sqlite3.Row,
    columns: list[dict],
    version: int,
    diff: list[dict],
    backward_ok: bool,
    forward_ok: bool,
    *,
    note: str,
    reason: str,
    extra_audits: list[tuple[str, str, dict]] | None = None,
    extra_events: list[tuple[str, dict]] | None = None,
    exclude_change_id: str | None = None,
) -> int:
    aid = asset_row["id"]
    namespace = asset_row["namespace"]
    fp = fingerprint(columns)
    with db.write() as conn:
        cur = conn.execute(
            "UPDATE assets SET schema_version=?, revision=revision+1, updated_at=? "
            "WHERE id=? AND schema_version=?",
            (int(version), float(now), aid, int(asset_row["schema_version"])),
        )
        if cur.rowcount == 0:
            raise Conflict("资产 schema 版本已被并发修改", asset_id=aid)
        _write_columns(conn, aid, columns)
        snapshot = _columns_snapshot(columns)
        conn.execute(
            "INSERT INTO schema_versions(asset_id, version, fingerprint, columns_json, summary_json, "
            "created_by, created_at, note) VALUES (?,?,?,?,?,?,?,?)",
            (
                aid, int(version), fp, json.dumps(snapshot, ensure_ascii=False),
                json.dumps(summarize(columns, diff), ensure_ascii=False), actor, float(now), note[:500],
            ),
        )
        stale_rows = conn.execute(
            "SELECT id, proposer FROM schema_changes WHERE asset_id=? AND status='pending_approval' "
            "AND id != ?",
            (aid, exclude_change_id or ""),
        ).fetchall()
        if stale_rows:
            conn.execute(
                "UPDATE schema_changes SET status='stale', updated_at=? WHERE asset_id=? "
                "AND status='pending_approval' AND id != ?",
                (float(now), aid, exclude_change_id or ""),
            )
        touch_revision(conn)

        for action, obj_type, detail in extra_audits or []:
            security.append_audit(db, now, actor, action, obj_type, aid, detail)
        security.append_audit(
            db, now, actor, "schema.applied", "asset", aid,
            {
                "version": int(version),
                "reason": reason,
                "backward_ok": backward_ok,
                "forward_ok": forward_ok,
                "column_count": len(columns),
                "changes": len(diff),
            },
        )
        for event_type, extra in extra_events or []:
            record_event(
                db, now, event_type, aid,
                {
                    "asset_id": aid,
                    "namespace": namespace,
                    "backward_ok": backward_ok,
                    "forward_ok": forward_ok,
                    **extra,
                },
            )
        record_event(
            db, now, "schema.applied", aid,
            {
                "asset_id": aid,
                "namespace": namespace,
                "version": int(version),
                "reason": reason,
                "backward_ok": backward_ok,
                "forward_ok": forward_ok,
                "changes": len(diff),
                "column_count": len(columns),
            },
        )
        for stale in stale_rows:
            security.append_audit(
                db, now, actor, "schema.change_stale", "change", stale["id"],
                {"asset_id": aid, "reason": "asset schema advanced"},
            )
            record_event(
                db, now, "schema.change_stale", aid,
                {"change_id": stale["id"], "asset_id": aid, "reason": "asset schema advanced"},
            )
    return int(version)


def _find_pending(db: Database, aid: str) -> sqlite3.Row | None:
    return db.one(
        "SELECT * FROM schema_changes WHERE asset_id=? AND status='pending_approval'", (aid,)
    )


def put_schema(
    db: Database,
    now: float,
    actor: str,
    asset_id: str,
    raw_columns: Any,
    *,
    note: str = "",
    expected_version: int | None = None,
) -> dict:
    row = _asset_row(db, asset_id)
    current_version = int(row["schema_version"])
    if expected_version is not None and int(expected_version) != current_version:
        raise Conflict(
            "资产 schema 版本已变化（expected_version 不匹配）",
            current_version=current_version,
            expected_version=int(expected_version),
        )
    new_columns = normalize_schema(raw_columns)
    if not new_columns:
        raise Invalid("schema 至少需要一列")
    note = str(note or "").strip()[:500]

    # 首次建 schema：直接 v1，不做兼容性判定
    if current_version == 0:
        old_row = dict(row)
        old_row["schema_version"] = 0
        version = _apply_schema_locked(
            db, now, actor, row, new_columns, 1, [], True, True,
            note=note, reason="initial",
        )
        asset = get_asset(db, asset_id, include=("lineage",))
        return {
            "applied": True,
            "asset_id": asset_id,
            "version": version,
            "previous_version": 0,
            "diff": [],
            "violations": [],
            "backward_ok": True,
            "forward_ok": True,
            "policy": row["policy"],
            "pending_change": None,
            "unchanged": False,
            "annotations_updated": [],
            "asset": asset,
        }

    old_columns = load_columns(db, asset_id)
    evaluation = evaluate_schema(old_columns, new_columns, row["policy"])
    diff = evaluation["diff"]
    base = {
        "asset_id": asset_id,
        "policy": evaluation["policy"],
        "diff": diff,
        "violations": evaluation["violations"],
        "backward_ok": evaluation["backward_ok"],
        "forward_ok": evaluation["forward_ok"],
        "previous_version": current_version,
    }

    # 结构不变：注解原地更新，不产生新版本
    if evaluation["unchanged"]:
        ann = annotation_changes(old_columns, new_columns)
        if ann:
            new_map = {col["name"]: col for col in new_columns}
            with db.write() as conn:
                for change in ann:
                    col = new_map[change["column"]]
                    conn.execute(
                        "UPDATE columns SET description=?, sensitivity=?, tags=? "
                        "WHERE asset_id=? AND name=?",
                        (
                            col.get("description", ""), int(col.get("sensitivity", 0)),
                            json.dumps(col.get("tags", []), ensure_ascii=False),
                            asset_id, col["name"],
                        ),
                    )
                # 允许调整列顺序
                for index, col in enumerate(new_columns):
                    conn.execute(
                        "UPDATE columns SET ordinal=? WHERE asset_id=? AND name=?",
                        (index, asset_id, col["name"]),
                    )
                conn.execute(
                    "UPDATE assets SET revision=revision+1, updated_at=? WHERE id=?",
                    (float(now), asset_id),
                )
                touch_revision(conn)
                security.append_audit(
                    db, now, actor, "schema.annotations_updated", "asset", asset_id, {"changes": ann}
                )
                record_event(
                    db, now, "asset.updated", asset_id,
                    {
                        "asset_id": asset_id,
                        "namespace": row["namespace"],
                        "changes": {"annotations": ann},
                    },
                )
        asset = get_asset(db, asset_id, include=("lineage",))
        return {
            **base,
            "applied": True,
            "version": current_version,
            "pending_change": None,
            "unchanged": not ann,
            "annotations_updated": ann,
            "asset": asset,
        }

    # 兼容：直接应用新版本
    if evaluation["required_ok"]:
        version = _apply_schema_locked(
            db, now, actor, row, new_columns, current_version + 1, diff,
            evaluation["backward_ok"], evaluation["forward_ok"], note=note, reason="compatible",
        )
        asset = get_asset(db, asset_id, include=("lineage",))
        return {
            **base,
            "applied": True,
            "version": version,
            "pending_change": None,
            "unchanged": False,
            "annotations_updated": [],
            "asset": asset,
        }

    # 不兼容：生成待审批变更单（先查同一指纹的重复提交）
    fp = fingerprint(new_columns)
    pending = _find_pending(db, asset_id)
    if pending is not None:
        if pending["fingerprint"] == fp:
            return {
                **base,
                "applied": False,
                "version": current_version,
                "duplicate": True,
                "pending_change": change_view(pending, row["namespace"]),
                "unchanged": False,
                "annotations_updated": [],
            }
        raise Conflict(
            "该资产已有另一条待审批的不兼容变更",
            pending_change_id=pending["id"],
        )

    breaking_cols: list[str] = []
    for change in diff:
        if change["backward_ok"] and change["forward_ok"]:
            continue
        if change["kind"] == "RENAMED":
            breaking_cols.append(change["old"])
        elif change["kind"] in ("DROPPED", "TYPE_CHANGED", "NULLABILITY_TIGHTENED", "ADDED"):
            breaking_cols.append(change["column"])
    breaking_cols = sorted(set(c for c in breaking_cols if c))
    impact = lineage.impact_for_columns(db, asset_id, breaking_cols) if breaking_cols else {
        "columns": {}, "impacted_assets": [], "total_assets": 0, "restricted_columns": [],
        "critical_assets": [], "truncated": False,
    }
    cid = new_change_id()
    snapshot = _columns_snapshot(new_columns)
    try:
        with db.write() as conn:
            conn.execute(
                "INSERT INTO schema_changes(id, asset_id, proposer, base_version, proposed_version, "
                "fingerprint, columns_json, diff_json, violations_json, impact_json, backward_ok, "
                "forward_ok, policy, status, note, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'pending_approval',?,?,?)",
                (
                    cid, asset_id, actor, current_version, current_version + 1, fp,
                    json.dumps(snapshot, ensure_ascii=False),
                    json.dumps(diff, ensure_ascii=False),
                    json.dumps(evaluation["violations"], ensure_ascii=False),
                    json.dumps(impact, ensure_ascii=False),
                    1 if evaluation["backward_ok"] else 0,
                    1 if evaluation["forward_ok"] else 0,
                    row["policy"], note, float(now), float(now),
                ),
            )
            touch_revision(conn)
            security.append_audit(
                db, now, actor, "schema.change_proposed", "change", cid,
                {
                    "asset_id": asset_id,
                    "base_version": current_version,
                    "violations": [v["kind"] + ":" + v["column"] for v in evaluation["violations"]],
                    "impacted_assets": impact["total_assets"],
                },
            )
            record_event(
                db, now, "schema.change_proposed", asset_id,
                {
                    "change_id": cid,
                    "asset_id": asset_id,
                    "namespace": row["namespace"],
                    "base_version": current_version,
                    "proposed_version": current_version + 1,
                    "violations": evaluation["violations"],
                    "impacted_assets": impact["total_assets"],
                    "impacted_critical_assets": len(impact["critical_assets"]),
                },
            )
    except sqlite3.IntegrityError as exc:
        raise Conflict("该资产已有另一条待审批的不兼容变更", detail=str(exc)[:200]) from exc
    change_row = db.one("SELECT * FROM schema_changes WHERE id=?", (cid,))
    return {
        **base,
        "applied": False,
        "version": current_version,
        "duplicate": False,
        "pending_change": change_view(change_row, row["namespace"]),
        "unchanged": False,
        "annotations_updated": [],
    }


def list_changes(
    db: Database, *, status: str | None = None, asset_id: str | None = None, limit: int = 50
) -> list[dict]:
    limit = max(1, min(int(limit), 200))
    sql = (
        "SELECT c.*, a.namespace AS asset_name FROM schema_changes c "
        "LEFT JOIN assets a ON a.id = c.asset_id WHERE 1=1"
    )
    params: list[Any] = []
    if status:
        sql += " AND c.status = ?"
        params.append(status)
    if asset_id:
        sql += " AND c.asset_id = ?"
        params.append(asset_id)
    sql += " ORDER BY c.created_at DESC, c.id DESC LIMIT ?"
    params.append(limit)
    return [change_view(row, row["asset_name"]) for row in db.query(sql, params)]


def get_change(db: Database, change_id: str) -> dict:
    row = db.one(
        "SELECT c.*, a.namespace AS asset_name FROM schema_changes c "
        "LEFT JOIN assets a ON a.id = c.asset_id WHERE c.id=?",
        (change_id,),
    )
    if row is None:
        raise NotFound("变更单不存在", change_id=change_id)
    return change_view(row, row["asset_name"])


def approve_change(db: Database, now: float, actor: str, change_id: str, comment: str = "") -> dict:
    row = db.one("SELECT * FROM schema_changes WHERE id=?", (change_id,))
    if row is None:
        raise NotFound("变更单不存在", change_id=change_id)
    if row["status"] != "pending_approval":
        raise Conflict(
            f"变更单当前状态为 {row['status']}，不能审批", change_id=change_id, status=row["status"]
        )
    if row["proposer"] == actor:
        raise Forbidden("职责分离：变更申请人不能审批自己的变更", change_id=change_id)
    asset_row = _asset_row(db, row["asset_id"])
    comment = str(comment or "").strip()[:500]

    if int(asset_row["schema_version"]) != int(row["base_version"]):
        # 先把过期的变更单标成 stale 并提交，再抛出冲突
        with db.write() as conn:
            conn.execute(
                "UPDATE schema_changes SET status='stale', updated_at=? "
                "WHERE id=? AND status='pending_approval'",
                (float(now), change_id),
            )
            touch_revision(conn)
            security.append_audit(
                db, now, actor, "schema.change_stale", "change", change_id,
                {"asset_id": row["asset_id"], "reason": "base version advanced"},
            )
            record_event(
                db, now, "schema.change_stale", row["asset_id"],
                {
                    "change_id": change_id,
                    "asset_id": row["asset_id"],
                    "namespace": asset_row["namespace"],
                    "reason": "base version advanced",
                    "base_version": int(row["base_version"]),
                    "current_version": int(asset_row["schema_version"]),
                },
            )
        raise Conflict(
            "变更单基于旧版本 schema（base_version 已过期），已标记为 stale",
            change_id=change_id,
            base_version=int(row["base_version"]),
            current_version=int(asset_row["schema_version"]),
        )

    columns = json.loads(row["columns_json"])
    diff = json.loads(row["diff_json"])
    with db.write() as conn:
        cur = conn.execute(
            "UPDATE schema_changes SET status='approved', decided_by=?, decided_at=?, "
            "decision_comment=?, updated_at=? WHERE id=? AND status='pending_approval'",
            (actor, float(now), comment, float(now), change_id),
        )
        if cur.rowcount == 0:
            raise Conflict("变更单已被并发处理", change_id=change_id)
        _apply_schema_locked(
            db, now, actor, asset_row, columns, int(row["proposed_version"]), diff,
            bool(row["backward_ok"]), bool(row["forward_ok"]),
            note=row["note"], reason="change_approved",
            extra_audits=[
                (
                    "schema.change_approved", "change",
                    {"asset_id": row["asset_id"], "proposer": row["proposer"], "comment": comment},
                )
            ],
            extra_events=[
                (
                    "schema.change_approved",
                    {"change_id": change_id, "proposer": row["proposer"], "comment": comment},
                )
            ],
            exclude_change_id=change_id,
        )
        conn.execute(
            "UPDATE schema_changes SET applied_version=? WHERE id=?",
            (int(row["proposed_version"]), change_id),
        )
    asset = get_asset(db, row["asset_id"], include=("lineage",))
    return {"change": get_change(db, change_id), "asset": asset}


def reject_change(db: Database, now: float, actor: str, change_id: str, comment: str = "") -> dict:
    row = db.one("SELECT * FROM schema_changes WHERE id=?", (change_id,))
    if row is None:
        raise NotFound("变更单不存在", change_id=change_id)
    comment = str(comment or "").strip()[:500]
    with db.write() as conn:
        cur = conn.execute(
            "UPDATE schema_changes SET status='rejected', decided_by=?, decided_at=?, "
            "decision_comment=?, updated_at=? WHERE id=? AND status='pending_approval'",
            (actor, float(now), comment, float(now), change_id),
        )
        if cur.rowcount == 0:
            raise Conflict(
                f"变更单当前状态为 {row['status']}，不能驳回", change_id=change_id, status=row["status"]
            )
        touch_revision(conn)
        security.append_audit(
            db, now, actor, "schema.change_rejected", "change", change_id,
            {"asset_id": row["asset_id"], "comment": comment},
        )
        asset_row = _asset_row(db, row["asset_id"])
        record_event(
            db, now, "schema.change_rejected", row["asset_id"],
            {
                "change_id": change_id,
                "asset_id": row["asset_id"],
                "namespace": asset_row["namespace"],
                "proposer": row["proposer"],
                "comment": comment,
            },
        )
    return {"change": get_change(db, change_id)}


# ---------------------------------------------------------------------------
# Schema 版本历史
# ---------------------------------------------------------------------------


def list_versions(db: Database, asset_id: str) -> list[dict]:
    _asset_row(db, asset_id)
    rows = db.query(
        "SELECT asset_id, version, fingerprint, summary_json, created_by, created_at, note "
        "FROM schema_versions WHERE asset_id=? ORDER BY version DESC",
        (asset_id,),
    )
    out = []
    for row in rows:
        out.append(
            {
                "asset_id": row["asset_id"],
                "version": int(row["version"]),
                "fingerprint": row["fingerprint"],
                "summary": json.loads(row["summary_json"]),
                "created_by": row["created_by"],
                "created_at": row["created_at"],
                "note": row["note"],
            }
        )
    return out


def get_version(db: Database, asset_id: str, version: int) -> dict:
    _asset_row(db, asset_id)
    row = db.one(
        "SELECT asset_id, version, fingerprint, columns_json, summary_json, created_by, created_at, note "
        "FROM schema_versions WHERE asset_id=? AND version=?",
        (asset_id, int(version)),
    )
    if row is None:
        raise NotFound("schema 版本不存在", asset_id=asset_id, version=version)
    return {
        "asset_id": row["asset_id"],
        "version": int(row["version"]),
        "fingerprint": row["fingerprint"],
        "columns": json.loads(row["columns_json"]),
        "summary": json.loads(row["summary_json"]),
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "note": row["note"],
    }


def diff_versions(db: Database, asset_id: str, from_version: int, to_version: int) -> dict:
    old = get_version(db, asset_id, from_version)
    new = get_version(db, asset_id, to_version)
    diff = diff_schemas(old["columns"], new["columns"])
    return {
        "asset_id": asset_id,
        "from_version": int(from_version),
        "to_version": int(to_version),
        "diff": diff,
        "backward_ok": all(c["backward_ok"] for c in diff),
        "forward_ok": all(c["forward_ok"] for c in diff),
        "full_ok": all(c["backward_ok"] and c["forward_ok"] for c in diff),
    }


def next_version_hint(db: Database, asset_id: str) -> int:
    return int(_asset_row(db, asset_id)["schema_version"]) + 1


def clock_now(clock: Clock) -> float:  # pragma: no cover - 小工具
    return clock.now()
