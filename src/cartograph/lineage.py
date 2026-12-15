"""字段级血缘图：边校验（存在性 / 自环 / 环检测）、上下游遍历与影响面分析。

模型：

* 一条边是 `(src_asset, src_column) -> (dst_asset, dst_column)`，`column=''` 表示资产级
  （整表/未拆分到列）依赖；
* 列级遍历规则：状态 `(asset, column)` 沿边传播时，当 `column != ''` 只匹配
  `src_column == column OR src_column == ''`（资产级声明对所有列生效）；当 `column == ''`
  匹配该资产所有出边；
* 边界：深度上限 8、访问状态上限 2000、返回条数上限 500，超出时 `truncated=True`；
* 环：加边前在**资产级**做一次可达性检查（从 dst 能否回到 src），拒绝任何会成环的边；
  遍历本身用 visited 集合保证即使库里有环也不会死循环。
"""

from __future__ import annotations

import json
from collections import deque
from typing import Any

from . import ids, security
from .db import touch_revision
from .errors import Conflict, Invalid, NotFound

KINDS = ("copy", "derive", "join", "aggregate", "union", "filter")
MAX_DEPTH = 8
MAX_STATES = 2000
MAX_RESULTS = 500


def _assets_by_id(db) -> dict[str, dict]:
    rows = db.query("SELECT id, namespace, kind, lifecycle, tier, domain, owner, steward FROM assets")
    return {row["id"]: dict(row) for row in rows}


def _asset_or_404(db, asset_id: str) -> dict:
    row = db.one("SELECT * FROM assets WHERE id=?", (asset_id,))
    if row is None:
        raise NotFound("资产不存在", asset_id=asset_id)
    return dict(row)


def _all_edges(db) -> list[dict]:
    rows = db.query("SELECT * FROM lineage_edges ORDER BY created_at, id")
    return [dict(row) for row in rows]


def _column_exists(db, asset_id: str, column: str) -> bool:
    row = db.one("SELECT 1 AS x FROM columns WHERE asset_id=? AND name=?", (asset_id, column))
    return row is not None


def edge_view(db, edge: dict) -> dict:
    names = {row["id"]: row["namespace"] for row in db.query("SELECT id, namespace FROM assets")}
    return {
        "id": edge["id"],
        "src_asset": edge["src_asset"],
        "src_asset_name": names.get(edge["src_asset"], ""),
        "src_column": edge["src_column"],
        "dst_asset": edge["dst_asset"],
        "dst_asset_name": names.get(edge["dst_asset"], ""),
        "dst_column": edge["dst_column"],
        "kind": edge["kind"],
        "job": edge["job"],
        "created_by": edge["created_by"],
        "created_at": edge["created_at"],
    }


