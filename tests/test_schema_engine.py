from __future__ import annotations

import pytest

from cartograph.errors import Invalid
from cartograph.schema_engine import (
    annotation_changes,
    diff_schemas,
    evaluate_schema,
    fingerprint,
    normalize_column,
    normalize_schema,
    summarize,
)


def cols(*specs):
    return normalize_schema(list(specs))


def kinds(diff):
    return [c["kind"] for c in diff]


# ---------------------------------------------------------------------------
# 规范化
# ---------------------------------------------------------------------------


def test_normalize_column_lowercases_and_aliases():
    col = normalize_column({"name": " User_Email ", "type": "VARCHAR", "default": 0, "tags": ["PII", "pii", " email "]})
    assert col["name"] == "user_email"
    assert col["type"] == "string"
    assert col["default"] == "0"
    assert col["tags"] == ["pii", "email"]


@pytest.mark.parametrize(
    "alias,norm",
    [("integer", "int"), ("int64", "bigint"), ("bool", "boolean"), ("datetime", "timestamp"), ("float32", "float"), ("numeric", "decimal"), ("bytes", "binary")],
)
def test_type_aliases(alias, norm):
    assert normalize_column({"name": "x", "type": alias})["type"] == norm


def test_bool_default_is_normalized_to_lowercase():
    assert normalize_column({"name": "x", "type": "boolean", "default": False})["default"] == "false"
    assert normalize_column({"name": "x", "type": "boolean", "default": True})["default"] == "true"


def test_empty_string_default_treated_as_none():
    assert normalize_column({"name": "x", "type": "string", "default": ""})["default"] is None


@pytest.mark.parametrize("name", ["1abc", "bad-name", "中文列", "", "a b"])
def test_invalid_column_names_rejected(name):
    with pytest.raises(Invalid):
        normalize_column({"name": name, "type": "string"})


def test_unknown_type_rejected():
    with pytest.raises(Invalid):
        normalize_column({"name": "x", "type": "blob"})


@pytest.mark.parametrize("sens", [-1, 4, "high"])
def test_invalid_sensitivity_rejected(sens):
    with pytest.raises(Invalid):
        normalize_column({"name": "x", "type": "string", "sensitivity": sens})


def test_tags_accept_string_and_validate_length():
    assert normalize_column({"name": "x", "type": "string", "tags": "PII"})["tags"] == ["pii"]
    with pytest.raises(Invalid):
        normalize_column({"name": "x", "type": "string", "tags": ["x" * 65]})


def test_duplicate_columns_rejected():
    with pytest.raises(Invalid):
        normalize_schema([{"name": "id", "type": "bigint"}, {"name": "ID", "type": "bigint"}])


def test_previous_name_collision_rejected():
    with pytest.raises(Invalid):
        normalize_schema(
            [
                {"name": "old_name", "type": "string"},
                {"name": "new_name", "type": "string", "previous_name": "old_name"},
            ]
        )


def test_previous_name_equal_to_name_ignored():
    col = normalize_column({"name": "id", "type": "bigint", "previous_name": "id"})
    assert col["previous_name"] is None


def test_normalize_schema_sets_ordinal_and_handles_none():
    assert normalize_schema(None) == []
    out = normalize_schema([{"name": "a", "type": "int"}, {"name": "b", "type": "string"}])
    assert [col["ordinal"] for col in out] == [0, 1]


def test_too_many_columns_rejected():
    with pytest.raises(Invalid):
        normalize_schema([{"name": f"c{i}", "type": "int"} for i in range(501)])


# ---------------------------------------------------------------------------
# 指纹
# ---------------------------------------------------------------------------


def test_fingerprint_ignores_order_and_annotations():
    a = cols(
        {"name": "id", "type": "bigint", "nullable": False, "description": "x"},
        {"name": "email", "type": "string", "sensitivity": 3, "tags": ["pii.email"]},
    )
    b = cols(
        {"name": "email", "type": "string"},
        {"name": "id", "type": "bigint", "nullable": False, "description": "changed"},
    )
    assert fingerprint(a) == fingerprint(b)


