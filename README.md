# Cartograph · 数据目录与元数据治理平台

> 给数仓里每一张表建一份「可查、可审、可追责」的档案：Schema 契约随提交而校验，不兼容变更必须走双人审批并附带字段级影响面，敏感字段经确定性规则扫描后由数据管家确认，治理发现实时重算并按 TTL 豁免，所有变更以事务性 Outbox 落事件，再经 HMAC 签名 Webhook 投递到下游系统。

- 技术栈：Python 3.12 · FastAPI · Uvicorn · Pydantic v2 · SQLite(WAL) · 原生 JS 单页控制台 · httpx · pytest
- 代码规模：服务端 ~6,160 行（19 个模块）· 测试 ~2,890 行（257 个用例）· 演练与压测脚本 ~730 行 · 控制台 478 行
- 运行形态：单机单进程（SQLite 持久化），也可用 Docker Compose 拉起
- 许可证：MIT

![总览面板](docs/overview.png)

---

## 1. 解决什么问题

数仓和湖仓规模上来以后，团队通常同时面临五类痛点，而它们之间是**互相牵连**的：

| 痛点 | 典型事故 | Cartograph 的做法 |
| --- | --- | --- |
| 资产散落、无人说得清 | 新人不知道 `dwd.dwd_order_detail` 是谁的、能不能改 | 统一资产目录（namespace / kind / domain / tier / lifecycle / owner / steward / tags），带分面与权重的轻量搜索引擎 |
| Schema 变更靠口头约定 | 上游删掉 `user_email`，下游报表静默返空 | 每次提交 Schema 都做规范化 + 指纹 + 兼容性判定；兼容直接发版，不兼容生成变更单，**双人原则**审批，附字段级影响面 |
| 血缘只有表级、粒度太粗 | 改动一个字段却评估整张表，噪音淹没真影响 | 列级血缘图：沿同名列或资产级边传播，带环检测、深度/状态/结果预算，列级 `impact` 直接给出受影响列与关键资产 |
| 敏感字段靠人工记忆 | 手机号、银行卡号长期没分级、没有管家 | 11 条确定性检测器（只看列名 + 类型，不碰数据）产出建议，**人工确认闭环**（接受 / 拒绝 / 调级），确认前只算「待确认发现」 |
| 治理靠运动式排查 | 规则报告过期、豁免没有到期日 | 规则**每次实时重算**，豁免带 TTL，过期自动失效；高风险发现未豁免就出现在总览与资产详情里 |

此外，所有需要通知外部的动作都通过**事务性 Outbox + 签名 Webhook** 发出：事件与业务数据同事务落库，投递走租约、fencing、指数退避、死信与重放，接收方可验签、可幂等消费。所有写操作都进**防篡改审计哈希链**，可随时校验完整性并定位到被改动的那一条。

---

## 2. 能力清单

### 2.1 目录与 Schema 契约
- 资产 CRUD：`namespace` 全局唯一（`<domain>.<table>` 风格，如 `ods.orders`），生命周期状态机 `proposed → active → deprecated → archived`（`deprecated` 可回 `active`，`archived` 为终态）。
- 乐观并发：资产更新可带 `expected_revision`，不匹配返回 409；每次写事务内同一事务递增 `catalog.revision`。
- Schema 版本化：列规范化（列名小写、类型归一、可空 / 默认值 / 注解）、单列指纹、整表指纹、`schema_versions` 不可变追加。
- 兼容性矩阵：策略 `backward` / `forward` / `full`，覆盖 `ADDED` / `DROPPED` / `RENAMED` / `TYPE_CHANGED` / `NULLABILITY_TIGHTENED` / `NULLABILITY_RELAXED` / `DEFAULT_REMOVED` / `DEFAULT_ADDED`；含类型放宽表（`int→bigint`、`float→double`、`string→text`、`date→timestamp`）。
- 不兼容变更：生成待审批变更单（一资产至多一条 `pending_approval`），自动计算**字段级影响面**；同指纹重复提交幂等返回，不同指纹返回 409；审批人不能是申请人（**四人/双人原则**）；基线版本过期时标 `stale` 并 409。
- Schema 差异：任意两个版本 `diff`，输出逐列变更、兼容性判定与原因。

### 2.2 血缘与影响分析
- 边模型：`(src_asset, dst_asset, src_column, dst_column, kind, job)`，自然键幂等，支持 `copy / derive / join / aggregate / union` 等语义。
- 写入校验：两端资产存在、列存在、禁止自环、**资产级环检测**（返回成环路径）。
- 列级传播：非空列起点只沿「同名列边」或「资产级边」传播；资产级起点按整图传播；预算 `MAX_DEPTH=8 / MAX_STATES=2000 / MAX_RESULTS=500`。
- `impact`：给出受影响资产（深度、经由列、作业、分级、生命周期）、受限字段标记，以及与变更审批联动的影响面。
- 图视图：以某资产为中心、可指定方向与深度的节点 / 边子图。