def add_edge(
    db,
    now: float,
    src_asset: str,
    dst_asset: str,
    src_column: str = "",
    dst_column: str = "",
    kind: str = "copy",
    job: str = "",
    actor: str = "",
) -> tuple[dict, bool]:
    """返回 (edge, created)。自然键重复时为幂等返回已有边（created=False）。"""
    src = _asset_or_404(db, src_asset)
    dst = _asset_or_404(db, dst_asset)
    if src["id"] == dst["id"]:
        raise Invalid("血缘边不能自环（源资产与目标资产相同）", asset_id=src_asset)
    src_column = str(src_column or "").strip().lower()
    dst_column = str(dst_column or "").strip().lower()
    if src_column and not _column_exists(db, src["id"], src_column):
        raise Invalid(f"源资产 {src['namespace']} 不存在列 {src_column}", column=src_column)
    if dst_column and not _column_exists(db, dst["id"], dst_column):
        raise Invalid(f"目标资产 {dst['namespace']} 不存在列 {dst_column}", column=dst_column)
    kind = str(kind or "copy").strip().lower()
    if kind not in KINDS:
        raise Invalid(f"未知血缘类型: {kind}", allowed=list(KINDS))
    job = str(job or "").strip()[:200]

    existing = db.one(
        "SELECT * FROM lineage_edges WHERE src_asset=? AND src_column=? AND dst_asset=? "
        "AND dst_column=? AND job=?",
        (src["id"], src_column, dst["id"], dst_column, job),
    )
    if existing is not None:
        return edge_view(db, dict(existing)), False

    # 资产级环检测：从 dst 出发能否到达 src
    edges = _all_edges(db)
    adjacency: dict[str, list[str]] = {}
    for edge in edges:
        adjacency.setdefault(edge["src_asset"], []).append(edge["dst_asset"])
    path = _shortest_path(adjacency, dst["id"], src["id"])
    if path:
        names = {row["id"]: row["namespace"] for row in db.query("SELECT id, namespace FROM assets")}
        raise Conflict(
            "新增血缘边会形成环",
            cycle=[names.get(node, node) for node in ([src["id"]] + path)],
        )

    eid = ids.edge_id()
    with db.write() as conn:
        conn.execute(
            "INSERT INTO lineage_edges(id, src_asset, src_column, dst_asset, dst_column, kind, job, "
            "created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (eid, src["id"], src_column, dst["id"], dst_column, kind, job, actor, float(now)),
        )
        touch_revision(conn)
        security.append_audit(
            db, now, actor, "lineage.edge_added", "edge", eid,
            {
                "src": f"{src['namespace']}.{src_column}" if src_column else src["namespace"],
                "dst": f"{dst['namespace']}.{dst_column}" if dst_column else dst["namespace"],
                "kind": kind,
                "job": job,
            },
        )
        from .events import record_event

        record_event(
            db, now, "lineage.edge_added", src["id"],
            {
                "edge_id": eid,
                "src_asset": src["id"],
                "src_asset_name": src["namespace"],
                "src_column": src_column,
                "dst_asset": dst["id"],
                "dst_asset_name": dst["namespace"],
                "dst_column": dst_column,
                "kind": kind,
                "job": job,
            },
        )
    row = db.one("SELECT * FROM lineage_edges WHERE id=?", (eid,))
    return edge_view(db, dict(row)), True


def remove_edge(db, now: float, edge_id: str, actor: str = "") -> dict:
    row = db.one("SELECT * FROM lineage_edges WHERE id=?", (edge_id,))
    if row is None:
        raise NotFound("血缘边不存在", edge_id=edge_id)
    with db.write() as conn:
        conn.execute("DELETE FROM lineage_edges WHERE id=?", (edge_id,))
        touch_revision(conn)
        security.append_audit(
            db, now, actor, "lineage.edge_removed", "edge", edge_id,
            {"src_asset": row["src_asset"], "dst_asset": row["dst_asset"], "job": row["job"]},
        )
        from .events import record_event

        record_event(
            db, now, "lineage.edge_removed", row["src_asset"],
            {"edge_id": edge_id, "src_asset": row["src_asset"], "dst_asset": row["dst_asset"]},
        )
    return {"id": edge_id, "removed": True}


def list_edges(db, asset_id: str | None = None) -> list[dict]:
    if asset_id:
        rows = db.query(
            "SELECT * FROM lineage_edges WHERE src_asset=? OR dst_asset=? ORDER BY created_at, id",
            (asset_id, asset_id),
        )
    else:
        rows = db.query("SELECT * FROM lineage_edges ORDER BY created_at, id")
    names = {row["id"]: row["namespace"] for row in db.query("SELECT id, namespace FROM assets")}
    out = []
    for row in rows:
        edge = dict(row)
        out.append(
            {
                "id": edge["id"],
                "src_asset": edge["src_asset"],
                "src_asset_name": names.get(edge["src_asset"], ""),
                "src_column": edge["src_column"],
                "dst_asset": edge["dst_asset"],
                "dst_asset_name": names.get(edge["dst_asset"], ""),
                "dst_column": edge["dst_column"],
                "kind": edge["kind"],
                "job": edge["job"],
                "created_by": edge["created_by"],
                "created_at": edge["created_at"],
            }
        )
    return out


def _shortest_path(adjacency: dict[str, list[str]], start: str, goal: str) -> list[str] | None:
    if start == goal:
        return [start]
    prev: dict[str, str | None] = {start: None}
    queue: deque[str] = deque([start])
    while queue:
        node = queue.popleft()
        for nxt in adjacency.get(node, []):
            if nxt in prev:
                continue
            prev[nxt] = node
            if nxt == goal:
                path: list[str] = []
                cur: str | None = goal
                while cur is not None:
                    path.append(cur)
                    cur = prev[cur]
                path.reverse()
                return path
            queue.append(nxt)
    return None


