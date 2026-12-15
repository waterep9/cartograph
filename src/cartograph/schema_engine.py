"""Schema 契约内核：规范化、结构指纹、差异计算与兼容性判定（纯函数，无 IO）。

兼容性语义（数据目录面向的是**消费者契约**，不是存储引擎的物理格式）：

* ``backward``：新版本上线后，**旧的下游消费者**仍能按旧契约读取新数据/新 schema。
* ``forward``：**新的消费者**用新契约读取历史上由旧 schema 写入的数据仍然成立。
* ``full``：两者都满足。

逐项规则（每条都在 tests/test_schema_engine.py 里有用例钉住）：

=====================  ==========  ==========================================
变更                   backward    forward
=====================  ==========  ==========================================
新增可空/有默认列        通过        通过
新增非空无默认列         拒绝        拒绝
删除列                  拒绝        通过
重命名列（previous_name）拒绝        仅当新列可空或有默认值时通过
类型放宽 int→bigint      通过        通过
                     float→double
                     string→text
                     date→timestamp
类型收窄或跨族改型        拒绝        拒绝
可空 → 非空             拒绝        拒绝
非空 → 可空             通过        通过
非空列移除默认值         拒绝        通过
可空列移除默认值         通过        通过
新增默认值              通过        通过
=====================  ==========  ==========================================

只改描述/敏感级/标签属于**注解变更**，不产生新版本，原地更新当前列，避免版本噪音。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable, Sequence

from .errors import Invalid

NAME_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")

TYPE_ALIASES = {
    "varchar": "string",
    "char": "string",
    "nvarchar": "string",
    "str": "string",
    "text": "text",
    "string": "string",
    "int": "int",
    "integer": "int",
    "int32": "int",
    "bigint": "bigint",
    "long": "bigint",
    "int64": "bigint",
    "float": "float",
    "float32": "float",
    "real": "float",
    "double": "double",
    "float64": "double",
    "decimal": "decimal",
    "numeric": "decimal",
    "boolean": "boolean",
    "bool": "boolean",
    "date": "date",
    "timestamp": "timestamp",
    "datetime": "timestamp",
    "json": "json",
    "binary": "binary",
    "bytes": "binary",
    "uuid": "uuid",
}

TYPES = frozenset(TYPE_ALIASES.values())

# 可直接放宽的类型（双向兼容）
WIDEN: dict[str, str] = {
    "int": "bigint",
    "float": "double",
    "string": "text",
    "date": "timestamp",
}

POLICIES = ("backward", "forward", "full")
SENSITIVITY_LABELS = {0: "public", 1: "internal", 2: "confidential", 3: "restricted"}
MAX_COLUMNS = 500


def norm_name(value: Any, field: str = "name") -> str:
    name = str(value or "").strip().lower()
    if not NAME_RE.match(name):
        raise Invalid(
            f"非法列名/字段名: {value!r}（仅允许小写字母、数字、下划线，且不以数字开头）",
            field=field,
        )
    return name


def norm_type(value: Any) -> str:
    raw = str(value or "").strip().lower()
    norm = TYPE_ALIASES.get(raw)
    if norm is None:
        raise Invalid(f"未知列类型: {value!r}", allowed=sorted(TYPES))
    return norm


def _norm_default(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    return text if text != "" else None


def normalize_column(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise Invalid("列定义必须是对象")
    name = norm_name(raw.get("name"), "column.name")
    col_type = norm_type(raw.get("type"))
    nullable = bool(raw.get("nullable", True))
    default = _norm_default(raw.get("default", raw.get("default_value")))
    description = str(raw.get("description") or "").strip()[:2000]
    try:
        sensitivity = int(raw.get("sensitivity", 0))
    except (TypeError, ValueError) as exc:
        raise Invalid("sensitivity 必须是 0-3 的整数") from exc
    if sensitivity < 0 or sensitivity > 3:
        raise Invalid("sensitivity 必须在 0-3 之间", sensitivity=sensitivity)
    raw_tags = raw.get("tags") or []
    if isinstance(raw_tags, str):
        raw_tags = [raw_tags]
    if not isinstance(raw_tags, (list, tuple)):
        raise Invalid("tags 必须是字符串数组")
    tags: list[str] = []
    for tag in raw_tags:
        text = str(tag).strip().lower()
        if text and text not in tags:
            if len(text) > 64:
                raise Invalid("tag 过长（最多 64 字符）")
            tags.append(text)
    previous_name = raw.get("previous_name")
    if previous_name in (None, ""):
        previous_name = None
    else:
        previous_name = norm_name(previous_name, "column.previous_name")
        if previous_name == name:
            previous_name = None
    return {
        "name": name,
        "type": col_type,
        "nullable": nullable,
        "default": default,
        "description": description,
        "sensitivity": sensitivity,
        "tags": tags,
        "previous_name": previous_name,
    }


def normalize_schema(raw_columns: Sequence[Any] | None) -> list[dict[str, Any]]:
    if raw_columns is None:
        return []
    if not isinstance(raw_columns, (list, tuple)):
        raise Invalid("columns 必须是数组")
    if len(raw_columns) > MAX_COLUMNS:
        raise Invalid(f"列数量超过上限 {MAX_COLUMNS}", count=len(raw_columns))
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_columns):
        col = normalize_column(raw)
        if col["name"] in seen:
            raise Invalid(f"列名重复: {col['name']}", column=col["name"])
        seen.add(col["name"])
        col["ordinal"] = index
        out.append(col)
    # 重命名目标不能同时作为另一个旧列存在
    old_names = seen
    for col in out:
        prev = col.get("previous_name")
        if prev and prev in old_names:
            raise Invalid(
                f"列 {col['name']} 的 previous_name={prev} 与现有列重名",
                column=col["name"],
            )
    return out


def fingerprint(columns: Iterable[dict[str, Any]]) -> str:
    """结构指纹：只看列名/类型/可空/默认值，不含注解与顺序。"""
    structural = sorted(
        (
            {
                "name": col["name"],
                "type": col["type"],
                "nullable": bool(col["nullable"]),
                "default": col.get("default"),
            }
            for col in columns
        ),
        key=lambda item: item["name"],
    )
    blob = json.dumps(structural, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _optional(col: dict[str, Any]) -> bool:
    return bool(col.get("nullable", True)) or col.get("default") is not None


def _change(
    kind: str,
    column: str,
    *,
    backward_ok: bool,
    forward_ok: bool,
    reason: str,
    old: Any = None,
    new: Any = None,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "column": column,
        "old": old,
        "new": new,
        "backward_ok": backward_ok,
        "forward_ok": forward_ok,
        "reason": reason,
    }


def diff_schemas(
    old_columns: Sequence[dict[str, Any]], new_columns: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """按消费者契约计算结构性差异。两边都应为 normalize_schema 的输出。"""
    old_map = {col["name"]: col for col in old_columns}
    new_map = {col["name"]: col for col in new_columns}

    renamed_from: dict[str, str] = {}
    for col in new_columns:
        prev = col.get("previous_name")
        if prev and prev in old_map and prev not in new_map and col["name"] not in old_map:
            renamed_from[col["name"]] = prev
    renamed_old = set(renamed_from.values())

    changes: list[dict[str, Any]] = []

    for col in new_columns:
        name = col["name"]
        if name in renamed_from:
            prev = renamed_from[name]
            old_col = old_map[prev]
            changes.append(
                _change(
                    "RENAMED",
                    name,
                    old=prev,
                    new=name,
                    backward_ok=False,
                    forward_ok=_optional(col),
                    reason=(
                        f"列 {prev} 重命名为 {name}：旧消费者按旧列名读取会失败"
                        + ("" if _optional(col) else "，且新列非空无默认值，新消费者读旧数据也会缺值")
                    ),
                )
            )
            base = old_col
        else:
            base = old_map.get(name)
            if base is None:
                optional = _optional(col)
                changes.append(
                    _change(
                        "ADDED",
                        name,
                        new={"type": col["type"], "nullable": col["nullable"], "default": col.get("default")},
                        backward_ok=optional,
                        forward_ok=optional,
                        reason=(
                            f"新增列 {name}"
                            + ("（可空或有默认值）" if optional else "（非空且无默认值，写入方与历史数据都会失败）")
                        ),
                    )
                )
                continue

        # 公共列（或重命名后的列）：比较类型 / 可空性 / 默认值
        if base["type"] != col["type"]:
            widened = WIDEN.get(base["type"]) == col["type"]
            changes.append(
                _change(
                    "TYPE_CHANGED",
                    name,
                    old=base["type"],
                    new=col["type"],
                    backward_ok=widened,
                    forward_ok=widened,
                    reason=(
                        f"列 {name} 类型 {base['type']} → {col['type']}"
                        + ("（放宽，兼容）" if widened else "（收窄或跨族，不兼容）")
                    ),
                )
            )
        if bool(base["nullable"]) != bool(col["nullable"]):
            tightened = bool(base["nullable"]) and not bool(col["nullable"])
            changes.append(
                _change(
                    "NULLABILITY_TIGHTENED" if tightened else "NULLABILITY_RELAXED",
                    name,
                    old=bool(base["nullable"]),
                    new=bool(col["nullable"]),
                    backward_ok=not tightened,
                    forward_ok=not tightened,
                    reason=(
                        f"列 {name} 由可空改为非空（历史空值与旧写入方都会失败）"
                        if tightened
                        else f"列 {name} 由非空放宽为可空"
                    ),
                )
            )
        old_default, new_default = base.get("default"), col.get("default")
        if old_default is None and new_default is not None:
            changes.append(
                _change(
                    "DEFAULT_ADDED",
                    name,
                    new=new_default,
                    backward_ok=True,
                    forward_ok=True,
                    reason=f"列 {name} 新增默认值 {new_default!r}",
                )
            )
        elif old_default is not None and new_default is None:
            was_nullable = bool(base["nullable"])
            changes.append(
                _change(
                    "DEFAULT_REMOVED",
                    name,
                    old=old_default,
                    backward_ok=was_nullable,
                    forward_ok=True,
                    reason=(
                        f"列 {name} 移除了默认值且列非空，旧写入方不再被兜底"
                        if not was_nullable
                        else f"列 {name} 移除默认值（列仍可空，兼容）"
                    ),
                )
            )

    for name, old_col in old_map.items():
        if name in new_map or name in renamed_old:
            continue
        changes.append(
            _change(
                "DROPPED",
                name,
                old={"type": old_col["type"], "nullable": old_col["nullable"]},
                backward_ok=False,
                forward_ok=True,
                reason=f"删除列 {name}：仍按旧契约读取该列的下游消费者会失败",
            )
        )
    return changes


def annotation_changes(
    old_columns: Sequence[dict[str, Any]], new_columns: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """只看注解（描述 / 敏感级 / 标签）的变化，用于结构不变时的原地更新。"""
    old_map = {col["name"]: col for col in old_columns}
    out: list[dict[str, Any]] = []
    for col in new_columns:
        base = old_map.get(col["name"])
        if base is None:
            continue
        fields = [
            field
            for field in ("description", "sensitivity", "tags")
            if base.get(field) != col.get(field)
        ]
        if fields:
            out.append({"column": col["name"], "fields": fields})
    # 新 schema 里缺失的列注解变化与结构变化一起处理，这里不报
    return out


def evaluate_schema(
    old_columns: Sequence[dict[str, Any]],
    new_columns: Sequence[dict[str, Any]],
    policy: str = "backward",
) -> dict[str, Any]:
    """计算差异 + 逐项兼容性 + 策略判定。"""
    if policy not in POLICIES:
        raise Invalid(f"未知 schema 兼容策略: {policy}", allowed=list(POLICIES))
    diff = diff_schemas(old_columns, new_columns)
    violations = [
        {
            "kind": change["kind"],
            "column": change["column"],
            "reason": change["reason"],
            "blocks": [
                direction
                for direction, ok in (("backward", change["backward_ok"]), ("forward", change["forward_ok"]))
                if not ok
            ],
        }
        for change in diff
        if not change["backward_ok"] or not change["forward_ok"]
    ]
    backward_ok = all(change["backward_ok"] for change in diff)
    forward_ok = all(change["forward_ok"] for change in diff)
    if policy == "backward":
        required_ok = backward_ok
    elif policy == "forward":
        required_ok = forward_ok
    else:
        required_ok = backward_ok and forward_ok
    return {
        "policy": policy,
        "diff": diff,
        "violations": violations,
        "backward_ok": backward_ok,
        "forward_ok": forward_ok,
        "full_ok": backward_ok and forward_ok,
        "required_ok": required_ok,
        "unchanged": fingerprint(old_columns) == fingerprint(new_columns),
    }


def summarize(columns: Sequence[dict[str, Any]], diff: Sequence[dict[str, Any]] | None = None) -> dict[str, Any]:
    by_kind: dict[str, int] = {}
    for change in diff or []:
        by_kind[change["kind"]] = by_kind.get(change["kind"], 0) + 1
    return {
        "column_count": len(columns),
        "sensitive_columns": sum(1 for col in columns if int(col.get("sensitivity", 0)) >= 2),
        "restricted_columns": sum(1 for col in columns if int(col.get("sensitivity", 0)) >= 3),
        "added": by_kind.get("ADDED", 0),
        "dropped": by_kind.get("DROPPED", 0),
        "renamed": by_kind.get("RENAMED", 0),
        "type_changed": by_kind.get("TYPE_CHANGED", 0),
        "changes": len(diff or []),
    }