### 2.3 敏感数据分级
- 11 条确定性检测器：`email`、`phone`、`government_id`、`bank_card`、`credential`、`person_name`、`ip_address`、`address`、`birthdate`、`geo`、`income`，输出 `category`、建议敏感级（1 公开 / 2 受限 / 3 机密）、置信度与判定理由。
- 只基于**元数据**（列名模式 + 类型），不读取数据内容；同一列重复扫描不重复生成 open 建议。
- 人工确认闭环：`accept`（可改分级）/ `reject`，确认后写回列定义并记审计与事件；资产与全局均可触发扫描。

### 2.4 治理规则与豁免
- 6 条内置规则（均实时计算）：`ownership_gap`、`restricted_unowned`、`sensitive_column_unclassified`、`deprecated_with_consumers`、`schema_missing`、`missing_description`。
- 豁免：`waiver` 绑定 `(asset_id, rule_id)`，必填原因，支持 `ttl_seconds` / `expires_at`；过期自动失效；同一 `(asset, rule)` 有效豁免最多一条（部分唯一索引），重申请时自动撤销旧的过期豁免；撤销幂等。
- 发现输出：按规则、严重级、资产过滤，含 `include_waived`，并给出 `summary.by_rule / by_severity`。

### 2.5 搜索索引
- 自实现内存倒排索引：ASCII 标识符按 `_` 分段（保留整词）、CJK bigram + 单字；字段权重（名称 8.0、标签 5.0、namespace 4.0、列名 4.0…）；前缀扩展；AND 语义；命中字段回显；分面计数（`kind / domain / lifecycle / tier / owner / tag / sensitivity`），分面统计**忽略自身维度过滤**以便多选。
- **随 `catalog.revision` 缓存失效**：无写入时检索不触库，压测中 search 的 p50 稳定在 2–5 ms。
- 列名建议：`/api/search/suggest` 按查询推荐已有列名，辅助建模。

### 2.6 批量摄入与幂等
- `POST /api/ingest`：批次以 `(source, batch_id)` 唯一 + 载荷 sha256 指纹。同批同体重放返回首次结果（`replayed=true`），同批异体 409；整批在一个写事务里原子执行，中途任何一条失败整批回滚。
- 批次内新资产创建、已有资产更新 + Schema 门禁；批次内 `external_id` 去重；不允许借摄入流程改 `namespace`。
- 通用 `Idempotency-Key`：对创建资产、提交 Schema、批量摄入等写接口生效，绑定「方法 + 路径 + 请求体指纹」，同键异体 409。

### 2.7 事件、Outbox 与 Webhook 投递
- 16 类领域事件（`asset.created`、`schema.applied`、`schema.change_proposed`、`schema.change_approved`、`classification.accepted`、`governance.waiver_created`、`ingest.completed`…）；与业务写入**同事务**写入 `events`，同时按启用 Webhook 的订阅模式（精确、`*`、fnmatch）展开为 `deliveries`（事务性 Outbox）。
- 投递器：租约领取 + fencing token；租约过期可被回收（旧持有者写回 409 丢失）；指数退避 `base * 2^(attempts-1)` 封顶；超过 `max_attempts` 进入死信；死信或已投递记录可 `replay`（重置为 pending、attempts=0）；Webhook 吊销时取消未完成投递。
- 签名：`X-Cartograph-Signature: t=<unix>,v1=<hex>`，HMAC-SHA256 覆盖 `t.body`；接收方按 300 秒容忍窗口校验时间戳与签名。
- 出站安全：仅 `http/https`、禁止 URL 内 userinfo、可配 `CARTOGRAPH_WEBHOOK_ALLOWED_HOSTS` 白名单（支持 `.domain` 后缀）、默认 3 秒超时。
- 管理接口可查看投递队列、按状态过滤、单条重放；`/api/events` 可按 `after_seq` 增量拉取事件。

### 2.8 平台横切能力
- **鉴权**：API Key 只存 sha256 摘要 + 前缀，明文仅创建时返回一次；11 个作用域（`read / asset:write / schema:write / schema:approve / lineage:write / classification:write / waiver:write / webhook:admin / audit / metrics / admin`），`admin` 含 `*`；吊销立即生效。
- **限流**：进程级令牌桶（默认容量 600、300/s 补充），超限 429 + `Retry-After`。
- **体积防护**：请求体默认上限 2 MiB，超限 413。
- **审计**：写操作记录 `audit`（seq、actor、action、object_type、object_id、detail、prev_hash、hash）；哈希链从创世哈希起逐条链接，`/api/audit/verify` 返回 `ok / checked / head`，篡改后能指出首个断链位置。
- **可观测性**：`/metrics` 输出 Prometheus 文本格式（HTTP 计数、投递结果、限流、事件、资产与治理计数等）；`/healthz` 公开探活；`/api/overview` 控制台总览聚合。
- **控制台**：单页原生 JS（9 个标签：总览 / 资产 / 搜索 / 血缘影响 / 变更审批 / 治理 / 分类建议 / 事件投递 / 审计），支持 `?token=...&tab=...` 深链。

---