# ---------------------------------------------------------------------------
# 遍历
# ---------------------------------------------------------------------------


def traverse(
    db,
    asset_id: str,
    column: str = "",
    direction: str = "downstream",
    depth: int = 4,
) -> dict:
    """从 (asset, column) 出发做 BFS。返回 {hits, truncated, edges_scanned}。"""
    if direction not in ("downstream", "upstream"):
        raise Invalid("direction 只能是 downstream 或 upstream")
    depth = max(1, min(int(depth), MAX_DEPTH))
    column = str(column or "").strip().lower()
    _asset_or_404(db, asset_id)
    if column and not _column_exists(db, asset_id, column):
        raise Invalid(f"资产不存在列 {column}", column=column)

    edges = _all_edges(db)
    names = {row["id"]: row["namespace"] for row in db.query("SELECT id, namespace FROM assets")}

    if direction == "downstream":
        by_node: dict[str, list[dict]] = {}
        for edge in edges:
            by_node.setdefault(edge["src_asset"], []).append(edge)
    else:
        by_node = {}
        for edge in edges:
            by_node.setdefault(edge["dst_asset"], []).append(edge)

    start = (asset_id, column)
    whole_mode = column == ""
    frontier: deque[tuple[str, str, int, list[str]]] = deque([(asset_id, column, 0, [])])
    visited: set[tuple[str, str]] = {start}
    hits: list[dict] = []
    truncated = False
    states = 0

    while frontier:
        node, col, dist, path = frontier.popleft()
        if dist >= depth:
            continue
        for edge in by_node.get(node, []):
            if direction == "downstream":
                far_col = edge["src_column"]
                near_asset = edge["dst_asset"]
                near_col = edge["dst_column"]
            else:
                far_col = edge["dst_column"]
                near_asset = edge["src_asset"]
                near_col = edge["src_column"]
            # 列级模式：只沿同列或资产级（''）的边传播；资产级模式看全部出边
            if not whole_mode and col != "" and far_col != "" and far_col != col:
                continue
            next_col = "" if whole_mode else near_col
            nxt = (near_asset, next_col)
            if nxt in visited:
                continue
            states += 1
            if states > MAX_STATES:
                truncated = True
                break
            visited.add(nxt)
            next_path = path + [edge["id"]]
            hit = {
                "asset_id": near_asset,
                "asset_name": names.get(near_asset, ""),
                "column": near_col,
                "depth": dist + 1,
                "edge_id": edge["id"],
                "from_asset": node,
                "from_asset_name": names.get(node, ""),
                "from_column": far_col,
                "kind": edge["kind"],
                "job": edge["job"],
                "path_edges": next_path,
            }
            if len(hits) < MAX_RESULTS:
                hits.append(hit)
            else:
                truncated = True
            frontier.append((near_asset, next_col, dist + 1, next_path))
        if truncated:
            break
    return {"hits": hits, "truncated": truncated, "edges_scanned": len(edges)}


def _decorate(db, hits: list[dict]) -> list[dict]:
    asset_rows = {row["id"]: dict(row) for row in db.query(
        "SELECT id, namespace, kind, lifecycle, tier, domain FROM assets"
    )}
    col_sens: dict[tuple[str, str], tuple[int, list[str]]] = {}
    for row in db.query("SELECT asset_id, name, sensitivity, tags FROM columns"):
        col_sens[(row["asset_id"], row["name"])] = (int(row["sensitivity"]), json.loads(row["tags"]))
    out = []
    for hit in hits:
        info = asset_rows.get(hit["asset_id"], {})
        sens, tags = col_sens.get((hit["asset_id"], hit["column"]), (0, []))
        hit = dict(hit)
        hit.update(
            {
                "asset_kind": info.get("kind", ""),
                "asset_lifecycle": info.get("lifecycle", ""),
                "asset_tier": info.get("tier", ""),
                "asset_domain": info.get("domain", ""),
                "column_sensitivity": sens,
                "column_tags": tags,
            }
        )
        out.append(hit)
    return out


