from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from cartograph import catalog, events, security, webhooks
from cartograph.errors import Conflict, Invalid, NotFound
from helpers import c, make_asset


def make_hook(db, clock, url="http://127.0.0.1:9999/hook", events_=None, secret="whsec_test_secret", description="测试订阅", allowed_hosts=None):
    patterns = ["*"] if events_ is None else events_
    return webhooks.create_webhook(
        db, clock.now(), url, events=patterns, secret=secret, description=description, actor="admin", allowed_hosts=allowed_hosts
    )


def ok_sender(url, headers, body, timeout):
    return 200, None


def fail_sender(status=500):
    def sender(url, headers, body, timeout):
        return status, f"HTTP {status}"

    return sender


def boom_sender(url, headers, body, timeout):
    raise RuntimeError("connection refused")


# ---------------------------------------------------------------------------
# 订阅管理
# ---------------------------------------------------------------------------


def test_create_webhook_returns_secret_once(db, clock):
    hook = make_hook(db, clock)
    assert hook["secret"] == "whsec_test_secret"
    assert hook["events"] == ["*"] and hook["enabled"] is True
    listed = webhooks.list_webhooks(db)
    assert len(listed) == 1
    assert "secret" not in listed[0]
    assert listed[0]["id"] == hook["id"]


def test_create_webhook_generates_secret_when_absent(db, clock):
    hook = webhooks.create_webhook(db, clock.now(), "https://example.com/hook", actor="admin")
    assert hook["secret"].startswith("whsec_") and len(hook["secret"]) > 20
    assert hook["events"] == ["*"]


@pytest.mark.parametrize(
    "url",
    ["ftp://example.com/x", "http://", "http://user:pass@example.com/x", "javascript:alert(1)", ""],
)
def test_webhook_url_validation(db, clock, url):
    with pytest.raises(Invalid):
        make_hook(db, clock, url=url)


def test_webhook_host_allowlist(db, clock):
    with pytest.raises(Invalid):
        make_hook(db, clock, url="http://evil.example.com/hook", allowed_hosts=["hooks.corp.internal"])
    ok = make_hook(db, clock, url="https://hooks.corp.internal/x", allowed_hosts=["hooks.corp.internal"])
    assert ok["url"] == "https://hooks.corp.internal/x"
    sub = make_hook(db, clock, url="https://sub.hooks.corp.internal/x", allowed_hosts=[".hooks.corp.internal"])
    assert sub["id"]


def test_webhook_event_pattern_validation(db, clock):
    with pytest.raises(Invalid):
        make_hook(db, clock, events_=[])
    with pytest.raises(Invalid):
        make_hook(db, clock, events_=["Bad Event!"])
    hook = make_hook(db, clock, events_=["schema.*", "asset.created"])
    assert hook["events"] == ["schema.*", "asset.created"]


def test_webhook_custom_secret_length(db, clock):
    with pytest.raises(Invalid):
        make_hook(db, clock, secret="short")


def test_revoke_webhook_cancels_pending_deliveries(db, clock):
    hook = make_hook(db, clock)
    make_asset(db, clock, "ods.a")
    assert len(webhooks.Dispatcher(db, clock).list(state="pending")) >= 2
    res = webhooks.revoke_webhook(db, clock.now(), hook["id"], actor="admin")
    assert res["revoked"] is True and res["cancelled_deliveries"] >= 2
    assert webhooks.list_webhooks(db) == []
    assert len(webhooks.list_webhooks(db, include_revoked=True)) == 1
    assert webhooks.delivery_stats(db)["dead"] >= 2
    with pytest.raises(NotFound):
        webhooks.revoke_webhook(db, clock.now(), hook["id"])


# ---------------------------------------------------------------------------
# 事件与事务性 Outbox
# ---------------------------------------------------------------------------


def test_event_fanout_matches_subscriptions(db, clock):
    any_hook = make_hook(db, clock, secret="whsec_secret_one")
    schema_hook = make_hook(db, clock, events_=["schema.*"], secret="whsec_secret_two")
    asset_hook = make_hook(db, clock, events_=["asset.updated"], secret="whsec_secret_three")
    asset = make_asset(db, clock, "ods.a")
    # asset.created + schema.applied 两个事件：any 两条、schema 一条、asset 零条
    disp = webhooks.Dispatcher(db, clock)
    by_hook = {}
    for item in disp.list(limit=100):
        by_hook.setdefault(item["webhook_id"], []).append(item["event_type"])
    assert sorted(by_hook[any_hook["id"]]) == ["asset.created", "schema.applied"]
    assert by_hook[schema_hook["id"]] == ["schema.applied"]
    assert asset_hook["id"] not in by_hook
    # 修改资产 → asset.updated
    catalog.update_asset(db, clock.now(), "bob", asset["id"], {"owner": "new-team"})
    updated = [d for d in disp.list(limit=100) if d["event_type"] == "asset.updated"]
    assert {d["webhook_id"] for d in updated} == {any_hook["id"], asset_hook["id"]}