## 3. 架构分层

```
┌──────────────────────────────────────────────────────────────────────┐
│  接口层  api.py                                                       │
│  路由 = 参数校验 + 鉴权(Depends) + 幂等封装(_idempotent) + 序列化        │
│  / 控制台   /healthz  /metrics  /api/*                                │
├──────────────────────────────────────────────────────────────────────┤
│  领域服务层（全部可脱离 HTTP 调用，CLI / 演练 / 单测直接复用）            │
│  catalog.py      资产 · Schema 契约 · 版本 · 变更单审批 · 生命周期       │
│  schema_engine.py 规范化 · 指纹 · 差异 · 兼容性矩阵（纯函数）            │
│  lineage.py      血缘边 · 环检测 · 列级传播 · 影响面                    │
│  classification.py 确定性检测器 · 建议确认闭环                          │
│  governance.py   6 条规则实时重算 · TTL 豁免                           │
│  search.py       内存倒排索引 · 分面 · revision 缓存                   │
│  ingest.py       批量摄入 · 批次幂等 · 整批原子                         │
│  events.py       领域事件 + Outbox 展开                                │
│  webhooks.py     签名 · 投递器（租约/fencing/退避/死信/重放）            │
│  security.py     API Key · 令牌桶 · 审计哈希链 · 幂等键                 │
│  metrics.py      Prometheus 文本指标 · 总览聚合                        │
├──────────────────────────────────────────────────────────────────────┤
│  基础设施层  db.py · clock.py · errors.py · ids.py                     │
│  SQLite WAL · 线程局部连接 · per-connection PRAGMA · 进程级 RLock       │
│  BEGIN IMMEDIATE · 可嵌套写事务 · catalog.revision 同事务递增            │
└──────────────────────────────────────────────────────────────────────┘
```

更详细的数据模型、兼容矩阵、投递状态机、事务边界与取舍见 [docs/architecture.md](docs/architecture.md)。

### 目录结构

```
cartograph/
├─ src/cartograph/
│  ├─ api.py              FastAPI 应用工厂、Settings、路由与后台投递线程
│  ├─ catalog.py          资产 / Schema 版本 / 变更单
│  ├─ schema_engine.py    Schema 规范化、指纹、diff、兼容性判定（纯函数）
│  ├─ lineage.py          列级血缘与影响面
│  ├─ classification.py   敏感字段检测与人工确认
│  ├─ governance.py       治理规则与豁免
│  ├─ search.py           倒排索引与分面
│  ├─ ingest.py           批量摄入（批次幂等、整批原子）
│  ├─ events.py           领域事件与 Outbox 展开
│  ├─ webhooks.py         Webhook 签名与投递器
│  ├─ security.py         API Key / 令牌桶 / 审计链 / 幂等键
│  ├─ metrics.py          Prometheus 指标与总览
│  ├─ seed.py             演示数据（电商数仓 13 资产 / 36 血缘边）
│  ├─ cli.py              serve / seed / verify
│  ├─ db.py clock.py errors.py ids.py
│  └─ static/index.html   单页控制台
├─ tests/                 257 个 pytest 用例（11 个测试模块）
├─ scripts/scenarios.py   15 个端到端演练场景（进程内 ASGI + 本地 HTTP Sink）
├─ scripts/bench.py       HTTP 压测（总览 / 搜索 / 治理 / 资产详情 / 影响面）
├─ docs/                  架构说明与 9 张控制台截图
├─ Dockerfile · docker-compose.yml · Makefile · pyproject.toml
└─ README.md
```

---

## 4. 关键技术取舍