def test_fingerprint_changes_on_structural_change():
    a = cols({"name": "id", "type": "bigint"})
    b = cols({"name": "id", "type": "int"})
    c_ = cols({"name": "id", "type": "bigint", "nullable": False})
    assert fingerprint(a) != fingerprint(b)
    assert fingerprint(a) != fingerprint(c_)


# ---------------------------------------------------------------------------
# 兼容性矩阵
# ---------------------------------------------------------------------------


def test_add_nullable_column_compatible_both_ways():
    ev = evaluate_schema(cols({"name": "a", "type": "int"}), cols({"name": "a", "type": "int"}, {"name": "b", "type": "string"}))
    assert ev["backward_ok"] and ev["forward_ok"] and ev["required_ok"]
    assert kinds(ev["diff"]) == ["ADDED"]
    assert ev["violations"] == []


def test_add_column_with_default_compatible():
    ev = evaluate_schema(
        cols({"name": "a", "type": "int"}),
        cols({"name": "a", "type": "int"}, {"name": "b", "type": "int", "nullable": False, "default": "0"}),
    )
    assert ev["backward_ok"] and ev["forward_ok"]


def test_add_required_column_without_default_blocks_both():
    ev = evaluate_schema(
        cols({"name": "a", "type": "int"}),
        cols({"name": "a", "type": "int"}, {"name": "b", "type": "string", "nullable": False}),
    )
    assert not ev["backward_ok"] and not ev["forward_ok"]
    assert ev["violations"][0]["blocks"] == ["backward", "forward"]


def test_drop_column_blocks_backward_only():
    ev = evaluate_schema(
        cols({"name": "a", "type": "int"}, {"name": "b", "type": "string"}),
        cols({"name": "a", "type": "int"}),
    )
    assert not ev["backward_ok"] and ev["forward_ok"]
    assert ev["violations"][0]["blocks"] == ["backward"]


def test_policy_backward_accepts_drop_but_full_rejects():
    old = cols({"name": "a", "type": "int"}, {"name": "b", "type": "string"})
    new = cols({"name": "a", "type": "int"})
    assert evaluate_schema(old, new, "forward")["required_ok"] is True
    assert evaluate_schema(old, new, "backward")["required_ok"] is False
    assert evaluate_schema(old, new, "full")["required_ok"] is False


def test_policy_forward_accepts_backward_breaking_but_not_forward_breaking():
    old = cols({"name": "a", "type": "int"})
    drop = cols({"name": "a", "type": "int"}, {"name": "b", "type": "string"})
    # 新增可空列两边都兼容
    assert evaluate_schema(old, drop, "forward")["required_ok"] is True
    # 非空无默认新增 forward 也不兼容
    add_req = cols({"name": "a", "type": "int"}, {"name": "b", "type": "string", "nullable": False})
    assert evaluate_schema(old, add_req, "forward")["required_ok"] is False


def test_rename_optional_blocks_backward_allows_forward():
    old = cols({"name": "old_col", "type": "string"})
    new = cols({"name": "new_col", "type": "string", "previous_name": "old_col"})
    ev = evaluate_schema(old, new)
    assert kinds(ev["diff"]) == ["RENAMED"]
    assert not ev["backward_ok"] and ev["forward_ok"]


def test_rename_non_null_without_default_blocks_both():
    old = cols({"name": "old_col", "type": "string", "nullable": False})
    new = cols({"name": "new_col", "type": "string", "nullable": False, "previous_name": "old_col"})
    ev = evaluate_schema(old, new)
    assert not ev["backward_ok"] and not ev["forward_ok"]


@pytest.mark.parametrize(
    "old_t,new_t",
    [("int", "bigint"), ("float", "double"), ("string", "text"), ("date", "timestamp")],
)
def test_type_widening_is_compatible(old_t, new_t):
    ev = evaluate_schema(cols({"name": "a", "type": old_t}), cols({"name": "a", "type": new_t}))
    assert ev["backward_ok"] and ev["forward_ok"]
    assert kinds(ev["diff"]) == ["TYPE_CHANGED"]


