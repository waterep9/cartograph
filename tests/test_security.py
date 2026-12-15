from __future__ import annotations

import json

import pytest

from cartograph import security
from cartograph.errors import Conflict, Forbidden, NotFound, Unauthorized


def test_create_api_key_returns_plaintext_once_and_stores_digest(db):
    created = security.create_api_key(db, 100.0, "alice", ["read", "asset:write"])
    assert created["token"].startswith("sk_")
    assert "." in created["token"][3:]
    assert created["scopes"] == ["read", "asset:write"]
    row = db.one("SELECT prefix, digest, scopes FROM api_keys WHERE id=?", (created["key_id"],))
    assert created["token"] not in row["digest"]
    assert len(row["digest"]) == 64
    assert row["prefix"] == created["token"][3:].split(".")[0]


def test_resolve_token_valid_and_invalid(db):
    created = security.create_api_key(db, 100.0, "alice", ["read"])
    principal = security.resolve_token(db, created["token"])
    assert principal.name == "alice" and principal.key_id == created["key_id"]
    assert principal.has("read") and not principal.has("schema:approve")
    assert principal.is_admin is False
    for bad in ("", "garbage", "sk_nodot", "sk_00000000.wrong", created["token"] + "x"):
        with pytest.raises(Unauthorized):
            security.resolve_token(db, bad)


def test_revoke_key_blocks_token(db):
    created = security.create_api_key(db, 100.0, "alice", ["read"])
    security.revoke_key(db, 101.0, created["key_id"])
    with pytest.raises(Unauthorized):
        security.resolve_token(db, created["token"])
    with pytest.raises(NotFound):
        security.revoke_key(db, 102.0, created["key_id"])


def test_list_keys_hides_tokens(db):
    security.create_api_key(db, 100.0, "alice", ["read"])
    keys = security.list_keys(db)
    assert len(keys) == 1
    assert "token" not in keys[0] and "digest" not in keys[0]
    assert keys[0]["revoked"] is False and keys[0]["scopes"] == ["read"]


def test_scopes_normalization_and_wildcard(db):
    with pytest.raises(Forbidden):
        security.normalize_scopes(["read", "nonsense"])
    with pytest.raises(Forbidden):
        security.normalize_scopes([])
    assert security.normalize_scopes(["read", "read", " "]) == ["read"]
    created = security.create_api_key(db, 100.0, "root", ["*"])
    p = security.resolve_token(db, created["token"])
    assert p.is_admin is True and p.has("anything")
    admin = security.create_api_key(db, 100.0, "admin2", ["admin"])
    p2 = security.resolve_token(db, admin["token"])
    assert p2.has("schema:approve")


def test_require_or_semantics():
    p = security.Principal(name="a", key_id="k", scopes=frozenset({"read", "schema:write"}))
    security.require(p, "read")
    security.require(p, "read", "audit")
    with pytest.raises(Forbidden):
        security.require(p, "audit", "metrics")


def test_token_bucket_refill_and_isolation():
    bucket = security.TokenBucket(2.0, 1.0)
    t = 1000.0
    assert bucket.allow("a", 1.0, t)[0] is True
    assert bucket.allow("a", 1.0, t)[0] is True
    assert bucket.allow("a", 1.0, t)[0] is False
    # 另一个 key 不受影响
    assert bucket.allow("b", 1.0, t)[0] is True
    # 1 秒后补充 1 个令牌
    assert bucket.allow("a", 1.0, t + 1.0)[0] is True
    assert bucket.allow("a", 1.0, t + 1.0)[0] is False
    # 长时间后补满但不超过容量
    assert bucket.allow("a", 2.0, t + 100.0)[0] is True
    assert bucket.allow("a", 1.0, t + 100.0)[0] is False
    bucket.reset()
    assert bucket.allow("a", 2.0, t + 100.0)[0] is True


def test_audit_chain_records_and_verifies(db):
    security.append_audit(db, 100.0, "alice", "asset.created", "asset", "ast_1", {"name": "ods.a"})
    security.append_audit(db, 101.0, "bob", "asset.updated", "asset", "ast_1", {"owner": "team-b"})
    security.append_audit(db, 102.0, "carol", "schema.applied", "asset", "ast_1", {"version": 2})
    res = security.verify_audit_chain(db)
    assert res["ok"] is True and res["checked"] == 3 and len(res["head"]) == 64
    rows = db.query("SELECT seq, prev_hash, hash FROM audit ORDER BY seq")
    assert rows[0]["prev_hash"] == "genesis"
    assert rows[1]["prev_hash"] == rows[0]["hash"]
    assert rows[2]["prev_hash"] == rows[1]["hash"]


def test_audit_chain_detects_tampering_of_detail(db):
    security.append_audit(db, 100.0, "alice", "asset.created", "asset", "ast_1", {"owner": "a"})
    security.append_audit(db, 101.0, "alice", "asset.updated", "asset", "ast_1", {"owner": "b"})
    with db.write() as conn:
        conn.execute("UPDATE audit SET detail=? WHERE seq=1", (json.dumps({"owner": "hacker"}),))
    res = security.verify_audit_chain(db)
    assert res["ok"] is False and res["broken_at"] == 1


def test_audit_chain_detects_deleted_or_reordered_tail(db):
    for i in range(3):
        security.append_audit(db, 100.0 + i, "alice", "x", "asset", f"ast_{i}", {})
    with db.write() as conn:
        conn.execute("DELETE FROM audit WHERE seq=2")
    res = security.verify_audit_chain(db)
    assert res["ok"] is False and res["broken_at"] == 3


def test_audit_chain_empty(db):
    assert security.verify_audit_chain(db) == {"ok": True, "checked": 0, "head": "genesis"}


def test_idempotency_lookup_and_store(db):
    assert security.idempotent_lookup(db, "", "POST", "/x", {}) is None
    assert security.idempotent_lookup(db, "k1", "POST", "/x", {}) is None
    security.idempotent_store(db, 100.0, "k1", "POST", "/x", 201, {"id": "a"}, {"a": 1})
    assert security.idempotent_lookup(db, "k1", "POST", "/x", {"a": 1}) == (201, {"id": "a"})
    with pytest.raises(Conflict):
        security.idempotent_lookup(db, "k1", "POST", "/x", {"a": 2})
    with pytest.raises(Conflict):
        security.idempotent_lookup(db, "k1", "PUT", "/x", {"a": 1})
    with pytest.raises(Conflict):
        security.idempotent_lookup(db, "k1", "POST", "/y", {"a": 1})
    # 空 key 不落库
    security.idempotent_store(db, 100.0, "", "POST", "/x", 200, {}, {})
    assert db.scalar("SELECT COUNT(*) FROM idempotency") == 1