| 决策 | 取舍理由 | 代价 / 边界 |
| --- | --- | --- |
| **SQLite + 进程级写锁 + 线程局部连接** | 单二进制可运行、事务边界清爽；写事务用 `BEGIN IMMEDIATE` + 进程内 RLock 串行化，避免 SQLite busy 退避把 p99 拉爆；`synchronous=NORMAL` 逐连接设置 | 只适合单进程部署；多实例需换 PostgreSQL 并把 RLock 换成数据库行锁 / advisory lock |
| **路由薄、服务厚** | 所有业务能力在领域模块，HTTP 只是薄壳；演练脚本与单元测试可以直接驱动服务层，不依赖 TestClient | 需要自己维护请求模型到服务入参的映射 |
| **Schema 兼容性用显式矩阵而非猜测** | 每种变更明确回答「backward / forward 是否通过」并给出中文原因；不可判定类型不放宽 | 类型归一表是保守白名单，新类型需显式加入 |
| **不兼容变更必须双人审批 + 基线版本校验** | 申请人不能自批；审批时若基线版本已前进则标 `stale` 并拒绝，防止基于旧版本的批准落地 | 演示/自动化场景需要两个密钥（seed 提供 `lin.wei` 与 `zhao.min`） |
| **血缘列级传播：「同名列或资产级边」** | 纯列级图会漏掉 join/聚合后的改名，纯资产级又太粗；混合规则兼顾精度与可达性 | 列改名后需显式补列级边，否则按整资产传播 |
| **确定性敏感检测，不做模型推断** | 可解释、可测试、可复现；检测器仅看列名 + 类型，不接触数据，避免二次泄露；人工确认后才算数 | 对命名不规范但内容敏感的列会漏报，需靠人工标注兜底 |
| **治理发现实时重算 + 豁免 TTL** | 不存「陈旧报告」；豁免自动过期，不会变成永久免死金牌；部分唯一索引保证 (asset, rule) 只有一个有效豁免 | 资产/发现规模极大时需改增量物化与索引（当前 13–数千资产规模实测算快） |
| **搜索索引随 revision 失效** | 索引常驻内存，按 `catalog.revision` 判断是否需要重建；读多写少场景下搜索几乎零开销 | 每次写入后首次搜索触发全量重建；超大目录需改增量段式索引 |
| **Outbox 复用 `deliveries` 表** | 事件与投递在同一事务产生，避免双写不一致；事件本身保留供 `/api/events` 增量消费 | 投递记录与事件表同库增长，需要按保留策略清理（当前未做自动清理） |
| **投递器租约 + fencing + 领取时扣减 attempts** | 多 worker 并发安全；旧持有者迟到写回被拒绝；`attempts` 在领取时扣减，崩溃也计入重试上限，避免毒消息无限重投 | 退避期内不会提前重试；重放会重置状态为 pending |
| **审计哈希链直接对落库字符串哈希** | 避免「重建 JSON」时浮点/键序漂移导致误报；每行 `prev_hash` 指向上一行 `hash` | 需要顺序写（已在写锁事务内完成）；校验发现断链只能定位，不能自动修复 |
| **幂等键绑定请求体指纹** | 同键同体返回首次响应，同键异体 409，避免「拿旧键发新请求」被静默吞掉 | 幂等记录不自动过期（当前无 TTL，需要时加清理任务） |
| **单进程单进程令牌桶** | 轻量、可预测；压测时通过环境变量调高阈值 | 多实例限流需集中式配额（当前不提供） |

---

## 5. 快速开始

### 5.1 本地运行

环境要求：Python 3.10+（推荐 3.12）。

```bash
# 1) 安装（本地开发建议用虚拟环境）
python -m venv .venv
.venv/Scripts/python -m pip install --proxy "" -e ".[dev]"   # Windows
# .venv/bin/python -m pip install -e ".[dev]"                # Linux / macOS

# 2) 写入演示数据（会生成 data/cartograph.db、data/admin.token、data/demo_keys.json）
.venv/Scripts/python -m cartograph.cli seed

# 3) 启动服务（Ctrl+C 停止）
.venv/Scripts/python -m cartograph.cli serve --host 127.0.0.1 --port 8080
```

启动后：
- 控制台：<http://127.0.0.1:8080/> ，把 `data/admin.token` 的内容粘进右上角输入框，或直接访问 `http://127.0.0.1:8080/?token=<令牌>&tab=overview`
- 健康检查：`GET /healthz`（公开）
- OpenAPI 文档：FastAPI 自动生成于 `/docs`（接口列表以本文第 8 节为准）
- 首次启动若 `data/admin.token` 不存在会自动创建 `bootstrap-admin` 密钥并写入该文件（明文只在文件里，库里只存 sha256 摘要）

也可以用 `make`（Makefile 会按系统选择 `.venv/Scripts/python.exe` 或 `.venv/bin/python`）：

```bash
make install     # 建 venv 并安装
make seed        # 演示数据
make serve       # 启动 127.0.0.1:8080
make test        # pytest
make lint        # pyflakes
make scenarios   # 15 个端到端演练
make bench       # 需先 make serve；对运行中的服务压测
```

### 5.2 Docker 部署

```bash
docker build -t cartograph-catalog:1.0.0 .
docker run --rm -p 8080:8080 -v cartograph-data:/data cartograph-catalog:1.0.0
# 或者
docker compose up -d --build
docker compose exec cartograph python -m cartograph.cli seed   # 可选：写入演示数据
```

镜像基于 `python:3.12-slim`，以非 root 用户 `cartograph` 运行，数据落在 `/data` 卷，暴露 8080 端口，内置 `/healthz` 健康检查。

> **如实说明**：当前构建环境没有 Docker，镜像与 compose 未在容器里实跑；`Dockerfile` 的安装路径按 `pyproject.toml` 的 `package-data = ["static/*"]` 编写，建议在有 Docker 的机器上首次执行 `docker compose up -d --build` 验证。

### 5.3 命令行

```bash
python -m cartograph.cli serve   [--host 127.0.0.1] [--port 8080] [--db data/cartograph.db]
                                  [--token-file data/admin.token] [--no-worker] [--log-level info]
python -m cartograph.cli seed    [--db ...] [--token-file ...]
python -m cartograph.cli verify  [--db ...]
```

`verify` 输出审计链校验结果、各表行数、待审批变更数、治理发现汇总与 `revision`。在演示数据上的实际输出节选：