def impact(
    db,
    asset_id: str,
    column: str = "",
    direction: str = "downstream",
    depth: int = 6,
) -> dict:
    _asset_or_404(db, asset_id)
    res = traverse(db, asset_id, column, direction, depth)
    hits = _decorate(db, res["hits"])
    assets: dict[str, dict] = {}
    columns: list[dict] = []
    for hit in hits:
        entry = assets.get(hit["asset_id"])
        if entry is None:
            assets[hit["asset_id"]] = {
                "asset_id": hit["asset_id"],
                "asset_name": hit["asset_name"],
                "asset_kind": hit["asset_kind"],
                "tier": hit["asset_tier"],
                "lifecycle": hit["asset_lifecycle"],
                "domain": hit["asset_domain"],
                "depth": hit["depth"],
                "via_edge": hit["edge_id"],
                "via_kind": hit["kind"],
                "job": hit["job"],
                "columns": [hit["column"]] if hit["column"] else [],
            }
        elif hit["column"] and hit["column"] not in entry["columns"]:
            entry["columns"].append(hit["column"])
        if hit["column"]:
            columns.append(
                {
                    "asset_id": hit["asset_id"],
                    "asset_name": hit["asset_name"],
                    "column": hit["column"],
                    "depth": hit["depth"],
                    "sensitivity": hit["column_sensitivity"],
                    "tags": hit["column_tags"],
                    "via_kind": hit["kind"],
                    "job": hit["job"],
                }
            )
    ordered_assets = sorted(assets.values(), key=lambda item: (item["depth"], item["asset_name"]))
    for item in ordered_assets:
        item["columns"] = sorted(item["columns"])
    ordered_columns = sorted(columns, key=lambda item: (item["depth"], item["asset_name"], item["column"]))
    critical = [a for a in ordered_assets if a["tier"] in ("critical", "high")]
    restricted = [c for c in ordered_columns if c["sensitivity"] >= 3]
    return {
        "asset_id": asset_id,
        "column": column,
        "direction": direction,
        "depth": depth,
        "total_assets": len(ordered_assets),
        "total_columns": len(ordered_columns),
        "impacted_assets": ordered_assets,
        "impacted_columns": ordered_columns,
        "critical_assets": [
            {"asset_id": a["asset_id"], "asset_name": a["asset_name"], "tier": a["tier"]}
            for a in critical
        ],
        "restricted_columns": [
            {
                "asset_id": c["asset_id"],
                "asset_name": c["asset_name"],
                "column": c["column"],
                "tags": c["tags"],
            }
            for c in restricted
        ],
        "truncated": res["truncated"],
    }


def impact_for_columns(db, asset_id: str, columns: list[str], depth: int = 6) -> dict:
    """Schema 变更影响面：对若干列分别做下游遍历后合并。"""
    per_column: dict[str, dict] = {}
    merged_assets: dict[str, dict] = {}
    restricted: list[dict] = []
    critical: dict[str, dict] = {}
    truncated = False
    for col in columns:
        res = impact(db, asset_id, col, "downstream", depth)
        truncated = truncated or res["truncated"]
        per_column[col] = {
            "total_assets": res["total_assets"],
            "total_columns": res["total_columns"],
            "impacted_assets": [
                {"asset_id": a["asset_id"], "asset_name": a["asset_name"], "depth": a["depth"]}
                for a in res["impacted_assets"]
            ],
            "restricted_columns": res["restricted_columns"],
        }
        for a in res["impacted_assets"]:
            item = merged_assets.get(a["asset_id"])
            if item is None:
                merged_assets[a["asset_id"]] = {
                    "asset_id": a["asset_id"],
                    "asset_name": a["asset_name"],
                    "tier": a["tier"],
                    "depth": a["depth"],
                    "via": sorted(set(a["columns"])) or [],
                }
            else:
                item["depth"] = min(item["depth"], a["depth"])
                item["via"] = sorted(set(item["via"]) | set(a["columns"]))
        for c in res["restricted_columns"]:
            key = (c["asset_id"], c["column"])
            if all((r["asset_id"], r["column"]) != key for r in restricted):
                restricted.append(c)
        for c in res["critical_assets"]:
            critical[c["asset_id"]] = c
    return {
        "columns": per_column,
        "impacted_assets": sorted(merged_assets.values(), key=lambda x: (x["depth"], x["asset_name"])),
        "total_assets": len(merged_assets),
        "restricted_columns": restricted,
        "critical_assets": list(critical.values()),
        "truncated": truncated,
    }


