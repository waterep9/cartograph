"""元数据批量摄入（采集器推送接口）。

语义：

* **批次幂等**：`(source, batch_id)` 唯一。同批次同内容重放直接返回首次结果
  （`replayed=True`）；同批次不同内容 → 409；
* **整批原子**：整批在外层写事务内处理，任意一条非法则整批回滚，不留下半截资产；
* **走同一套治理流程**：已有资产的新 schema 复用 `put_schema` —— 兼容直接生效，
  不兼容生成待审批变更单并计算下游影响面，不会因为"是采集器推的"绕过契约门禁。
"""

from __future__ import annotations

import hashlib
import json

from . import catalog, security
from .db import Database, touch_revision
from .errors import Conflict, Invalid
from .events import canonical, record_event

MAX_BATCH_ASSETS = 500


def _payload_hash(payload: dict) -> str:
    return hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()


def ingest_batch(db: Database, now: float, actor: str, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise Invalid("请求体必须是对象")
    source = str(payload.get("source") or "").strip()
    batch_id = str(payload.get("batch_id") or "").strip()
    if not source or len(source) > 100:
        raise Invalid("source 必填且不超过 100 字符")
    if not batch_id or len(batch_id) > 200:
        raise Invalid("batch_id 必填且不超过 200 字符")
    items = payload.get("assets")
    if not isinstance(items, list) or not items:
        raise Invalid("assets 必须是非空数组")
    if len(items) > MAX_BATCH_ASSETS:
        raise Invalid(f"单批资产数超过上限 {MAX_BATCH_ASSETS}")
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise Invalid(f"assets[{index}] 必须是对象")
        if not str(item.get("external_id") or "").strip():
            raise Invalid(f"assets[{index}].external_id 必填")
        if not str(item.get("namespace") or "").strip():
            raise Invalid(f"assets[{index}].namespace 必填")

    body_hash = _payload_hash(payload)
    result: dict | None = None
    replayed = False

    with db.write() as conn:
        existing = conn.execute(
            "SELECT payload_hash, result_json FROM ingest_batches WHERE source=? AND batch_id=?",
            (source, batch_id),
        ).fetchone()
        if existing is not None:
            if existing["payload_hash"] != body_hash:
                raise Conflict(
                    "同一 (source, batch_id) 已用于不同内容", source=source, batch_id=batch_id
                )
            result = json.loads(existing["result_json"])
            replayed = True

        if result is None:
            seen_ext: set[str] = set()
            for item in items:
                ext = str(item["external_id"]).strip()
                if ext in seen_ext:
                    raise Invalid(f"批次内 external_id 重复: {ext}")
                seen_ext.add(ext)

            created = updated = unchanged = schema_applied = changes_proposed = 0
            out_items: list[dict] = []
            for item in items:
                ext = str(item["external_id"]).strip()
                namespace = str(item["namespace"]).strip().lower()
                existing_asset = conn.execute(
                    "SELECT id, namespace FROM assets WHERE source=? AND external_id=?",
                    (source, ext),
                ).fetchone()
                if existing_asset is None:
                    asset_payload = {
                        k: v
                        for k, v in item.items()
                        if k in ("namespace", "kind", "domain", "owner", "steward", "description", "tier", "tags", "policy", "columns")
                    }
                    asset_payload["source"] = source
                    asset_payload["external_id"] = ext
                    asset = catalog.create_asset(db, now, actor, asset_payload)
                    created += 1
                    if asset["schema_version"] > 0:
                        schema_applied += 1
                    out_items.append(
                        {
                            "external_id": ext,
                            "asset_id": asset["id"],
                            "namespace": asset["namespace"],
                            "action": "created",
                            "schema_version": asset["schema_version"],
                            "schema_action": "initial" if asset["schema_version"] > 0 else "none",
                        }
                    )
                    continue

                if existing_asset["namespace"] != namespace:
                    raise Invalid(
                        f"外部标识 {ext} 已绑定资产 {existing_asset['namespace']}，不能改名为 {namespace}",
                        external_id=ext,
                    )
                asset_id = existing_asset["id"]
                patch = {
                    k: item[k]
                    for k in ("description", "owner", "steward", "domain", "tier", "tags", "policy")
                    if k in item
                }
                action = "unchanged"
                res = None
                if patch:
                    res = catalog.update_asset(db, now, actor, asset_id, patch)
                    if res.get("changed"):
                        action = "updated"
                        updated += 1
                    else:
                        unchanged += 1
                else:
                    unchanged += 1

                schema_action = "none"
                schema_version = res["schema_version"] if res is not None else None
                change_id = None
                if "columns" in item and item["columns"] is not None:
                    put = catalog.put_schema(db, now, actor, asset_id, item["columns"], note=f"ingest:{source}:{batch_id}")
                    schema_version = put["version"]
                    if put["applied"] and not put.get("unchanged", False):
                        schema_applied += 1
                        schema_action = "applied"
                    elif put["applied"]:
                        schema_action = "unchanged"
                    else:
                        changes_proposed += 1
                        schema_action = "proposed"
                        change_id = put["pending_change"]["id"]
                if schema_version is None:
                    row = conn.execute("SELECT schema_version FROM assets WHERE id=?", (asset_id,)).fetchone()
                    schema_version = int(row["schema_version"])
                entry = {
                    "external_id": ext,
                    "asset_id": asset_id,
                    "namespace": namespace,
                    "action": action,
                    "schema_version": int(schema_version),
                    "schema_action": schema_action,
                }
                if change_id:
                    entry["change_id"] = change_id
                out_items.append(entry)

            result = {
                "source": source,
                "batch_id": batch_id,
                "batch_sha256": body_hash,
                "count": len(items),
                "created": created,
                "updated": updated,
                "unchanged": unchanged,
                "schema_applied": schema_applied,
                "changes_proposed": changes_proposed,
                "items": out_items,
            }
            conn.execute(
                "INSERT INTO ingest_batches(source, batch_id, payload_hash, result_json, created_at) "
                "VALUES (?,?,?,?,?)",
                (source, batch_id, body_hash, json.dumps(result, ensure_ascii=False), float(now)),
            )
            touch_revision(conn)
            security.append_audit(
                db, now, actor, "ingest.completed", "ingest", f"{source}:{batch_id}",
                {
                    "count": len(items),
                    "created": created,
                    "updated": updated,
                    "schema_applied": schema_applied,
                    "changes_proposed": changes_proposed,
                },
            )
            record_event(
                db, now, "ingest.completed", "",
                {
                    "source": source,
                    "batch_id": batch_id,
                    "count": len(items),
                    "created": created,
                    "updated": updated,
                    "schema_applied": schema_applied,
                    "changes_proposed": changes_proposed,
                },
            )

    assert result is not None
    out = dict(result)
    out["replayed"] = replayed
    return out