```json
{
  "db": "data/cartograph.db",
  "audit": {"ok": true, "checked": 81, "head": "60db8cc2...0417"},
  "counts": {"assets": 13, "columns": 82, "schema_versions": 12, "schema_changes": 1,
             "lineage_edges": 36, "classification_suggestions": 8, "waivers": 1,
             "events": 70, "webhooks": 0, "deliveries": 0, "audit": 81},
  "pending_changes": 1,
  "governance": {"total": 10, "unwaived": 9, "waived": 1,
                 "by_rule": {"ownership_gap": 3, "restricted_unowned": 2,
                             "sensitive_column_unclassified": 2, "schema_missing": 1,
                             "deprecated_with_consumers": 1}},
  "revision": 58
}
```

---

## 6. 演示数据与演练

### 6.1 `seed` 写了什么

演示库模拟一个电商数仓，共 **13 个资产**（`ods.orders`、`ods.order_items`、`ods.users`、`ods.payments`、`ods.user_profile_v1`（已下线）、`dwd.dwd_order_detail`、`dwd.dim_user`、`dws.dws_user_order_1d`、`ads.ads_trade_daily`、`ads.experiment_scratch`、`bi.trade_daily_dashboard`（dashboard）、`finance.dwd_payment_recon`、`risk.risk_user_features` 等）、**36 条血缘边**、**12 个 Schema 版本**：

- 三个具名密钥：`bootstrap-admin`（`*`，写入 `data/admin.token`）、`lin.wei`（数据写入 + 提变更）、`zhao.min`（审批 + 审计 + 指标 + Webhook 管理），明文写入 `data/demo_keys.json`；
- `ods.orders` 一次兼容演进（新增可空列 `promo_code` → v2）；
- `dwd.dwd_order_detail` 一次不兼容演进（删除 `user_email`、`pay_channel`）→ 生成待审批变更单，并附带下游 `dws.dws_user_order_1d` 的受影响列；
- 分类扫描产出 8 条建议，接受 3 条，剩 5 条待确认；
- `dwd.dim_user` 的「描述过短」发现申请了一条 30 天 TTL 豁免；
- 总计 10 条治理发现，未豁免 9 条。

### 6.2 控制台

| 总览 | 变更审批 |
| --- | --- |
| ![总览](docs/overview.png) | ![变更审批](docs/changes.png) |

| 搜索分面 | 血缘影响 |
| --- | --- |
| ![搜索](docs/search.png) | ![血缘影响](docs/lineage.png) |

其余面板截图见 `docs/`：`assets.png`、`governance.png`、`classification.png`、`deliveries.png`、`audit.png`。

### 6.3 端到端演练（`scripts/scenarios.py`）

演练脚本进程内拉起 ASGI 应用（注入 `ManualClock` 控制时间），并启动一个本地 HTTP Sink 作为 Webhook 接收端校验真实 HMAC 签名。共 **15 个场景**，当前结果 `15 passed, 0 failed`（写入 `data/scenarios.json`）：

| # | 场景 | 验证要点 |
| --- | --- | --- |
| 01 | 生命周期与乐观锁 | 合法迁移生效，非法迁移被拒；`expected_revision` 过期返回 409 |
| 02 | 兼容 Schema 演进 | 可空列新增 / 类型放宽直接生成新版本，事件与审计齐全 |
| 03 | 不兼容变更审批与 stale | 删列生成待审批单与影响面；申请人自批被拒；他人批准后生效或基线过期标 stale |
| 04 | 批量摄入幂等与回滚 | 同批同行重放 `replayed=true`；同批异体 409；坏行导致整批回滚 |
| 05 | 血缘成环与列级精度 | 成环写边被拒并返回环路；列级传播只沿同名列或资产级边；影响面精确到列 |
| 06 | 分类扫描到治理收敛 | 扫描出建议 → 接受 → 发现消失；拒绝不再复现；治理条目数变化符合预期 |
| 07 | 豁免到期 | 申请豁免后发现被压制；推进时钟过期后自动恢复为未豁免；重申请成功 |
| 08 | Webhook 真实签名投递 | 事件同事务入 Outbox；后台投递到本地 Sink；签名与时间戳校验通过；投递结果回写 |
| 09 | 重试退避死信重放 | Sink 返回 500 / 连接拒绝 → 指数退避重试 → 达上限进死信 → 修复后重放成功 |
| 10 | 租约回收与 fencing | 租约过期被回收再领取；旧持有者回写被拒；不会重复投递 |
| 11 | 幂等键与最小权限 | 同键同体返回首次响应、异体 409；缺作用域 403；撤销密钥后 401 |
| 12 | 审计链篡改定位 | 直接改库中一条审计记录后 `verify` 返回 `ok=false` 并指向断链 seq；恢复后 `ok=true` |
| 13 | 并发写入唯一胜者 | 多线程用同一 `expected_revision` 更新资产，仅 1 个成功，其余 409 |
| 14 | 搜索分面与缓存失效 | 查询命中字段与分面计数正确；写入后缓存失效、结果更新；前缀扩展生效 |
| 15 | 限流与体积防护 | 超令牌桶返回 429 + `Retry-After`；超请求体上限返回 413 |

