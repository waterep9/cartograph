"""Webhook 订阅、HMAC 签名、投递队列（租约 / 退避 / 死信 / 重放）。

投递 worker 的核心不变量：

* **租约 fencing**：投递完成/失败时条件更新要求 `state='leased' AND lease_owner=自己`，
  租约被回收后旧 worker 的迟到回执不会污染新持有者的状态；
* **重试预算在领取时扣减**：attempts 在 claim 时 +1，worker 崩溃也算一次尝试，
  配合 `reclaim_expired` 不会出现"崩溃 → 重领 → 无限重试"；
* **签名带时间戳**：`X-Cartograph-Signature: t=<unix>,v1=<hex>`，MAC 覆盖 `t.body`，
  接收方按时间窗防重放（`verify_signature(..., tolerance=300)`）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
from typing import Callable
from urllib.parse import urlparse

from . import ids, security
from .clock import Clock
from .errors import Conflict, Invalid, NotFound

DELIVERY_STATES = ("pending", "leased", "delivered", "dead")
_PATTERN_RE = re.compile(r"^(\*|[a-z][a-z0-9_]*(\.[a-z0-9_*]+)*)$")

Sender = Callable[[str, dict, bytes, float], tuple[int | None, str | None]]


# ---------------------------------------------------------------------------
# URL / 订阅校验
# ---------------------------------------------------------------------------


def validate_url(url: str, allowed_hosts: list[str] | None = None) -> str:
    url = str(url or "").strip()
    if len(url) > 2048:
        raise Invalid("webhook URL 过长")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise Invalid("webhook URL 只允许 http/https")
    if not parsed.hostname:
        raise Invalid("webhook URL 缺少主机名")
    if parsed.username is not None or parsed.password is not None:
        raise Invalid("webhook URL 不允许携带凭据（userinfo）")
    if allowed_hosts:
        host = parsed.hostname.lower()
        ok = False
        for entry in allowed_hosts:
            entry = entry.strip().lower()
            if not entry:
                continue
            if entry.startswith("."):
                if host.endswith(entry) or host == entry[1:]:
                    ok = True
                    break
            elif host == entry:
                ok = True
                break
        if not ok:
            raise Invalid("webhook 目标主机不在白名单内", host=host, allowed=allowed_hosts)
    return url


def normalize_event_patterns(patterns: list[str]) -> list[str]:
    out: list[str] = []
    for pattern in patterns or []:
        text = str(pattern).strip()
        if not _PATTERN_RE.match(text):
            raise Invalid(f"非法事件模式: {pattern!r}")
        if text not in out:
            out.append(text)
    if not out:
        raise Invalid("events 不能为空（可用 ['*'] 订阅全部）")
    return out


def create_webhook(
    db,
    now: float,
    url: str,
    events: list[str] | None = None,
    secret: str | None = None,
    description: str = "",
    actor: str = "",
    allowed_hosts: list[str] | None = None,
) -> dict:
    url = validate_url(url, allowed_hosts)
    patterns = normalize_event_patterns(events if events is not None else ["*"])
    if secret is not None:
        secret = str(secret)
        if len(secret) < 8:
            raise Invalid("自定义 secret 至少 8 个字符")
    else:
        secret = "whsec_" + ids.token(24)
    wid = ids.webhook_id()
    with db.write() as conn:
        conn.execute(
            "INSERT INTO webhooks(id, url, description, events, secret, enabled, created_by, created_at) "
            "VALUES (?,?,?,?,?,1,?,?)",
            (wid, url, str(description or "")[:500], json.dumps(patterns), secret, actor, float(now)),
        )
    security.append_audit(
        db, now, actor, "webhook.created", "webhook", wid,
        {"url": url, "events": patterns},
    )
    return {
        "id": wid,
        "url": url,
        "description": str(description or ""),
        "events": patterns,
        "enabled": True,
        "secret": secret,
        "created_by": actor,
        "created_at": float(now),
    }


def list_webhooks(db, include_revoked: bool = False) -> list[dict]:
    sql = "SELECT id, url, description, events, enabled, created_by, created_at, revoked_at FROM webhooks"
    if not include_revoked:
        sql += " WHERE revoked_at IS NULL"
    sql += " ORDER BY created_at DESC"
    out = []
    for row in db.query(sql):
        out.append(
            {
                "id": row["id"],
                "url": row["url"],
                "description": row["description"],
                "events": json.loads(row["events"]),
                "enabled": bool(row["enabled"]),
                "created_by": row["created_by"],
                "created_at": row["created_at"],
                "revoked_at": row["revoked_at"],
            }
        )
    return out


def revoke_webhook(db, now: float, webhook_id: str, actor: str = "") -> dict:
    with db.write() as conn:
        cur = conn.execute(
            "UPDATE webhooks SET enabled=0, revoked_at=? WHERE id=? AND revoked_at IS NULL",
            (float(now), webhook_id),
        )
        if cur.rowcount == 0:
            raise NotFound("webhook 不存在或已吊销", webhook_id=webhook_id)
        cancelled = conn.execute(
            "UPDATE deliveries SET state='dead', last_error='webhook revoked', "
            "lease_owner=NULL, lease_until=NULL, updated_at=? "
            "WHERE webhook_id=? AND state IN ('pending','leased')",
            (float(now), webhook_id),
        ).rowcount
    security.append_audit(
        db, now, actor, "webhook.revoked", "webhook", webhook_id, {"cancelled_deliveries": cancelled}
    )
    return {"id": webhook_id, "revoked": True, "cancelled_deliveries": int(cancelled)}


# ---------------------------------------------------------------------------
# 签名
# ---------------------------------------------------------------------------


def sign(secret: str, timestamp: int | float, body: bytes) -> str:
    ts = str(int(timestamp))
    mac = hmac.new(secret.encode("utf-8"), ts.encode("utf-8") + b"." + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def verify_signature(
    secret: str, header: str, body: bytes, now: float | None = None, tolerance: float = 300.0
) -> bool:
    try:
        parts = dict(item.split("=", 1) for item in (header or "").split(","))
        ts = int(parts["t"])
        provided = parts["v1"]
    except (ValueError, KeyError, AttributeError):
        return False
    if now is not None and abs(float(now) - ts) > tolerance:
        return False
    expected = hmac.new(
        secret.encode("utf-8"), str(ts).encode("utf-8") + b"." + body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, provided)


def delivery_headers(secret: str, timestamp: int | float, delivery: dict) -> dict[str, str]:
    body = delivery["payload"].encode("utf-8")
    return {
        "Content-Type": "application/json",
        "User-Agent": "Cartograph-Webhook/1.0",
        "X-Cartograph-Event": delivery["event_type"],
        "X-Cartograph-Event-Id": delivery["event_id"],
        "X-Cartograph-Delivery": delivery["id"],
        "X-Cartograph-Attempt": str(delivery["attempts"]),
        "X-Cartograph-Signature": sign(secret, timestamp, body),
    }


# ---------------------------------------------------------------------------
# 默认 HTTP 发送器
# ---------------------------------------------------------------------------


def http_sender(url: str, headers: dict, body: bytes, timeout: float) -> tuple[int | None, str | None]:
    import httpx

    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            resp = client.post(url, headers=headers, content=body)
        if 200 <= resp.status_code < 300:
            return resp.status_code, None
        return resp.status_code, f"HTTP {resp.status_code}"[:300]
    except Exception as exc:  # 连接拒绝、超时、DNS 失败……
        return None, f"{type(exc).__name__}: {exc}"[:300]


# ---------------------------------------------------------------------------
# 投递队列 / Dispatcher
# ---------------------------------------------------------------------------


class Dispatcher:
    def __init__(
        self,
        db,
        clock: Clock,
        *,
        owner: str | None = None,
        lease_seconds: float = 30.0,
        max_attempts: int = 5,
        backoff_base: float = 2.0,
        backoff_cap: float = 300.0,
        batch_size: int = 10,
        timeout: float = 3.0,
        allowed_hosts: list[str] | None = None,
    ) -> None:
        self.db = db
        self.clock = clock
        self.owner = owner or f"worker-{os.getpid()}-{ids.new_id('w')}"
        self.lease_seconds = float(lease_seconds)
        self.max_attempts = max(1, int(max_attempts))
        self.backoff_base = float(backoff_base)
        self.backoff_cap = float(backoff_cap)
        self.batch_size = max(1, int(batch_size))
        self.timeout = float(timeout)
        self.allowed_hosts = allowed_hosts

    # -- 回收过期租约 ------------------------------------------------------
    def reclaim_expired(self, now: float) -> dict:
        reclaimed = 0
        dead = 0
        with self.db.write() as conn:
            rows = conn.execute(
                "SELECT id, attempts FROM deliveries WHERE state='leased' "
                "AND lease_until IS NOT NULL AND lease_until < ?",
                (float(now),),
            ).fetchall()
            for row in rows:
                if int(row["attempts"]) >= self.max_attempts:
                    conn.execute(
                        "UPDATE deliveries SET state='dead', last_error='lease expired after max attempts', "
                        "lease_owner=NULL, lease_until=NULL, updated_at=? WHERE id=? AND state='leased'",
                        (float(now), row["id"]),
                    )
                    dead += 1
                else:
                    conn.execute(
                        "UPDATE deliveries SET state='pending', available_at=?, lease_owner=NULL, "
                        "lease_until=NULL, last_error='lease expired', updated_at=? "
                        "WHERE id=? AND state='leased'",
                        (float(now), float(now), row["id"]),
                    )
                    reclaimed += 1
        return {"reclaimed": reclaimed, "dead": dead}

    # -- 领取 --------------------------------------------------------------
    def claim(self, now: float, limit: int | None = None) -> list[dict]:
        limit = int(limit or self.batch_size)
        claimed: list[dict] = []
        with self.db.write() as conn:
            rows = conn.execute(
                "SELECT d.id FROM deliveries d JOIN webhooks w ON w.id = d.webhook_id "
                "WHERE d.state='pending' AND d.available_at <= ? "
                "AND w.enabled=1 AND w.revoked_at IS NULL "
                "ORDER BY d.available_at, d.id LIMIT ?",
                (float(now), limit),
            ).fetchall()
            for row in rows:
                did = row["id"]
                cur = conn.execute(
                    "UPDATE deliveries SET state='leased', lease_owner=?, lease_until=?, "
                    "attempts=attempts+1, updated_at=? WHERE id=? AND state='pending'",
                    (self.owner, float(now) + self.lease_seconds, float(now), did),
                )
                if cur.rowcount == 0:
                    continue
                full = conn.execute(
                    "SELECT d.id, d.webhook_id, d.event_id, d.event_type, d.event_seq, d.payload, "
                    "d.state, d.attempts, d.lease_owner, d.lease_until, w.url, w.secret "
                    "FROM deliveries d JOIN webhooks w ON w.id = d.webhook_id WHERE d.id=?",
                    (did,),
                ).fetchone()
                claimed.append(dict(full))
        return claimed

    # -- 投递结果落库 ------------------------------------------------------
    def _finish(self, delivery: dict, now: float, status_code: int | None, error: str | None) -> str:
        did = delivery["id"]
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT state, lease_owner, attempts FROM deliveries WHERE id=?", (did,)
            ).fetchone()
            if row is None or row["state"] != "leased" or row["lease_owner"] != self.owner:
                return "lost"
            attempts = int(row["attempts"])
            if status_code is not None and 200 <= status_code < 300:
                conn.execute(
                    "UPDATE deliveries SET state='delivered', last_status=?, last_error=NULL, "
                    "delivered_at=?, lease_owner=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                    (int(status_code), float(now), float(now), did),
                )
                return "delivered"
            if attempts >= self.max_attempts:
                conn.execute(
                    "UPDATE deliveries SET state='dead', last_status=?, last_error=?, "
                    "lease_owner=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                    (status_code, (error or "delivery failed")[:300], float(now), did),
                )
                return "dead"
            delay = min(self.backoff_cap, self.backoff_base * (2 ** (attempts - 1)))
            conn.execute(
                "UPDATE deliveries SET state='pending', last_status=?, last_error=?, "
                "available_at=?, lease_owner=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                (
                    status_code,
                    (error or "delivery failed")[:300],
                    float(now) + delay,
                    float(now),
                    did,
                ),
            )
            return "retried"

    def deliver(self, delivery: dict, now: float, sender: Sender | None = None) -> str:
        url = delivery["url"]
        if self.allowed_hosts:
            try:
                validate_url(url, self.allowed_hosts)
            except Invalid as exc:
                return self._finish(delivery, now, None, exc.message)
        sender = sender or http_sender
        headers = delivery_headers(delivery["secret"], now, delivery)
        body = delivery["payload"].encode("utf-8")
        try:
            status_code, error = sender(url, headers, body, self.timeout)
        except Exception as exc:  # 注入的 sender 抛错也按失败处理
            status_code, error = None, f"{type(exc).__name__}: {exc}"[:300]
        return self._finish(delivery, now, status_code, error)

    def tick(
        self,
        now: float | None = None,
        sender: Sender | None = None,
        limit: int | None = None,
    ) -> dict:
        now = self.clock.now() if now is None else float(now)
        summary = {"reclaimed": 0, "dead_reclaimed": 0, "claimed": 0, "delivered": 0, "retried": 0, "dead": 0, "lost": 0}
        rec = self.reclaim_expired(now)
        summary["reclaimed"] = rec["reclaimed"]
        summary["dead_reclaimed"] = rec["dead"]
        for delivery in self.claim(now, limit=limit):
            summary["claimed"] += 1
            outcome = self.deliver(delivery, now, sender)
            summary[outcome] = summary.get(outcome, 0) + 1
        return summary

    # -- 重放 --------------------------------------------------------------
    def replay(self, now: float, delivery_id: str, actor: str = "") -> dict:
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT id, state FROM deliveries WHERE id=?", (delivery_id,)
            ).fetchone()
            if row is None:
                raise NotFound("投递记录不存在", delivery_id=delivery_id)
            cur = conn.execute(
                "UPDATE deliveries SET state='pending', attempts=0, available_at=?, "
                "lease_owner=NULL, lease_until=NULL, last_error=NULL, "
                "replay_count=replay_count+1, updated_at=? "
                "WHERE id=? AND state IN ('delivered','dead')",
                (float(now), float(now), delivery_id),
            )
            if cur.rowcount == 0:
                raise Conflict("只有已投递或死信记录可以重放", delivery_id=delivery_id, state=row["state"])
        security.append_audit(db=self.db, now=now, actor=actor, action="delivery.replayed", object_type="delivery", object_id=delivery_id, detail={})
        return self.get(delivery_id)

    def get(self, delivery_id: str) -> dict:
        row = self.db.one(
            "SELECT d.id, d.webhook_id, d.event_id, d.event_type, d.event_seq, d.state, d.attempts, "
            "d.available_at, d.lease_owner, d.lease_until, d.last_status, d.last_error, "
            "d.replay_count, d.created_at, d.updated_at, d.delivered_at, w.url, w.description "
            "FROM deliveries d LEFT JOIN webhooks w ON w.id = d.webhook_id WHERE d.id=?",
            (delivery_id,),
        )
        if row is None:
            raise NotFound("投递记录不存在", delivery_id=delivery_id)
        return dict(row)

    def list(self, webhook_id: str | None = None, state: str | None = None, limit: int = 50) -> list[dict]:
        limit = max(1, min(int(limit), 200))
        sql = (
            "SELECT d.id, d.webhook_id, d.event_id, d.event_type, d.event_seq, d.state, d.attempts, "
            "d.available_at, d.last_status, d.last_error, d.replay_count, d.created_at, "
            "d.updated_at, d.delivered_at, w.url "
            "FROM deliveries d LEFT JOIN webhooks w ON w.id = d.webhook_id WHERE 1=1"
        )
        params: list = []
        if webhook_id:
            sql += " AND d.webhook_id = ?"
            params.append(webhook_id)
        if state:
            sql += " AND d.state = ?"
            params.append(state)
        sql += " ORDER BY d.created_at DESC, d.id LIMIT ?"
        params.append(limit)
        return [dict(row) for row in self.db.query(sql, params)]

    def wait_until_idle(self, timeout: float = 5.0, sender: Sender | None = None) -> dict:
        """测试/CLI 用：推进直到没有可立即处理的任务（不处理未来才到期的退避任务）。"""
        deadline = time.time() + timeout
        total = {"claimed": 0, "delivered": 0, "retried": 0, "dead": 0}
        while time.time() < deadline:
            res = self.tick(sender=sender)
            total["claimed"] += res["claimed"]
            for key in ("delivered", "retried", "dead"):
                total[key] += res[key]
            if res["claimed"] == 0:
                break
        return total


def delivery_stats(db) -> dict[str, int]:
    out = {state: 0 for state in DELIVERY_STATES}
    for row in db.query("SELECT state, COUNT(*) AS n FROM deliveries GROUP BY state"):
        out[str(row["state"])] = int(row["n"])
    return out
