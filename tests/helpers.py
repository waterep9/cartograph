"""测试辅助：构造资产/列与常见场景。"""

from __future__ import annotations

from cartograph import catalog, lineage, security
from cartograph.clock import ManualClock
from cartograph.db import Database


def c(name, type_="string", nullable=True, default=None, description="", sensitivity=0, tags=None, previous_name=None):
    col = {
        "name": name,
        "type": type_,
        "nullable": nullable,
        "default": default,
        "description": description,
        "sensitivity": sensitivity,
        "tags": tags or [],
    }
    if previous_name:
        col["previous_name"] = previous_name
    return col


BASIC_COLUMNS = [
    c("id", "bigint", nullable=False, description="主键"),
    c("user_id", "bigint", description="用户 ID"),
    c("amount", "decimal", description="金额"),
    c("created_at", "timestamp", description="创建时间"),
]


def make_asset(db: Database, clock: ManualClock, namespace: str = "ods.orders", actor: str = "tester", **overrides) -> dict:
    payload = {
        "namespace": namespace,
        "kind": "table",
        "domain": "trade",
        "owner": "team-a",
        "steward": "alice",
        "description": "用于测试的数据资产表，包含足够的描述文字。",
        "tier": "medium",
        "tags": ["test"],
        "columns": [dict(col) for col in BASIC_COLUMNS],
    }
    payload.update(overrides)
    return catalog.create_asset(db, clock.now(), actor, payload)


def make_key(db: Database, now: float, name: str, scopes: list[str]) -> dict:
    return security.create_api_key(db, now, name, scopes)


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def add_edge(db: Database, clock: ManualClock, src: str, dst: str, **kwargs):
    return lineage.add_edge(db, clock.now(), src, dst, actor="tester", **kwargs)