---

## 7. 测试与压测结果

### 7.1 单元 / 集成测试

```bash
.venv/Scripts/python -m pytest tests
# 257 passed, 1 warning in 9.29s
.venv/Scripts/python -m pyflakes src tests scripts
# 无输出（退出码 0）
```

| 测试模块 | 覆盖内容 |
| --- | --- |
| `test_schema_engine.py` | 规范化、指纹、diff、兼容矩阵各分支与策略组合 |
| `test_catalog.py` | 资产创建 / 更新 / 乐观锁、生命周期、Schema 版本、变更单审批、stale |
| `test_lineage.py` | 边校验、环检测、列级传播、影响面、预算上限 |
| `test_classification.py` | 11 个检测器、去重、接受 / 拒绝闭环 |
| `test_governance.py` | 6 条规则、豁免 TTL、重申请、撤销幂等 |
| `test_search.py` | 分词、权重、前缀、分面、缓存失效、建议 |
| `test_events_webhooks.py` | 事件展开、订阅匹配、签名校验、投递状态机、退避、死信、重放、租约回收 |
| `test_ingest.py` | 批次幂等、异体冲突、原子回滚、内置 Schema 门禁 |
| `test_security.py` | Key 摘要、作用域、令牌桶、审计链、幂等键、体积限制 |
| `test_api.py` | 关键 HTTP 链路、错误码、鉴权、幂等、控制台与指标 |

### 7.2 HTTP 基础压测（`scripts/bench.py`）

环境：Windows，单进程 Uvicorn，演示库（13 资产 / 36 边 / 70 事件），令牌桶阈值调高（避免自打 429），并发 1/4/8/16，每组 3 秒；每组请求在 6 个读接口上轮转：`/api/overview`、`/api/search?q=order`、`/api/governance/findings`、`/api/assets/{id}`（×2）、`/api/assets/{id}/impact`。

| 并发 | 吞吐 (req/s) | p50 (ms) | p95 (ms) | p99 (ms) | 错误数 |
| --- | --- | --- | --- | --- | --- |
| 1 | 443.1 | 2.11 | 3.44 | 4.16 | 0 |
| 4 | 255.9 | 17.72 | 22.75 | 24.76 | 0 |
| 8 | 205.0 | 44.71 | 57.35 | 63.64 | 0 |
| 16 | 200.5 | 90.83 | 118.24 | 129.50 | 0 |

单接口分位延迟（并发 8 时）：

| 接口 | 请求数 | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- |
| `search` | 106 | 3.54 | 6.65 | 6.88 |
| `lineage_impact` | 106 | 38.45 | 47.09 | 50.65 |
| `governance/findings` | 106 | 45.43 | 53.41 | 61.17 |
| `assets/{id}` | 106 | 47.73 | 59.25 | 65.50 |
| `overview` | 106 | 51.55 | 63.20 | 65.07 |

**怎么读这组数据（如实说明）**：
- 吞吐随并发上升而下降、延迟近似线性上升，是 **Python 单进程 GIL + 每请求多段 SQLite 读取**的典型饱和曲线，不是锁竞争死锁；本项目的部署定位就是单进程元数据控制面，扩容方式是前置多进程（每进程独立库或多进程只读 + 单写者），架构上尚未做多实例共享存储。
- `search` 延迟比其它接口低一个数量级，是因为内存索引随 `catalog.revision` 缓存，读请求不触库；其余接口（总览、治理发现、资产详情、影响面）为保证「实时正确」每次实时聚合/重算，换来的是**无陈旧数据**。
- 复现：`make serve` 后另开终端 `make bench`，明细写入 `data/bench.json`。

---

## 8. API 文档

鉴权：除 `/healthz` 与 `/` 外全部接口需要 `Authorization: Bearer <token>`。作用域不足返回 403，令牌无效/吊销返回 401，被限流返回 429，请求体超限返回 413。大多数写接口支持 `Idempotency-Key` 请求头。

### 8.1 基础

| 方法 | 路径 | 作用域 | 说明 |
| --- | --- | --- | --- |
| GET | `/healthz` | 公开 | 存活检查，返回 `revision` 与 worker 是否在跑 |
| GET | `/` | 公开 | 单页控制台 HTML |
| GET | `/metrics` | `metrics` | Prometheus 文本指标 |

### 8.2 密钥

| 方法 | 路径 | 作用域 | 说明 |
| --- | --- | --- | --- |
| POST | `/api/keys` | `admin` | 创建 API Key，`{name, scopes}`，明文仅此一次返回 |
| GET | `/api/keys` | `admin` | 列出密钥（不含明文与摘要） |
| DELETE | `/api/keys/{key_id}` | `admin` | 吊销密钥（幂等） |

### 8.3 资产与 Schema

