"""目录搜索：轻量内存倒排索引 + 分面计数（facet）。

为什么不用 LIKE：目录规模上来后多字段 OR LIKE 既没有相关性排序也没法做分面；
为什么不引外部搜索引擎：搜索是目录的**附属能力**而不是本项目主题，自建一个
几百行的倒排索引足够，并且能精确控制「列名/描述/标签/负责人」的字段权重。

一致性：索引缓存以 `catalog.revision` 为键（修订号与数据同事务提交），
修订号变了才重建 —— 不存在 TTL 过期窗口，也不需要手工失效。

分词：ASCII 标识符按非字母数字切分并保留整词与下划线分段（`dwd_order_detail`
→ `dwd_order_detail`, `dwd`, `order`, `detail`）；CJK 连续段切 bigram（单字保留），
与同系列检索项目的中文处理保持一致的朴素做法。
"""

from __future__ import annotations

import bisect
import json
import math
import re
import threading
from typing import Any

from .db import Database
from .schema_engine import SENSITIVITY_LABELS

_ASCII_RUN = re.compile(r"[a-z0-9_]+")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")

FIELD_WEIGHTS = {
    "namespace": 4.0,
    "name": 8.0,
    "domain": 2.0,
    "owner": 2.0,
    "steward": 1.5,
    "tags": 5.0,
    "description": 1.5,
    "column_name": 4.0,
    "column_desc": 0.8,
    "column_tag": 3.0,
}

FACET_DIMS = ("kind", "domain", "lifecycle", "tier", "sensitivity")


def tokenize(text: str) -> list[str]:
    text = str(text or "").lower()
    out: list[str] = []
    seen: set[str] = set()

    def add(token: str) -> None:
        if token and token not in seen:
            seen.add(token)
            out.append(token)

    for match in _ASCII_RUN.finditer(text):
        word = match.group(0).strip("_")
        if not word:
            continue
        add(word)
        if "_" in word:
            for part in word.split("_"):
                if part:
                    add(part)
    for match in _CJK_RUN.finditer(text):
        run = match.group(0)
        if len(run) == 1:
            add(run)
        else:
            for i in range(len(run) - 1):
                add(run[i : i + 2])
    return out