@pytest.mark.parametrize(
    "old_t,new_t",
    [("bigint", "int"), ("double", "float"), ("int", "string"), ("string", "int"), ("timestamp", "date")],
)
def test_type_narrowing_or_cross_family_blocks_both(old_t, new_t):
    ev = evaluate_schema(cols({"name": "a", "type": old_t}), cols({"name": "a", "type": new_t}))
    assert not ev["backward_ok"] and not ev["forward_ok"]


def test_nullability_tightened_blocks_both():
    ev = evaluate_schema(
        cols({"name": "a", "type": "string", "nullable": True}),
        cols({"name": "a", "type": "string", "nullable": False}),
    )
    assert kinds(ev["diff"]) == ["NULLABILITY_TIGHTENED"]
    assert not ev["backward_ok"] and not ev["forward_ok"]


def test_nullability_relaxed_is_compatible():
    ev = evaluate_schema(
        cols({"name": "a", "type": "string", "nullable": False}),
        cols({"name": "a", "type": "string", "nullable": True}),
    )
    assert kinds(ev["diff"]) == ["NULLABILITY_RELAXED"]
    assert ev["backward_ok"] and ev["forward_ok"]


def test_default_removed_on_non_null_blocks_backward_only():
    ev = evaluate_schema(
        cols({"name": "a", "type": "int", "nullable": False, "default": "0"}),
        cols({"name": "a", "type": "int", "nullable": False}),
    )
    assert kinds(ev["diff"]) == ["DEFAULT_REMOVED"]
    assert not ev["backward_ok"] and ev["forward_ok"]


def test_default_removed_on_nullable_is_compatible():
    ev = evaluate_schema(
        cols({"name": "a", "type": "int", "nullable": True, "default": "0"}),
        cols({"name": "a", "type": "int", "nullable": True}),
    )
    assert ev["backward_ok"] and ev["forward_ok"]


def test_default_added_is_compatible():
    ev = evaluate_schema(
        cols({"name": "a", "type": "int", "nullable": False}),
        cols({"name": "a", "type": "int", "nullable": False, "default": "1"}),
    )
    assert kinds(ev["diff"]) == ["DEFAULT_ADDED"]
    assert ev["backward_ok"] and ev["forward_ok"]


def test_annotation_only_change_is_unchanged_structurally():
    old = cols({"name": "a", "type": "string", "description": "old", "sensitivity": 0})
    new = cols({"name": "a", "type": "string", "description": "new", "sensitivity": 3, "tags": ["pii.email"]})
    ev = evaluate_schema(old, new)
    assert ev["diff"] == []
    assert ev["unchanged"] is True
    ann = annotation_changes(old, new)
    assert ann == [{"column": "a", "fields": ["description", "sensitivity", "tags"]}]


def test_multiple_changes_aggregate_compatibility():
    old = cols({"name": "a", "type": "int"}, {"name": "b", "type": "string"})
    new = cols({"name": "a", "type": "bigint"}, {"name": "c", "type": "string"})
    ev = evaluate_schema(old, new, "backward")
    assert kinds(ev["diff"]) == ["TYPE_CHANGED", "ADDED", "DROPPED"]
    assert not ev["backward_ok"]
    assert ev["forward_ok"] is True
    assert [v["kind"] for v in ev["violations"]] == ["DROPPED"]
    assert ev["required_ok"] is False


def test_unknown_policy_rejected():
    with pytest.raises(Invalid):
        evaluate_schema([], [], "strictest")


def test_rename_with_type_change_reports_both_changes():
    old = cols({"name": "old_col", "type": "int"})
    new = cols({"name": "new_col", "type": "string", "previous_name": "old_col"})
    diff = diff_schemas(old, new)
    assert kinds(diff) == ["RENAMED", "TYPE_CHANGED"]


def test_summarize_counts_sensitive_and_changes():
    columns = cols(
        {"name": "a", "type": "string", "sensitivity": 3},
        {"name": "b", "type": "string", "sensitivity": 2},
        {"name": "c", "type": "int"},
    )
    diff = diff_schemas(cols({"name": "c", "type": "int"}), columns)
    summary = summarize(columns, diff)
    assert summary["column_count"] == 3
    assert summary["restricted_columns"] == 1
    assert summary["sensitive_columns"] == 2
    assert summary["added"] == 2
    assert summary["changes"] == 2