def test_event_delivery_is_transactional_outbox(db, clock):
    """业务写失败回滚时，事件与投递任务一起回滚。"""
    make_hook(db, clock)
    asset = make_asset(db, clock, "ods.a")
    before_events = int(db.scalar("SELECT COUNT(*) FROM events"))
    before_deliveries = int(db.scalar("SELECT COUNT(*) FROM deliveries"))
    trimmed = [dict(col) for col in [c("id", "bigint", nullable=False), c("user_id", "bigint"), c("amount", "decimal"), c("created_at", "timestamp")] if col["name"] != "amount"]
    catalog.put_schema(db, clock.now(), "alice", asset["id"], trimmed)
    # 再提交一个不同的不兼容变更 → 冲突且不留任何事件/投递
    other = [dict(col) for col in [c("id", "bigint", nullable=False), c("user_id", "bigint"), c("amount", "decimal"), c("created_at", "timestamp")] if col["name"] != "created_at"]
    with pytest.raises(Conflict):
        catalog.put_schema(db, clock.now(), "alice", asset["id"], other)
    # 允许的事件只有 change_proposed 一条（在第一次调用里产生），第二次冲突没有新增
    after_events = int(db.scalar("SELECT COUNT(*) FROM events"))
    after_deliveries = int(db.scalar("SELECT COUNT(*) FROM deliveries"))
    assert after_events == before_events + 1
    assert after_deliveries == before_deliveries + 1


def test_list_events_after_seq_and_type(db, clock):
    make_asset(db, clock, "ods.a")
    items = events.list_events(db, limit=10)
    assert {e["type"] for e in items} == {"asset.created", "schema.applied"}
    types = [e["type"] for e in events.list_events(db, limit=10, event_type="asset.created")]
    assert types == ["asset.created"]
    seqs = sorted(e["seq"] for e in items)
    assert events.list_events(db, after_seq=max(seqs), limit=10) == []
    assert events.count_events(db.conn()) == 2


def test_event_matching_helper():
    assert events.matches("schema.applied", "*") is True
    assert events.matches("schema.applied", "schema.*") is True
    assert events.matches("asset.created", "schema.*") is False
    assert events.matches("asset.created", "asset.created") is True
    assert events.matches("asset.created", "") is False


# ---------------------------------------------------------------------------
# 签名
# ---------------------------------------------------------------------------


def test_sign_and_verify_signature():
    body = b'{"hello":"world"}'
    header = webhooks.sign("whsec_abc", 1700000000, body)
    assert header.startswith("t=1700000000,v1=")
    assert webhooks.verify_signature("whsec_abc", header, body) is True
    assert webhooks.verify_signature("whsec_abc", header, body, now=1700000100) is True
    assert webhooks.verify_signature("whsec_abc", header, body, now=1700001000) is False  # 超出时间窗
    assert webhooks.verify_signature("wrong", header, body) is False
    assert webhooks.verify_signature("whsec_abc", header, body + b"x") is False
    assert webhooks.verify_signature("whsec_abc", "garbage", body) is False
    assert webhooks.verify_signature("whsec_abc", "t=abc,v1=00", body) is False


# ---------------------------------------------------------------------------
# 投递 worker
# ---------------------------------------------------------------------------


def test_tick_delivers_with_valid_headers_and_signature(db, clock):
    hook = make_hook(db, clock, secret="whsec_deliver_secret")
    make_asset(db, clock, "ods.a")
    seen = []

    def sender(url, headers, body, timeout):
        seen.append((url, headers, body, timeout))
        return 200, None

    disp = webhooks.Dispatcher(db, clock, owner="w1", backoff_base=2.0, max_attempts=3)
    summary = disp.tick(sender=sender)
    assert summary["claimed"] == 2 and summary["delivered"] == 2
    assert len(seen) == 2
    url, headers, body, timeout = seen[0]
    assert url == hook["url"] and timeout == 3.0
    assert headers["X-Cartograph-Event"] in ("asset.created", "schema.applied")
    assert headers["X-Cartograph-Attempt"] == "1"
    sig = headers["X-Cartograph-Signature"]
    assert webhooks.verify_signature("whsec_deliver_secret", sig, body, now=clock.now()) is True
    envelope = json.loads(body)
    assert envelope["type"] == headers["X-Cartograph-Event"]
    assert envelope["asset_id"]
    assert webhooks.delivery_stats(db) == {"pending": 0, "leased": 0, "delivered": 2, "dead": 0}
    assert disp.tick(sender=sender)["claimed"] == 0