class SearchIndex:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._lock = threading.RLock()
        self._revision = -1
        self._docs: dict[str, dict[str, Any]] = {}
        self._postings: dict[str, dict[str, float]] = {}
        self._doc_terms: dict[str, dict[str, set[str]]] = {}
        self._terms: list[str] = []

    # -- 构建 --------------------------------------------------------------
    def _build(self) -> None:
        assets = [dict(row) for row in self.db.query("SELECT * FROM assets ORDER BY namespace")]
        columns_by_asset: dict[str, list[dict]] = {}
        for row in self.db.query("SELECT * FROM columns ORDER BY asset_id, ordinal"):
            columns_by_asset.setdefault(row["asset_id"], []).append(
                {
                    "name": row["name"],
                    "type": row["type"],
                    "description": row["description"],
                    "sensitivity": int(row["sensitivity"]),
                    "tags": row["tags"],
                    "nullable": bool(row["nullable"]),
                }
            )
        docs: dict[str, dict] = {}
        postings: dict[str, dict[str, float]] = {}
        doc_terms: dict[str, dict[str, set[str]]] = {}

        for asset in assets:
            tags = json.loads(asset["tags"])
            columns = columns_by_asset.get(asset["id"], [])
            for col in columns:
                col["tags"] = json.loads(col["tags"]) if isinstance(col["tags"], str) else col["tags"]
            field_texts: list[tuple[str, str]] = [
                ("namespace", asset["namespace"]),
                ("domain", asset["domain"]),
                ("owner", asset["owner"]),
                ("steward", asset["steward"]),
                ("tags", " ".join(tags)),
                ("description", asset["description"]),
            ]
            name_part = asset["namespace"].rsplit(".", 1)[-1]
            field_texts.append(("name", name_part))
            for col in columns:
                field_texts.append(("column_name", col["name"]))
                field_texts.append(("column_desc", col["description"]))
                field_texts.append(("column_tag", " ".join(col["tags"])))

            weights: dict[str, float] = {}
            term_fields: dict[str, set[str]] = {}
            for field, text in field_texts:
                if not text:
                    continue
                weight = FIELD_WEIGHTS[field]
                for token in tokenize(text):
                    weights[token] = weights.get(token, 0.0) + weight
                    term_fields.setdefault(token, set()).add(field)

            max_sens = max((int(col["sensitivity"]) for col in columns), default=0)
            summary = {
                "id": asset["id"],
                "namespace": asset["namespace"],
                "kind": asset["kind"],
                "domain": asset["domain"],
                "owner": asset["owner"],
                "steward": asset["steward"],
                "description": asset["description"],
                "tier": asset["tier"],
                "lifecycle": asset["lifecycle"],
                "tags": tags,
                "schema_version": int(asset["schema_version"]),
                "column_count": len(columns),
                "max_sensitivity": max_sens,
                "sensitivity": SENSITIVITY_LABELS.get(max_sens, "public"),
                "columns": [
                    {"name": col["name"], "type": col["type"], "sensitivity": col["sensitivity"]}
                    for col in columns
                ],
            }
            docs[asset["id"]] = {"summary": summary, "weights": weights}
            doc_terms[asset["id"]] = term_fields
            for token, weight in weights.items():
                postings.setdefault(token, {})[asset["id"]] = weight

        self._docs = docs
        self._postings = postings
        self._doc_terms = doc_terms
        self._terms = sorted(postings.keys())
        self._revision = self.db.revision()

    def _ensure(self) -> None:
        with self._lock:
            if self._revision != self.db.revision() or self._revision < 0:
                self._build()

    # -- 查询 --------------------------------------------------------------
    def query(
        self,
        q: str = "",
        *,
        kind: str | None = None,
        domain: str | None = None,
        lifecycle: str | None = None,
        tier: str | None = None,
        owner: str | None = None,
        tag: str | None = None,
        sensitivity: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict:
        self._ensure()
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        with self._lock:
            docs = self._docs
            postings = self._postings
            terms = self._terms
            doc_terms = self._doc_terms
            n_docs = max(1, len(docs))

            tokens = tokenize(q)
            scores: dict[str, float] = {}
            matched_tokens: dict[str, list[str]] = {}
            if not tokens:
                candidates = {aid: 0.0 for aid in docs}
            else:
                for token in tokens:
                    matched_terms: list[tuple[str, float]] = []
                    if token in postings:
                        matched_terms.append((token, 1.0))
                    else:
                        # 前缀扩展：支持 "ord" 命中 "order"
                        idx = bisect.bisect_left(terms, token)
                        expanded = 0
                        while idx < len(terms) and terms[idx].startswith(token) and expanded < 64:
                            matched_terms.append((terms[idx], 0.6))
                            idx += 1
                            expanded += 1
                    for term, factor in matched_terms:
                        post = postings.get(term, {})
                        df = max(1, len(post))
                        idf = math.log(1.0 + n_docs / df)
                        for aid, weight in post.items():
                            scores[aid] = scores.get(aid, 0.0) + weight * idf * factor
                            matched_tokens.setdefault(aid, [])
                            if term not in matched_tokens[aid]:
                                matched_tokens[aid].append(term)
                candidates = scores

            filters: dict[str, str | None] = {
                "kind": kind.lower() if kind else None,
                "domain": domain.lower() if domain else None,
                "lifecycle": lifecycle.lower() if lifecycle else None,
                "tier": tier.lower() if tier else None,
                "owner": owner,
                "tag": tag.lower() if tag else None,
                "sensitivity": sensitivity.lower() if sensitivity else None,
            }

            def matches_filters(summary: dict, skip: str | None = None) -> bool:
                for key, value in filters.items():
                    if value is None or key == skip:
                        continue
                    if key == "tag":
                        if value not in summary["tags"]:
                            return False
                    elif key == "owner":
                        if summary["owner"] != value:
                            return False
                    elif summary[key] != value:
                        return False
                return True

            q_matched = [aid for aid in candidates if matches_filters(docs[aid]["summary"])]
            q_matched.sort(key=lambda aid: (-candidates[aid], docs[aid]["summary"]["namespace"]))

            facets: dict[str, dict[str, int]] = {}
            for dim in FACET_DIMS:
                counts: dict[str, int] = {}
                for aid in candidates:
                    summary = docs[aid]["summary"]
                    if not matches_filters(summary, skip=dim):
                        continue
                    key = str(summary[dim])
                    counts[key] = counts.get(key, 0) + 1
                facets[dim] = dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))

            total = len(q_matched)
            page = q_matched[offset : offset + limit]
            items = []
            for aid in page:
                summary = docs[aid]["summary"]
                fields: set[str] = set()
                for term in matched_tokens.get(aid, []):
                    fields |= doc_terms.get(aid, {}).get(term, set())
                item = dict(summary)
                item["score"] = round(candidates[aid], 4)
                item["matched_fields"] = sorted(fields)
                items.append(item)
            return {
                "query": q,
                "tokens": tokens,
                "total": total,
                "limit": limit,
                "offset": offset,
                "items": items,
                "facets": facets,
            }

    def stats(self) -> dict:
        self._ensure()
        with self._lock:
            return {
                "revision": self._revision,
                "documents": len(self._docs),
                "terms": len(self._terms),
            }

    def propose_columns(self, q: str, limit: int = 5) -> list[dict]:
        """控制台搜索建议：返回匹配的列名候选。"""
        self._ensure()
        tokens = tokenize(q)
        if not tokens:
            return []
        out: list[dict] = []
        with self._lock:
            for aid, doc in self._docs.items():
                summary = doc["summary"]
                for col in summary["columns"]:
                    col_tokens = set(tokenize(col["name"]))
                    if any(any(ct.startswith(tok) for ct in col_tokens) for tok in tokens):
                        out.append(
                            {
                                "asset_id": aid,
                                "asset_name": summary["namespace"],
                                "column": col["name"],
                                "type": col["type"],
                                "sensitivity": col["sensitivity"],
                            }
                        )
                        if len(out) >= limit:
                            return out
        return out
