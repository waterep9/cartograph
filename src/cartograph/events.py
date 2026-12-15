"""领域事件与事务性 Outbox。

事件写入与业务变更在**同一个 SQLite 写事务**里提交，并在同事务里按当前启用的
webhook 订阅展开成 `deliveries` 任务行。这样不存在"业务提交了但事件丢了"或
"事件发了但业务回滚了"的窗口 —— 也就是事务性 Outbox，只是 Outbox 与任务队列
共用一张表，投递 worker 直接在任务行上做租约、退避与死信。
"""

from __future__ import annotations

import json
import sqlite3
from fnmatch import fnmatchcase

from . import ids

EVENT_TYPES = (
    "asset.created",
    "asset.updated",
    "asset.lifecycle_changed",
    "schema.applied",
    "schema.change_proposed",
    "schema.change_approved",
    "schema.change_rejected",
    "schema.change_stale",
    "lineage.edge_added",
    "lineage.edge_removed",
    "classification.scanned",
    "classification.accepted",
    "classification.rejected",
    "governance.waiver_created",
    "governance.waiver_revoked",
    "ingest.completed",
)


def canonical(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def matches(event_type: str, pattern: str) -> bool:
    pattern = str(pattern or "").strip()
    if not pattern:
        return False
    if pattern == "*":
        return True
    if any(ch in pattern for ch in "*?["):
        return fnmatchcase(event_type, pattern)
    return event_type == pattern


def record_event(
    db, now: float, event_type: str, asset_id: str = "", data: dict | None = None
) -> dict:
    """写事件并按订阅展开投递任务；必须在调用方写事务内（或独立事务）调用。"""
    eid = ids.event_id()
    envelope = {
        "event_id": eid,
        "type": event_type,
        "asset_id": asset_id,
        "occurred_at": float(now),
        "data": data or {},
    }
    body = canonical(envelope)
    queued = 0
    with db.write() as conn:
        cur = conn.execute(
            "INSERT INTO events(event_id, type, asset_id, payload, created_at) VALUES (?,?,?,?,?)",
            (eid, event_type, asset_id, body, float(now)),
        )
        seq = int(cur.lastrowid)
        hooks = conn.execute(
            "SELECT id, events FROM webhooks WHERE enabled=1 AND revoked_at IS NULL"
        ).fetchall()
        for hook in hooks:
            patterns = json.loads(hook["events"])
            if not any(matches(event_type, pattern) for pattern in patterns):
                continue
            cur2 = conn.execute(
                "INSERT OR IGNORE INTO deliveries("
                "id, webhook_id, event_id, event_type, event_seq, payload, state, attempts, "
                "available_at, created_at, updated_at) VALUES (?,?,?,?,?,?, 'pending', 0, ?, ?, ?)",
                (
                    ids.delivery_id(),
                    hook["id"],
                    eid,
                    event_type,
                    seq,
                    body,
                    float(now),
                    float(now),
                    float(now),
                ),
            )
            queued += 1 if cur2.rowcount else 0
    return {"seq": seq, "event_id": eid, "type": event_type, "deliveries_queued": queued}


def list_events(db, after_seq: int = 0, limit: int = 50, event_type: str | None = None) -> list[dict]:
    limit = max(1, min(int(limit), 200))
    sql = "SELECT seq, event_id, type, asset_id, payload, created_at FROM events WHERE seq > ?"
    params: list = [int(after_seq)]
    if event_type:
        sql += " AND type = ?"
        params.append(event_type)
    sql += " ORDER BY seq DESC LIMIT ?"
    params.append(limit)
    rows = db.query(sql, params)
    out = []
    for row in rows:
        item = {
            "seq": int(row["seq"]),
            "event_id": row["event_id"],
            "type": row["type"],
            "asset_id": row["asset_id"],
            "created_at": row["created_at"],
        }
        try:
            envelope = json.loads(row["payload"])
            item["data"] = envelope.get("data", {})
            item["occurred_at"] = envelope.get("occurred_at")
        except (TypeError, ValueError):
            item["data"] = {}
        out.append(item)
    return out


def count_events(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