def test_failed_delivery_backs_off_exponentially_then_dead_letters(db, clock):
    make_hook(db, clock, secret="whsec_fail_secret")
    make_asset(db, clock, "ods.a")
    disp = webhooks.Dispatcher(db, clock, owner="w1", max_attempts=3, backoff_base=2.0, backoff_cap=100.0)
    sender = fail_sender(500)
    t0 = clock.now()
    s1 = disp.tick(sender=sender)
    assert s1["retried"] == 2 and s1["dead"] == 0
    pending = disp.list(state="pending")
    assert len(pending) == 2
    assert all(p["attempts"] == 1 and p["last_status"] == 500 for p in pending)
    assert all(abs(p["available_at"] - (t0 + 2.0)) < 1e-6 for p in pending)
    # 退避未到期：不会被领取
    assert disp.tick(now=t0 + 1.0, sender=sender)["claimed"] == 0
    s2 = disp.tick(now=t0 + 2.0, sender=sender)
    assert s2["retried"] == 2
    pending = disp.list(state="pending")
    assert all(p["attempts"] == 2 and abs(p["available_at"] - (t0 + 2.0 + 4.0)) < 1e-6 for p in pending)
    s3 = disp.tick(now=t0 + 6.0, sender=sender)
    assert s3["dead"] == 2 and s3["retried"] == 0
    dead = disp.list(state="dead")
    assert len(dead) == 2 and all(p["last_error"] == "HTTP 500" for p in dead)
    # 死信不再被自动领取
    assert disp.tick(now=t0 + 9999.0, sender=sender)["claimed"] == 0


def test_sender_exception_counts_as_failure(db, clock):
    make_hook(db, clock)
    make_asset(db, clock, "ods.a")
    disp = webhooks.Dispatcher(db, clock, owner="w1", max_attempts=2, backoff_base=1.0)
    res = disp.tick(sender=boom_sender)
    assert res["retried"] == 2
    rows = disp.list(state="pending")
    assert all("RuntimeError" in p["last_error"] for p in rows)


def test_backoff_cap_applied(db, clock):
    make_hook(db, clock)
    make_asset(db, clock, "ods.a")
    disp = webhooks.Dispatcher(db, clock, owner="w1", max_attempts=10, backoff_base=10.0, backoff_cap=15.0)
    now = clock.now()
    disp.tick(now=now, sender=fail_sender(503))  # attempts=1 -> wait 10
    disp.tick(now=now + 10, sender=fail_sender(503))  # attempts=2 -> min(15, 20) = 15
    rows = disp.list(state="pending")
    assert all(abs(p["available_at"] - (now + 10 + 15)) < 1e-6 for p in rows)


def test_reclaim_expired_lease_and_fencing(db, clock):
    make_hook(db, clock)
    make_asset(db, clock, "ods.a")
    w1 = webhooks.Dispatcher(db, clock, owner="w1", lease_seconds=5.0, max_attempts=3)
    claimed = w1.claim(clock.now(), limit=1)
    assert len(claimed) == 1
    delivery = claimed[0]
    assert delivery["attempts"] == 1 and delivery["state"] == "leased"
    # 租约未过期不能回收
    assert w1.reclaim_expired(clock.now() + 1.0) == {"reclaimed": 0, "dead": 0}
    # 过期回收 → 回到 pending 可被 w2 领取
    rec = w1.reclaim_expired(clock.now() + 6.0)
    assert rec == {"reclaimed": 1, "dead": 0}
    w2 = webhooks.Dispatcher(db, clock, owner="w2", lease_seconds=5.0, max_attempts=3)
    claimed2 = w2.claim(clock.now() + 6.0, limit=5)
    target = [d for d in claimed2 if d["id"] == delivery["id"]]
    assert len(target) == 1 and target[0]["attempts"] == 2 and target[0]["lease_owner"] == "w2"
    # w1 的迟到回执被 fencing：不能改写 w2 持有的状态
    out = w1.deliver(delivery, clock.now() + 6.5, sender=ok_sender)
    assert out == "lost"
    row = w2.get(delivery["id"])
    assert row["state"] == "leased" and row["lease_owner"] == "w2"
    # w2 正常完成
    assert w2.deliver(target[0], clock.now() + 7.0, sender=ok_sender) == "delivered"


