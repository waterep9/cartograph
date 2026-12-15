"""演示数据集：一个电商数仓的元数据目录（13 个资产 / 5 个域 / 三层血缘）。

覆盖所有治理场景：分类建议待确认、不兼容 schema 变更待审批（带下游影响面）、
缺失 steward 的核心资产、含受限字段却无人管的资产、已下线仍有消费者的旧表、
已豁免的描述缺失，以及一次自动生效的兼容变更。
"""

from __future__ import annotations

import json
from pathlib import Path

from . import catalog, classification, governance, lineage, security
from .api import Settings, bootstrap_admin
from .db import Database
from .errors import Conflict


def col(name, col_type, nullable=True, default=None, desc="", sens=0, tags=None):
    return {
        "name": name,
        "type": col_type,
        "nullable": nullable,
        "default": default,
        "description": desc,
        "sensitivity": sens,
        "tags": tags or [],
    }


def _ensure_key(db, now, name: str, scopes: list[str]) -> str:
    row = db.one("SELECT id FROM api_keys WHERE name=?", (name,))
    if row is not None:
        raise Conflict("密钥已存在，seed 只应在空库上运行", name=name)
    return security.create_api_key(db, now, name, scopes)["token"]


def seed_demo(db: Database, now: float, settings: Settings) -> dict:
    if int(db.scalar("SELECT COUNT(*) FROM assets", default=0)) > 0:
        raise Conflict("数据库已有资产数据，拒绝重复 seed（请先移走 data/ 目录再重试）")

    admin_token = bootstrap_admin(db, now, settings)
    keys: dict[str, str] = {"bootstrap-admin": admin_token}
    keys["lin.wei"] = _ensure_key(
        db, now, "lin.wei",
        ["read", "asset:write", "schema:write", "lineage:write", "classification:write", "waiver:write"],
    )
    keys["zhao.min"] = _ensure_key(
        db, now, "zhao.min", ["read", "schema:approve", "audit", "metrics", "webhook:admin"]
    )
    keys_path = Path(settings.token_file).parent / "demo_keys.json"
    keys_path.write_text(json.dumps(keys, ensure_ascii=False, indent=2), encoding="utf-8")

    admin = "bootstrap-admin"
    assets: dict[str, dict] = {}
    steward_lin = "lin.wei"

    # -- ODS 层 ------------------------------------------------------------
    ods_orders_cols = [
        col("order_id", "bigint", nullable=False, desc="订单唯一 ID（订单库主键）"),
        col("user_id", "bigint", nullable=False, desc="下单用户 ID"),
        col("shop_id", "bigint", nullable=False, desc="店铺 ID"),
        col("order_status", "string", nullable=False, default="'created'", desc="订单状态：created/paid/shipped/closed"),
        col("total_amount", "decimal", desc="订单原价总额（元）"),
        col("pay_amount", "decimal", desc="实付金额（元）"),
        col("coupon_amount", "decimal", desc="优惠券抵扣金额（元）"),
        col("remark", "string", desc="用户下单备注（自由文本，可能含联系方式）"),
        col("created_at", "timestamp", nullable=False, desc="订单创建时间"),
        col("updated_at", "timestamp", desc="订单最后更新时间"),
    ]
    assets["ods.orders"] = catalog.create_asset(db, now, admin, {
        "namespace": "ods.orders", "kind": "table", "domain": "trade",
        "owner": "trade-data", "steward": "lin.wei", "tier": "critical",
        "description": "订单明细原始表，来自订单库 CDC 同步，是交易域所有汇总表的源头。",
        "tags": ["ods", "order", "cdc"], "columns": ods_orders_cols,
    })

    assets["ods.order_items"] = catalog.create_asset(db, now, admin, {
        "namespace": "ods.order_items", "kind": "table", "domain": "trade",
        "owner": "trade-data", "steward": "lin.wei", "tier": "high",
        "description": "订单商品行原始表，一行一个 SKU，记录数量、单价与优惠金额。",
        "tags": ["ods", "order"],
        "columns": [
            col("item_id", "bigint", nullable=False, desc="订单行 ID"),
            col("order_id", "bigint", nullable=False, desc="所属订单 ID"),
            col("sku_id", "bigint", nullable=False, desc="SKU ID"),
            col("quantity", "int", nullable=False, desc="购买数量"),
            col("unit_price", "decimal", desc="成交单价（元）"),
            col("discount_amount", "decimal", desc="行级优惠金额（元）"),
            col("created_at", "timestamp", nullable=False, desc="行创建时间"),
        ],
    })

    assets["ods.users"] = catalog.create_asset(db, now, admin, {
        "namespace": "ods.users", "kind": "table", "domain": "user",
        "owner": "user-platform", "steward": "zhao.min", "tier": "critical",
        "description": "用户注册主表，包含登录账号与个人资料字段（含个人敏感信息）。",
        "tags": ["ods", "user", "pii"], "policy": "full",
        "columns": [
            col("user_id", "bigint", nullable=False, desc="用户唯一 ID"),
            col("username", "string", nullable=False, desc="登录账号名"),
            col("email", "string", desc="注册邮箱"),
            col("phone", "string", desc="注册手机号"),
            col("full_name", "string", desc="真实姓名"),
            col("id_card", "string", desc="身份证号（加密存储前的原文列）"),
            col("birth_date", "date", desc="出生日期"),
            col("shipping_address", "string", desc="默认收货地址"),
            col("register_channel", "string", desc="注册渠道：app/web/mini"),
            col("created_at", "timestamp", nullable=False, desc="注册时间"),
            col("updated_at", "timestamp", desc="资料更新时间"),
        ],
    })

    assets["ods.payments"] = catalog.create_asset(db, now, admin, {
        "namespace": "ods.payments", "kind": "table", "domain": "finance",
        "owner": "finance-data", "steward": "qian.bo", "tier": "critical",
        "description": "支付流水原始表，记录每笔支付的渠道、金额与绑卡信息。",
        "tags": ["ods", "payment"],
        "columns": [
            col("payment_id", "bigint", nullable=False, desc="支付流水 ID"),
            col("order_id", "bigint", nullable=False, desc="关联订单 ID"),
            col("user_id", "bigint", desc="付款用户 ID"),
            col("pay_channel", "string", desc="支付渠道：alipay/wechat/card"),
            col("pay_amount", "decimal", desc="支付金额（元）"),
            col("bank_card_no", "string", desc="银行卡号（脱敏前）", sens=3, tags=["financial.bank_card"]),
            col("status", "string", desc="支付状态：success/failed/refunding"),
            col("paid_at", "timestamp", desc="支付成功时间"),
        ],
    })

    assets["ods.user_profile_v1"] = catalog.create_asset(db, now, admin, {
        "namespace": "ods.user_profile_v1", "kind": "table", "domain": "user",
        "owner": "user-platform", "steward": "", "tier": "medium",
        "description": "旧版用户画像宽表（已标记下线，等待下游迁移完成后归档）。",
        "tags": ["ods", "legacy"],
        "columns": [
            col("user_id", "bigint", nullable=False, desc="用户 ID"),
            col("email", "string", desc="邮箱（历史冗余列）"),
            col("phone", "string", desc="手机号（历史冗余列）"),
            col("tag_score", "double", desc="旧版画像分"),
        ],
    })
    catalog.update_asset(
        db, now, admin, assets["ods.user_profile_v1"]["id"], {"lifecycle": "deprecated"}
    )

    # -- DWD 层 ------------------------------------------------------------
    dwd_order_cols = [
        col("order_id", "bigint", nullable=False, desc="订单 ID"),
        col("user_id", "bigint", nullable=False, desc="用户 ID"),
        col("user_email", "string", desc="下单用户邮箱（脱敏前，合规整改中）", sens=3, tags=["pii.email"]),
        col("shop_id", "bigint", nullable=False, desc="店铺 ID"),
        col("sku_id", "bigint", desc="主 SKU ID"),
        col("quantity", "int", desc="购买数量"),
        col("pay_amount", "decimal", desc="实付金额（元）"),
        col("order_status", "string", nullable=False, desc="订单状态"),
        col("pay_channel", "string", desc="支付渠道"),
        col("created_at", "timestamp", nullable=False, desc="下单时间"),
    ]
    assets["dwd.dwd_order_detail"] = catalog.create_asset(db, now, admin, {
        "namespace": "dwd.dwd_order_detail", "kind": "table", "domain": "trade",
        "owner": "dw", "steward": "lin.wei", "tier": "high",
        "description": "订单明细宽表，关联订单、订单项、用户与支付信息，供下游汇总与看板使用。",
        "tags": ["dwd", "order"], "policy": "backward", "columns": dwd_order_cols,
    })

    assets["dwd.dim_user"] = catalog.create_asset(db, now, admin, {
        "namespace": "dwd.dim_user", "kind": "table", "domain": "user",
        "owner": "dw", "steward": "zhao.min", "tier": "high",
        "description": "用户维度",  # 故意过短：触发 missing_description，后续用豁免单覆盖
        "tags": ["dwd", "user", "dim"],
        "columns": [
            col("user_id", "bigint", nullable=False, desc="用户 ID"),
            col("username", "string", nullable=False, desc="登录账号名"),
            col("email", "string", desc="邮箱", sens=3, tags=["pii.email"]),
            col("phone", "string", desc="手机号", sens=3, tags=["pii.phone"]),
            col("full_name", "string", desc="真实姓名", sens=2, tags=["pii.name"]),
            col("birth_date", "date", desc="出生日期", sens=2, tags=["pii.birthdate"]),
            col("register_channel", "string", desc="注册渠道"),
            col("legacy_tag_score", "double", desc="旧画像分（过渡字段，来自 user_profile_v1）"),
        ],
    })

    dwd_payment_recon_cols = [
        col("payment_id", "bigint", nullable=False, desc="支付流水 ID"),
        col("order_id", "bigint", nullable=False, desc="订单 ID"),
        col("pay_channel", "string", desc="支付渠道"),
        col("pay_amount", "decimal", desc="支付金额（元）"),
        col("fee_amount", "decimal", desc="渠道手续费（元）"),
        col("bank_card_no", "string", desc="银行卡号（对账需要，脱敏前）", sens=3, tags=["financial.bank_card"]),
        col("paid_at", "timestamp", desc="支付时间"),
    ]
    assets["finance.dwd_payment_recon"] = catalog.create_asset(db, now, admin, {
        "namespace": "finance.dwd_payment_recon", "kind": "table", "domain": "finance",
        "owner": "finance-data", "steward": "", "tier": "high",
        "description": "支付对账明细表：按渠道汇总支付流水与手续费，用于日终对账与差异排查。",
        "tags": ["dwd", "finance", "recon"], "columns": dwd_payment_recon_cols,
    })

    # -- DWS / ADS 层 ------------------------------------------------------
    assets["dws.dws_user_order_1d"] = catalog.create_asset(db, now, admin, {
        "namespace": "dws.dws_user_order_1d", "kind": "table", "domain": "trade",
        "owner": "dw", "steward": "", "tier": "high",
        "description": "用户粒度的订单汇总日报表（1d 累计），支撑用户价值分层与交易看板。",
        "tags": ["dws", "order", "user"],
        "columns": [
            col("user_id", "bigint", nullable=False, desc="用户 ID"),
            col("user_email", "string", desc="用户邮箱（继承自宽表）", sens=3, tags=["pii.email"]),
            col("order_cnt", "bigint", desc="累计订单数"),
            col("pay_total", "decimal", desc="累计实付金额（元）"),
            col("last_order_at", "timestamp", desc="最近一次下单时间"),
        ],
    })

    assets["ads.ads_trade_daily"] = catalog.create_asset(db, now, admin, {
        "namespace": "ads.ads_trade_daily", "kind": "table", "domain": "trade",
        "owner": "bi-team", "steward": "chen.hao", "tier": "high",
        "description": "交易日报汇总表（GMV / 订单量 / 支付成功率 / 下单用户数），面向管理层晨会。",
        "tags": ["ads", "trade", "mart"],
        "columns": [
            col("stat_date", "date", nullable=False, desc="统计日期"),
            col("gmv", "decimal", desc="成交总额（元）"),
            col("order_cnt", "bigint", desc="支付订单数"),
            col("pay_success_rate", "double", desc="支付成功率"),
            col("unique_buyers", "bigint", desc="下单用户数"),
        ],
    })

    assets["bi.trade_daily_dashboard"] = catalog.create_asset(db, now, admin, {
        "namespace": "bi.trade_daily_dashboard", "kind": "dashboard", "domain": "trade",
        "owner": "bi-team", "steward": "chen.hao", "tier": "medium",
        "description": "交易日报看板（Superset），数据源为 ads.ads_trade_daily，每日 07:00 刷新。",
        "tags": ["bi", "dashboard"],
    })

    assets["ads.experiment_scratch"] = catalog.create_asset(db, now, admin, {
        "namespace": "ads.experiment_scratch", "kind": "table", "domain": "growth",
        "owner": "growth-lab", "steward": "", "tier": "medium",
        "description": "增长实验临时分析表，尚未登记 schema，等待实验负责人补齐元数据。",
        "tags": ["ads", "experiment"],
    })

    assets["risk.risk_user_features"] = catalog.create_asset(db, now, admin, {
        "namespace": "risk.risk_user_features", "kind": "table", "domain": "risk",
        "owner": "risk-team", "steward": "", "tier": "critical",
        "description": "风控用户特征表：设备、IP、历史逾期与收入特征，供实时风控规则与模型使用。",
        "tags": ["risk", "feature"],
        "columns": [
            col("user_id", "bigint", nullable=False, desc="用户 ID"),
            col("client_ip", "string", desc="最近登录 IP", sens=2, tags=["pii.ip"]),
            col("device_id", "string", desc="设备指纹 ID"),
            col("income", "decimal", desc="申报收入（元）", sens=2, tags=["financial.income"]),
            col("overdue_days", "int", desc="历史最大逾期天数"),
            col("risk_score", "double", desc="风控综合分（0-100）"),
        ],
    })

    # -- 血缘边 ------------------------------------------------------------
    job_dwd = "dwd_order_detail_daily"
    edges_spec = [
        ("ods.orders", "order_id", "dwd.dwd_order_detail", "order_id", "copy", job_dwd),
        ("ods.orders", "user_id", "dwd.dwd_order_detail", "user_id", "copy", job_dwd),
        ("ods.orders", "shop_id", "dwd.dwd_order_detail", "shop_id", "copy", job_dwd),
        ("ods.orders", "pay_amount", "dwd.dwd_order_detail", "pay_amount", "copy", job_dwd),
        ("ods.orders", "order_status", "dwd.dwd_order_detail", "order_status", "copy", job_dwd),
        ("ods.orders", "created_at", "dwd.dwd_order_detail", "created_at", "copy", job_dwd),
        ("ods.order_items", "sku_id", "dwd.dwd_order_detail", "sku_id", "join", job_dwd),
        ("ods.order_items", "quantity", "dwd.dwd_order_detail", "quantity", "join", job_dwd),
        ("ods.users", "email", "dwd.dwd_order_detail", "user_email", "join", job_dwd),
        ("ods.payments", "pay_channel", "dwd.dwd_order_detail", "pay_channel", "join", job_dwd),
        # dim_user
        ("ods.users", "user_id", "dwd.dim_user", "user_id", "copy", "dim_user_daily"),
        ("ods.users", "username", "dwd.dim_user", "username", "copy", "dim_user_daily"),
        ("ods.users", "email", "dwd.dim_user", "email", "copy", "dim_user_daily"),
        ("ods.users", "phone", "dwd.dim_user", "phone", "copy", "dim_user_daily"),
        ("ods.users", "full_name", "dwd.dim_user", "full_name", "copy", "dim_user_daily"),
        ("ods.users", "birth_date", "dwd.dim_user", "birth_date", "copy", "dim_user_daily"),
        ("ods.users", "register_channel", "dwd.dim_user", "register_channel", "copy", "dim_user_daily"),
        ("ods.user_profile_v1", "tag_score", "dwd.dim_user", "legacy_tag_score", "derive", "dim_user_backfill"),
        # dws
        ("dwd.dwd_order_detail", "user_id", "dws.dws_user_order_1d", "user_id", "aggregate", "dws_user_order_1d_daily"),
        ("dwd.dwd_order_detail", "user_email", "dws.dws_user_order_1d", "user_email", "copy", "dws_user_order_1d_daily"),
        ("dwd.dwd_order_detail", "order_id", "dws.dws_user_order_1d", "order_cnt", "aggregate", "dws_user_order_1d_daily"),
        ("dwd.dwd_order_detail", "pay_amount", "dws.dws_user_order_1d", "pay_total", "aggregate", "dws_user_order_1d_daily"),
        ("dwd.dwd_order_detail", "created_at", "dws.dws_user_order_1d", "last_order_at", "aggregate", "dws_user_order_1d_daily"),
        # ads
        ("dwd.dwd_order_detail", "pay_amount", "ads.ads_trade_daily", "gmv", "aggregate", "ads_trade_daily_daily"),
        ("dwd.dwd_order_detail", "order_id", "ads.ads_trade_daily", "order_cnt", "aggregate", "ads_trade_daily_daily"),
        ("dwd.dwd_order_detail", "order_status", "ads.ads_trade_daily", "pay_success_rate", "aggregate", "ads_trade_daily_daily"),
        ("dwd.dwd_order_detail", "user_id", "ads.ads_trade_daily", "unique_buyers", "aggregate", "ads_trade_daily_daily"),
        ("dws.dws_user_order_1d", "order_cnt", "ads.ads_trade_daily", "order_cnt", "aggregate", "ads_trade_daily_daily"),
        # recon
        ("ods.payments", "payment_id", "finance.dwd_payment_recon", "payment_id", "copy", "finance_recon_daily"),
        ("ods.payments", "order_id", "finance.dwd_payment_recon", "order_id", "copy", "finance_recon_daily"),
        ("ods.payments", "pay_channel", "finance.dwd_payment_recon", "pay_channel", "copy", "finance_recon_daily"),
        ("ods.payments", "pay_amount", "finance.dwd_payment_recon", "pay_amount", "copy", "finance_recon_daily"),
        ("ods.payments", "bank_card_no", "finance.dwd_payment_recon", "bank_card_no", "copy", "finance_recon_daily"),
        ("ods.payments", "paid_at", "finance.dwd_payment_recon", "paid_at", "copy", "finance_recon_daily"),
        # risk
        ("ods.users", "user_id", "risk.risk_user_features", "user_id", "join", "risk_feature_build"),
        # dashboard（资产级边）
        ("ads.ads_trade_daily", "", "bi.trade_daily_dashboard", "", "copy", "superset_refresh"),
    ]
    by_ns = {
        row["namespace"]: row["id"]
        for row in db.query("SELECT id, namespace FROM assets")
    }
    edge_count = 0
    for src_ns, src_col, dst_ns, dst_col, kind, job in edges_spec:
        _, created = lineage.add_edge(
            db, now, by_ns[src_ns], by_ns[dst_ns],
            src_column=src_col, dst_column=dst_col, kind=kind, job=job, actor=admin,
        )
        edge_count += 1 if created else 0

    # -- 分类扫描 + 人工确认部分建议 ----------------------------------------
    scan = classification.scan_all(db, now, steward_lin)
    open_sugs = classification.list_suggestions(db, status="open")
    accepted = 0
    for sug in open_sugs:
        if sug["asset_id"] == assets["ods.users"]["id"] and sug["column_name"] in ("email", "phone", "id_card"):
            classification.accept_suggestion(db, now, "zhao.min", sug["id"])
            accepted += 1

    # -- 一次兼容的 schema 演进：ods.orders 新增可空列 -------------------------
    put_compat = catalog.put_schema(
        db, now, steward_lin, assets["ods.orders"]["id"],
        ods_orders_cols + [col("promo_code", "string", desc="使用的优惠券/活动码（新增可空列，向后兼容）")],
        note="新增 promo_code 列以支持活动归因分析",
    )

    # -- 一次不兼容的 schema 变更：dwd 宽表下线 user_email 与 pay_channel（待审批）--
    trimmed = [c for c in dwd_order_cols if c["name"] not in ("user_email", "pay_channel")]
    put_breaking = catalog.put_schema(
        db, now, steward_lin, assets["dwd.dwd_order_detail"]["id"], trimmed,
        note="合规整改：宽表下线 user_email（PII）与 pay_channel，下游请改读 dim_user / ods.payments",
    )

    # -- 豁免：dim_user 描述过短 -------------------------------------------
    waiver = governance.create_waiver(
        db, now, admin, assets["dwd.dim_user"]["id"], "missing_description",
        "历史命名规范遗留，已排期 Q1 补全字段级业务说明",
        ttl_seconds=30 * 24 * 3600,
    )

    gov = governance.evaluate(db, now)
    return {
        "assets": int(db.scalar("SELECT COUNT(*) FROM assets", default=0)),
        "edges": edge_count,
        "schema_versions": int(db.scalar("SELECT COUNT(*) FROM schema_versions", default=0)),
        "classification": {"created": scan["suggestions_created"], "accepted": accepted, "open": len(classification.list_suggestions(db, status="open"))},
        "compatible_change": {"applied": put_compat["applied"], "version": put_compat["version"]},
        "pending_change": {
            "id": put_breaking["pending_change"]["id"] if put_breaking.get("pending_change") else None,
            "asset": "dwd.dwd_order_detail",
            "violations": [v["kind"] + ":" + v["column"] for v in put_breaking["violations"]],
            "impacted_assets": put_breaking["pending_change"]["impact"]["total_assets"] if put_breaking.get("pending_change") else 0,
        },
        "waiver": {"id": waiver["id"], "rule_id": waiver["rule_id"], "asset_id": waiver["asset_id"]},
        "governance": gov["summary"],
        "keys_file": str(keys_path),
        "token_file": settings.token_file,
    }