| 方法 | 路径 | 作用域 | 说明 |
| --- | --- | --- | --- |
| POST | `/api/assets` | `asset:write` | 创建资产；`namespace` 必填且唯一；可同时给 `columns` 建立 v1 |
| GET | `/api/assets` | `read` | 列表，支持 `kind/domain/lifecycle/tier/owner/tag/limit/offset` |
| GET | `/api/assets/{id}` | `read` | 详情：列、版本列表、待审批变更、血缘摘要、治理发现 |
| PATCH | `/api/assets/{id}` | `asset:write` | 部分更新；可带 `expected_revision` 做乐观锁 |
| PUT | `/api/assets/{id}/schema` | `schema:write` | 提交列定义 `{columns, note?, expected_version?}`；兼容则发新版本，不兼容返回待审批变更单 |
| GET | `/api/assets/{id}/schema/versions` | `read` | 版本历史 |
| GET | `/api/assets/{id}/schema/versions/{v}` | `read` | 指定版本详情 |
| GET | `/api/assets/{id}/schema/diff?from=a&to=b` | `read` | 两版本差异与兼容性判定 |

Schema 提交结果的三条路径：
- `applied`：首次建版本、内容不变（仅注解更新）或兼容演进 → 直接生效并记 `schema.applied`；
- `pending_approval`：不兼容 → 生成/返回变更单；同指纹重复提交幂等，不同指纹 409；
- 错误：`expected_version` 过期 409。

### 8.4 变更单

| 方法 | 路径 | 作用域 | 说明 |
| --- | --- | --- | --- |
| GET | `/api/changes` | `read` | 列表，可按 `status/asset_id` 过滤 |
| GET | `/api/changes/{id}` | `read` | 详情：差异、影响面、审批记录 |
| POST | `/api/changes/{id}/approve` | `schema:approve` | 批准 `{comment}`；申请人自批 403；基线过期 409 并标 `stale` |
| POST | `/api/changes/{id}/reject` | `schema:approve` | 驳回 `{comment}` |

### 8.5 血缘

| 方法 | 路径 | 作用域 | 说明 |
| --- | --- | --- | --- |
| POST | `/api/lineage/edges` | `lineage:write` | 新增边 `{src_asset, dst_asset, src_column?, dst_column?, kind?, job?}`；重复自然键幂等返回 200+`created=false` |
| GET | `/api/lineage/edges?asset_id=` | `read` | 列边 |
| DELETE | `/api/lineage/edges/{id}` | `lineage:write` | 删边 |
| GET | `/api/assets/{id}/lineage?depth=3&direction=both` | `read` | 中心子图 |
| GET | `/api/assets/{id}/impact?column=&direction=downstream&depth=6` | `read` | 影响面分析 |

### 8.6 分类

| 方法 | 路径 | 作用域 | 说明 |
| --- | --- | --- | --- |
| POST | `/api/assets/{id}/classification/scan` | `classification:write` | 扫描单资产 |
| POST | `/api/classification/scan` | `classification:write` | 全量扫描，可传 `{asset_ids?: [...]}` |
| GET | `/api/classification/suggestions?asset_id=&status=open&limit=200` | `read` | 建议列表 |
| POST | `/api/classification/suggestions/{id}/accept` | `classification:write` | 接受，可传 `{sensitivity?}` 调整分级 |
| POST | `/api/classification/suggestions/{id}/reject` | `classification:write` | 拒绝 |

### 8.7 治理

| 方法 | 路径 | 作用域 | 说明 |
| --- | --- | --- | --- |
| GET | `/api/governance/rules` | `read` | 规则目录 |
| GET | `/api/governance/findings?asset_id=&rule_id=&severity=&include_waived=` | `read` | 实时发现与汇总 |
| POST | `/api/governance/waivers` | `waiver:write` | 申请豁免 `{asset_id, rule_id, reason, expires_at? \\| ttl_seconds?}` |
| GET | `/api/governance/waivers?asset_id=&include_inactive=` | `read` | 豁免列表 |
| POST | `/api/governance/waivers/{id}/revoke` | `waiver:write` | 撤销豁免（幂等） |

### 8.8 搜索

| 方法 | 路径 | 作用域 | 说明 |
| --- | --- | --- | --- |
| GET | `/api/search?q=&kind=&domain=&lifecycle=&tier=&owner=&tag=&sensitivity=&limit=20&offset=0` | `read` | 检索 + 分面；返回 `items / total / facets`，`items` 含 `score / matched_fields` |
| GET | `/api/search/suggest?q=&limit=5` | `read` | 列名补全建议 |
| GET | `/api/search/stats` | `read` | 索引统计（文档数、词项数、缓存 revision） |

### 8.9 Webhook 与投递

| 方法 | 路径 | 作用域 | 说明 |
| --- | --- | --- | --- |
| POST | `/api/webhooks` | `webhook:admin` | 注册 `{url, events?, secret?, description?}`；`events` 省略默认 `[\"*\"]`，空列表非法 |
| GET | `/api/webhooks?include_revoked=` | `webhook:admin` | 列表 |
| DELETE | `/api/webhooks/{id}` | `webhook:admin` | 吊销并取消未完成投递 |
| GET | `/api/webhooks/deliveries?webhook_id=&state=&limit=50` | `webhook:admin` | 投递归档 |
| GET | `/api/webhooks/deliveries/{id}` | `webhook:admin` | 单条详情（含响应码、尝试次数、下次重试时间） |
| POST | `/api/webhooks/deliveries/{id}/replay` | `webhook:admin` | 重放（pending 状态重新入队） |