def test_reclaim_after_max_attempts_marks_dead(db, clock):
    make_hook(db, clock)
    make_asset(db, clock, "ods.a")
    disp = webhooks.Dispatcher(db, clock, owner="w1", lease_seconds=1.0, max_attempts=1)
    claimed = disp.claim(clock.now(), limit=1)
    assert claimed
    rec = disp.reclaim_expired(clock.now() + 5.0)
    assert rec["dead"] == 1
    row = disp.get(claimed[0]["id"])
    assert row["state"] == "dead" and "lease expired" in row["last_error"]


def test_replay_dead_delivery_delivers_again(db, clock):
    make_hook(db, clock)
    make_asset(db, clock, "ods.a")
    disp = webhooks.Dispatcher(db, clock, owner="w1", max_attempts=1)
    disp.tick(sender=fail_sender(502))
    dead = disp.list(state="dead")
    assert len(dead) == 2
    target = dead[0]
    replayed = disp.replay(clock.now() + 10, target["id"], actor="admin")
    assert replayed["state"] == "pending" and replayed["attempts"] == 0 and replayed["replay_count"] == 1
    assert replayed["last_error"] is None
    # 退避/重放不受旧 attempts 限制，再次投递成功
    res = disp.tick(now=clock.now() + 10, sender=ok_sender)
    assert res["delivered"] >= 1
    assert disp.get(target["id"])["state"] == "delivered"


def test_replay_conflict_while_leased_or_pending(db, clock):
    make_hook(db, clock)
    make_asset(db, clock, "ods.a")
    disp = webhooks.Dispatcher(db, clock, owner="w1", lease_seconds=30.0)
    item = disp.list(state="pending")[0]
    with pytest.raises(Conflict):
        disp.replay(clock.now(), item["id"])
    disp.claim(clock.now(), limit=1)
    with pytest.raises(Conflict):
        disp.replay(clock.now(), item["id"])
    with pytest.raises(NotFound):
        disp.replay(clock.now(), "dlv_missing")


def test_webhook_revoked_midflight_does_not_send(db, clock):
    hook = make_hook(db, clock)
    make_asset(db, clock, "ods.a")
    disp = webhooks.Dispatcher(db, clock, owner="w1")
    # 创建后立刻撤销：pending 被标 dead，claim 不到任何任务
    webhooks.revoke_webhook(db, clock.now(), hook["id"])
    assert disp.claim(clock.now()) == []
    assert len(disp.list(state="dead")) == 2


def test_http_sender_integration_with_local_sink(db, clock):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received.append((self.path, dict(self.headers), body))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        hook = make_hook(db, clock, url=f"http://127.0.0.1:{port}/hook", secret="whsec_integration")
        make_asset(db, clock, "ods.a")
        disp = webhooks.Dispatcher(db, clock, owner="w1", timeout=3.0)
        res = disp.tick()
        assert res["delivered"] == 2, res
        assert len(received) == 2
        for path, headers, body in received:
            assert path == "/hook"
            sig = headers["X-Cartograph-Signature"]
            assert webhooks.verify_signature("whsec_integration", sig, body, now=clock.now()) is True
    finally:
        server.shutdown()
        server.server_close()
        assert hook["id"]


def test_allowed_hosts_enforced_at_delivery_time(db, clock):
    hook = make_hook(db, clock, url="http://127.0.0.1:9999/hook")
    make_asset(db, clock, "ods.a")
    disp = webhooks.Dispatcher(db, clock, owner="w1", allowed_hosts=["hooks.corp.internal"])
    res = disp.tick(sender=ok_sender)
    assert res["retried"] == 2
    errors = [row["last_error"] for row in disp.list(state="pending")]
    assert all("白名单" in err for err in errors)
    assert hook["id"]


def test_delivery_stats_and_audit(db, clock):
    make_hook(db, clock)
    make_asset(db, clock, "ods.a")
    disp = webhooks.Dispatcher(db, clock, owner="w1")
    disp.tick(sender=ok_sender)
    assert webhooks.delivery_stats(db) == {"pending": 0, "leased": 0, "delivered": 2, "dead": 0}
    assert security.verify_audit_chain(db)["ok"] is True
    delivery = disp.list()[0]
    full = disp.get(delivery["id"])
    assert full["url"] == "http://127.0.0.1:9999/hook"
    assert "payload" not in full
