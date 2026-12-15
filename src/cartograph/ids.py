"""ID 生成：可读前缀 + 随机后缀。"""

from __future__ import annotations

import secrets
import string

_ALPHABET = string.ascii_lowercase + string.digits


def _rand(n: int = 10) -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(n))


def new_id(prefix: str) -> str:
    return f"{prefix}_{_rand()}"


def asset_id() -> str:
    return new_id("ast")


def change_id() -> str:
    return new_id("chg")


def edge_id() -> str:
    return new_id("edg")


def suggestion_id() -> str:
    return new_id("sug")


def waiver_id() -> str:
    return new_id("wvr")


def webhook_id() -> str:
    return new_id("whk")


def delivery_id() -> str:
    return new_id("dlv")


def event_id() -> str:
    return new_id("evt")


def key_id() -> str:
    return new_id("key")


def token(n: int = 32) -> str:
    return secrets.token_urlsafe(n)