Webhook 事件订阅支持精确类型（`schema.applied`）、`*` 和 fnmatch 通配（`schema.*`）。投递请求头：`X-Cartograph-Signature`（`t=<unix>,v1=<hex>`）、`X-Cartograph-Event`（事件类型）、`X-Cartograph-Event-Id`、`X-Cartograph-Delivery`（投递 ID）、`X-Cartograph-Attempt`；接收端应验签并按事件 / 投递 ID 做幂等。

### 8.10 事件、审计、总览、摄入

| 方法 | 路径 | 作用域 | 说明 |
| --- | --- | --- | --- |
| GET | `/api/events?after_seq=0&limit=50&type=` | `read` | 按 seq 增量拉事件 |
| GET | `/api/audit?limit=50&action=&object_type=&object_id=&actor=` | `audit` | 审计记录（倒序） |
| GET | `/api/audit/verify` | `audit` | 校验哈希链：通过返回 `{ok, checked, head}`；断链返回 `{ok: false, broken_at, checked}`（首个断链 seq） |
| GET | `/api/overview` | `read` | 总览聚合：资产 / 版本 / 待审批 / 治理 / 建议 / 血缘边 / 投递 / 事件 / 审计 |
| POST | `/api/ingest` | `asset:write` + `schema:write` | 批量摄入 `{source, batch_id, assets:[...]}` |

### 8.11 错误格式

统一为：

```json
{"error": "conflict", "message": "资产 revision 已过期", "detail": {"expected": 3, "actual": 4}}
```

常见错误码：`unauthorized(401)`、`forbidden(403)`、`not_found(404)`、`conflict(409)`、`invalid(422)`、`rate_limited(429，带 Retry-After)`、`payload_too_large(413)`。

---

## 9. 配置项（环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `CARTOGRAPH_DB` | `data/cartograph.db` | SQLite 路径 |
| `CARTOGRAPH_TOKEN_FILE` | `data/admin.token` | 引导管理员令牌文件 |
| `CARTOGRAPH_WORKER` | `1` | 是否启动后台 Webhook 投递线程 |
| `CARTOGRAPH_WORKER_INTERVAL` | `0.3` | 投递轮询间隔（秒） |
| `CARTOGRAPH_RATE_CAPACITY` | `600` | 令牌桶容量 |
| `CARTOGRAPH_RATE_REFILL` | `300` | 令牌桶每秒补充 |
| `CARTOGRAPH_MAX_BODY_BYTES` | `2097152` | 请求体上限（字节） |
| `CARTOGRAPH_DELIVERY_LEASE` | `30` | 投递租约（秒） |
| `CARTOGRAPH_DELIVERY_MAX_ATTEMPTS` | `5` | 最大投递尝试次数 |
| `CARTOGRAPH_DELIVERY_BACKOFF_BASE` | `2.0` | 退避基数（秒） |
| `CARTOGRAPH_DELIVERY_BACKOFF_CAP` | `300` | 退避封顶（秒） |
| `CARTOGRAPH_DELIVERY_TIMEOUT` | `3.0` | 单次投递超时（秒） |
| `CARTOGRAPH_WEBHOOK_ALLOWED_HOSTS` | 空（不限制） | 出站主机白名单，逗号分隔，支持 `.example.com` 后缀 |

---

## 10. 已知限制与后续方向

- **单进程部署**：SQLite + 进程内写锁与令牌桶面向单机控制面；多实例需要共享数据库并把写锁/限流改为集中式。
- **容器未实跑**：当前环境无 Docker，`Dockerfile` 与 `docker-compose.yml` 未在容器中执行验证。
- **搜索索引全量重建**：每次写入后的首次搜索重建内存索引；目录规模到十万级需改为段式增量索引。
- **敏感检测只基于元数据**：不采样数据内容，命名不规范时依赖人工标注；未做字段级访问控制与脱敏执行（那是数据面产品的职责）。
- **血缘为显式边**：不自动解析 SQL 产出边；成环检测在资产级完成，列级环未单独检测。
- **幂等记录与事件/投递无自动保留策略**：需要周期性清理时目前需外部脚本或后续加 Sweeper。
- **审计链单链**：高写入量下单链顺序写是已接受的瓶颈；`verify` 只做定位不做自动修复。
- **Webhook 投递为至少一次**：接收端需按投递/事件 ID 做幂等；无死信重投的人工审批门。

后续可扩展方向：多实例共享 PostgreSQL 后端、增量搜索索引、SQL 解析自动产出血缘、按资产分级的访问审批流、OpenAPI 客户端生成与更多导出格式。

---

## 11. 许可

MIT License。
