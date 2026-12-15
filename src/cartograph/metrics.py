"""Prometheus 文本指标 + 控制台总览聚合。

原则：**能从库里算出的事实就不要只在内存里计数** —— 进程重启后内存计数归零，
"资产数 / 待审批 / 投递队列深度"这类状态必须从库里算；只有 HTTP 请求计数与
投递尝试次数这类纯进程内现象放在内存计数器里。
"""

from __future__ import annotations

import threading
from collections import defaultdict

from . import classification, governance, lineage, webhooks
from .db import Database


class MetricRegistry:
    def __init__(self) -> None:
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
        self._lock = threading.Lock()

    def inc(self, name: str, labels: dict[str, str] | None = None, value: float = 1.0) -> None:
        key = (name, tuple(sorted((labels or {}).items())))
        with self._lock:
            self._counters[key] += float(value)

    def snapshot(self) -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
        with self._lock:
            return dict(self._counters)

    def render(self, db: Database, now: float) -> str:
        lines: list[str] = []

        def gauge(name: str, help_text: str, rows: list[tuple[str, float]]) -> None:
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} gauge")
            for labels, value in rows:
                lines.append(f"{name}{labels} {value:g}")

        asset_rows = [
            (f'{{kind="{row["kind"]}",lifecycle="{row["lifecycle"]}"}}', int(row["n"]))
            for row in db.query(
                "SELECT kind, lifecycle, COUNT(*) AS n FROM assets GROUP BY kind, lifecycle ORDER BY kind, lifecycle"
            )
        ]
        gauge("cartograph_assets_total", "资产数量（按类型与生命周期）", asset_rows)

        change_rows = [
            (f'{{status="{row["status"]}"}}', int(row["n"]))
            for row in db.query("SELECT status, COUNT(*) AS n FROM schema_changes GROUP BY status ORDER BY status")
        ]
        gauge("cartograph_schema_changes_total", "Schema 变更单数量（按状态）", change_rows)

        gauge(
            "cartograph_schema_versions_total",
            "已发布的 schema 版本总数",
            [("", int(db.scalar("SELECT COUNT(*) FROM schema_versions", default=0)))],
        )
        gauge(
            "cartograph_lineage_edges_total",
            "血缘边数量",
            [("", int(db.scalar("SELECT COUNT(*) FROM lineage_edges", default=0)))],
        )
        sugg_rows = [
            (f'{{status="{row["status"]}"}}', int(row["n"]))
            for row in db.query(
                "SELECT status, COUNT(*) AS n FROM classification_suggestions GROUP BY status ORDER BY status"
            )
        ]
        gauge("cartograph_classification_suggestions_total", "敏感字段分类建议（按状态）", sugg_rows)

        delivery_rows = [(f'{{state="{state}"}}', count) for state, count in sorted(webhooks.delivery_stats(db).items())]
        gauge("cartograph_deliveries_total", "Webhook 投递任务（按状态）", delivery_rows)
        gauge(
            "cartograph_webhooks_active",
            "启用中的 webhook 订阅数",
            [("", int(db.scalar("SELECT COUNT(*) FROM webhooks WHERE enabled=1 AND revoked_at IS NULL", default=0)))],
        )
        gauge(
            "cartograph_events_total",
            "领域事件总数",
            [("", int(db.scalar("SELECT COUNT(*) FROM events", default=0)))],
        )

        gov = governance.evaluate(db, now)
        summary = gov["summary"]
        lines.append("# HELP cartograph_governance_findings 未豁免治理发现项（按严重级）")
        lines.append("# TYPE cartograph_governance_findings gauge")
        for sev in ("high", "medium", "low"):
            lines.append(f'cartograph_governance_findings{{severity="{sev}"}} {int(summary["by_severity"].get(sev, 0))}')
        lines.append("# HELP cartograph_governance_findings_waived 已豁免治理发现项数量")
        lines.append("# TYPE cartograph_governance_findings_waived gauge")
        lines.append(f"cartograph_governance_findings_waived {int(summary['waived'])}")

        rev = db.revision()
        gauge("cartograph_catalog_revision", "目录数据修订号（与数据同事务递增）", [("", rev)])

        for (name, labels), value in sorted(self.snapshot().items()):
            rendered = ",".join(f'{k}="{v}"' for k, v in labels)
            suffix = f"{{{rendered}}}" if rendered else ""
            lines.append(f"{name}{suffix} {value:g}")
        lines.append("")
        return "\n".join(lines)


def overview(db: Database, now: float) -> dict:
    assets_by_kind: dict[str, int] = {}
    assets_by_lifecycle: dict[str, int] = {}
    assets_by_tier: dict[str, int] = {}
    assets_by_domain: dict[str, int] = {}
    for row in db.query("SELECT kind, lifecycle, tier, domain, COUNT(*) AS n FROM assets GROUP BY kind, lifecycle, tier, domain"):
        n = int(row["n"])
        assets_by_kind[row["kind"]] = assets_by_kind.get(row["kind"], 0) + n
        assets_by_lifecycle[row["lifecycle"]] = assets_by_lifecycle.get(row["lifecycle"], 0) + n
        assets_by_tier[row["tier"]] = assets_by_tier.get(row["tier"], 0) + n
        domain = row["domain"] or "(unassigned)"
        assets_by_domain[domain] = assets_by_domain.get(domain, 0) + n

    changes_by_status: dict[str, int] = {}
    for row in db.query("SELECT status, COUNT(*) AS n FROM schema_changes GROUP BY status"):
        changes_by_status[row["status"]] = int(row["n"])

    suggestions_by_status: dict[str, int] = {}
    for row in db.query("SELECT status, COUNT(*) AS n FROM classification_suggestions GROUP BY status"):
        suggestions_by_status[row["status"]] = int(row["n"])

    gov = governance.evaluate(db, now)
    return {
        "revision": db.revision(),
        "assets": {
            "total": int(db.scalar("SELECT COUNT(*) FROM assets", default=0)),
            "by_kind": assets_by_kind,
            "by_lifecycle": assets_by_lifecycle,
            "by_tier": assets_by_tier,
            "by_domain": assets_by_domain,
        },
        "schema": {
            "versions": int(db.scalar("SELECT COUNT(*) FROM schema_versions", default=0)),
            "changes_by_status": changes_by_status,
            "pending_changes": changes_by_status.get("pending_approval", 0),
        },
        "lineage": lineage.lineage_summary(db),
        "classification": {
            "by_status": suggestions_by_status,
            "open": suggestions_by_status.get("open", 0),
            "detectors": len(classification.DETECTORS),
        },
        "governance": gov["summary"],
        "deliveries": webhooks.delivery_stats(db),
        "webhooks": {
            "active": int(db.scalar("SELECT COUNT(*) FROM webhooks WHERE enabled=1 AND revoked_at IS NULL", default=0))
        },
        "events": {"total": int(db.scalar("SELECT COUNT(*) FROM events", default=0))},
        "audit": {"entries": int(db.scalar("SELECT COUNT(*) FROM audit", default=0))},
    }