def graph(db, asset_id: str, depth: int = 3, direction: str = "both") -> dict:
    """控制台血缘视图：返回以资产为中心的若干跳子图。"""
    _asset_or_404(db, asset_id)
    depth = max(1, min(int(depth), 4))
    if direction not in ("downstream", "upstream", "both"):
        raise Invalid("direction 只能是 downstream / upstream / both")
    edges = _all_edges(db)
    out_adj: dict[str, list[dict]] = {}
    in_adj: dict[str, list[dict]] = {}
    for edge in edges:
        out_adj.setdefault(edge["src_asset"], []).append(edge)
        in_adj.setdefault(edge["dst_asset"], []).append(edge)

    nodes: dict[str, int] = {asset_id: 0}
    edge_ids: set[str] = set()
    frontier: deque[tuple[str, int]] = deque([(asset_id, 0)])
    truncated = False
    while frontier:
        node, dist = frontier.popleft()
        if dist >= depth:
            continue
        neighbours: list[dict] = []
        if direction in ("downstream", "both"):
            neighbours.extend(out_adj.get(node, []))
        if direction in ("upstream", "both"):
            neighbours.extend(in_adj.get(node, []))
        for edge in neighbours:
            other = edge["dst_asset"] if edge["src_asset"] == node else edge["src_asset"]
            edge_ids.add(edge["id"])
            if other not in nodes:
                if len(nodes) >= 60:
                    truncated = True
                    continue
                nodes[other] = dist + 1
                frontier.append((other, dist + 1))
    asset_rows = {
        row["id"]: dict(row)
        for row in db.query(
            "SELECT id, namespace, kind, lifecycle, tier, domain, owner FROM assets"
        )
    }
    node_list = []
    for nid, dist in nodes.items():
        info = asset_rows.get(nid, {})
        node_list.append(
            {
                "id": nid,
                "namespace": info.get("namespace", ""),
                "kind": info.get("kind", ""),
                "lifecycle": info.get("lifecycle", ""),
                "tier": info.get("tier", ""),
                "domain": info.get("domain", ""),
                "distance": dist,
            }
        )
    names = {nid: info.get("namespace", "") for nid, info in asset_rows.items()}
    edge_list = []
    for edge in edges:
        if edge["id"] in edge_ids:
            edge_list.append(
                {
                    "id": edge["id"],
                    "src_asset": edge["src_asset"],
                    "src_asset_name": names.get(edge["src_asset"], ""),
                    "src_column": edge["src_column"],
                    "dst_asset": edge["dst_asset"],
                    "dst_asset_name": names.get(edge["dst_asset"], ""),
                    "dst_column": edge["dst_column"],
                    "kind": edge["kind"],
                    "job": edge["job"],
                }
            )
    return {"root": asset_id, "nodes": node_list, "edges": edge_list, "truncated": truncated}


def lineage_summary(db) -> dict[str, int]:
    total_edges = int(db.scalar("SELECT COUNT(*) FROM lineage_edges", default=0))
    assets_with_edges = int(
        db.scalar(
            "SELECT COUNT(DISTINCT id) FROM ("
            "SELECT src_asset AS id FROM lineage_edges UNION SELECT dst_asset AS id FROM lineage_edges)",
            default=0,
        )
    )
    total_assets = int(db.scalar("SELECT COUNT(*) FROM assets", default=0))
    return {
        "edges": total_edges,
        "assets_with_lineage": assets_with_edges,
        "assets_without_lineage": max(0, total_assets - assets_with_edges),
    }


def serialize_edge_for_impact(impact_result: dict[str, Any]) -> str:
    return json.dumps(impact_result, ensure_ascii=False)
