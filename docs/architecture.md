# Cartograph 架构说明

本文说明 Cartograph 的边界、分层、数据模型、关键流程与设计取舍；运行方式与完整 API 列表见根目录 [README.md](../README.md)。

---

## 1. 定位与边界

Cartograph 是一个**元数据控制面**：它管理的是「数仓里有哪些资产、它们的结构与契约是什么、谁在生产谁在消费、哪些列敏感、有哪些治理缺口、变更是否被允许」。它**不**搬运数据、不执行查询、不做脱敏计算。

```
生产者（调度/建模/采集） ──摄入/提交 Schema/写血缘──▶  Cartograph  ──事件/Webhook──▶  下游系统
数据管家/治理方         ──扫描/审批/豁免/检索────▶   (目录·契约·血缘·治理)  ──控制台────▶  人
```

核心不变量：

1. **契约先于变更**：任何不兼容的 Schema 变更都不能静默生效，必须生成变更单、经过非申请人审批，且审批时基线版本未过期。
2. **风险可见**：敏感字段在被人工确认前只是「待确认建议」，确认后成为治理规则的输入；发现实时重算，豁免有到期日。
3. **事件不丢**：每一次领域写入与它的领域事件、投递任务在同一数据库事务内提交（事务性 Outbox）。
4. **写操作可追责**：所有写操作进入审计哈希链，可通过校验定位断链位置。
5. **外部调用可控**：出站 Webhook 走签名、超时、主机白名单、租约与退避，不阻塞 API 请求线程。

---

## 2. 总体架构

```mermaid
flowchart TB
    subgraph Client["接入层"]
        UI["单页控制台 (static/index.html)"]
        API_CLIENT["API 调用方 / 采集器 / 调度器"]
    end

    subgraph HTTP["接口层 api.py"]
        MW["中间件: 体积限制 + 指标计数"]
        AUTH["authenticate: Bearer → Principal → 令牌桶"]
        IDEM["_idempotent: Idempotency-Key 封装"]
        ROUTES["/api/* 路由"]
    end

    subgraph Domain["领域服务层（无 HTTP 依赖）"]
        CAT["catalog 资产/Schema/变更单"]
        SCH["schema_engine 规范化·指纹·兼容矩阵"]
        LIN["lineage 列级血缘·环检测·影响面"]
        CLS["classification 检测器·建议闭环"]
        GOV["governance 规则重算·TTL 豁免"]
        SRCH["search 倒排索引·分面·revision 缓存"]
        ING["ingest 批量摄入·批次幂等"]
        EVT["events 领域事件 + Outbox 展开"]
        WH["webhooks 签名·Dispatcher"]
        SEC["security Key·令牌桶·审计链·幂等键"]
    end

    subgraph Infra["基础设施层"]
        DB["db.py SQLite WAL · 可嵌套写事务 · revision"]
        CLK["clock.py Clock / ManualClock"]
        MET["metrics 内存计数器 + Prometheus 文本"]
    end

    subgraph BG["后台"]
        WORKER["cartograph-worker 线程: dispatcher.tick()"]
    end

    EXT["Webhook 接收端"]
    UI --> ROUTES
    API_CLIENT --> MW
    MW --> AUTH --> IDEM --> ROUTES
    ROUTES --> CAT & LIN & CLS & GOV & SRCH & ING & EVT & WH & SEC & MET
    CAT --> SCH
    CAT --> LIN
    CAT --> EVT
    CAT --> SEC
    ING --> CAT
    ING --> EVT
    GOV --> CLS
    GOV --> EVT
    SRCH --> DB
    EVT --> DB
    CAT & LIN & CLS & GOV & SEC & ING --> DB
    DB --> CLK
    WORKER --> WH
    WH --> DB
    WORKER --> EXT
```

### 模块职责

| 模块 | 职责 | 依赖 |
| --- | --- | --- |
| `api.py` | 应用工厂、配置、鉴权依赖、幂等封装、请求模型、后台线程生命周期 | 全部服务模块 |
| `catalog.py` | 资产 CRUD、生命周期、Schema 版本、变更单审批 | `schema_engine`、`lineage`、`events`、`security` |
| `schema_engine.py` | 纯函数：规范化、指纹、diff、兼容性判定、摘要 | 仅 `errors` |
| `lineage.py` | 边校验、资产级环检测、列级 BFS 传播、影响面、子图 | `events`、`security` |
| `classification.py` | 确定性检测器、扫描去重、建议接受/拒绝 | `events`、`security` |
| `governance.py` | 规则目录、实时评估、豁免生命周期 | `events`、`security` |
| `search.py` | 分词、派生文档、倒排索引、分面、缓存失效、列名建议 | `db` |
| `ingest.py` | 批次幂等、整批原子摄入、内置 Schema 门禁 | `catalog`、`events` |
| `events.py` | 事件类型、订阅匹配、同事务写事件并展开投递 | `db` |
| `webhooks.py` | URL 校验、Webhook CRUD、HMAC 签名、投递器状态机 | `events`、`security` |
| `security.py` | API Key、作用域、令牌桶、审计哈希链、幂等键 | `errors` |
| `metrics.py` | 内存计数器、Prometheus 渲染、总览聚合 | 各模块只读聚合 |
| `db.py` | 表结构、连接管理、写事务、修订号 | — |
| `seed.py` / `cli.py` | 演示数据、`serve/seed/verify` | `api`、各服务 |

分层约束：除 `api.py` 外**没有任何模块依赖 FastAPI**；`schema_engine.py` 是零 IO 的纯函数，便于做穷举式单测；演练脚本 `scripts/scenarios.py` 在进程内用 ASGI transport 驱动完整 HTTP 链路，同时用 `ManualClock` 控制时间。

---

## 3. 数据模型

```mermaid
erDiagram
    assets ||--o{ columns : "has current"
    assets ||--o{ schema_versions : "has history"
    assets ||--o{ schema_changes : "proposes"
    assets ||--o{ classification_suggestions : "suggests"
    assets ||--o{ waivers : "waived by"
    assets ||--o{ lineage_edges : "src/dst"
    assets ||--o{ events : "emits"
    events ||--o{ deliveries : "fan-out"
    webhooks ||--o{ deliveries : "target"
    audit }o--|| audit : "prev_hash hash-chain"
```

| 表 | 关键字段 | 约束 / 索引 | 说明 |
| --- | --- | --- | --- |
| `meta` | `key, value` | PK `key` | `catalog.revision`、`schema_version`、worker 最后错误等 |
| `assets` | `id, namespace, kind, domain, owner, steward, description, tier, lifecycle, policy, schema_version, tags, source, external_id, revision, created_by/at, updated_at` | `namespace` UNIQUE；`(source, external_id) WHERE external_id != ''` 部分唯一；`(lifecycle, kind)`、`(domain, lifecycle)` 索引 | 资产主表；`revision` 为行级乐观锁版本；`policy` 为 Schema 兼容策略 |
| `columns` | `asset_id, name, ordinal, type, nullable, default_value, description, sensitivity, tags` | PK `(asset_id, name)` | 当前列定义；注解变更原地更新 |
| `schema_versions` | `asset_id, version, fingerprint, columns_json, summary_json, created_by/at, note` | PK `(asset_id, version)`，版本号单调递增 | 不可变版本快照 |
| `schema_changes` | `id, asset_id, proposer, base_version, proposed_version, fingerprint, columns_json, diff_json, violations_json, impact_json, backward_ok, forward_ok, policy, status, note, decided_by/at, decision_comment, applied_version` | `(asset_id) WHERE status='pending_approval'` 部分唯一；`(asset_id, created_at)` 索引 | 不兼容变更单；数据库层面保证同一资产至多一条待审批 |
| `lineage_edges` | `id, src_asset, src_column, dst_asset, dst_column, kind, job, created_by/at` | `(src_asset, src_column, dst_asset, dst_column, job)` UNIQUE；源/目标列二级索引 | 空字符串列表示资产级边 |
| `classification_suggestions` | `id, asset_id, column_name, category, sensitivity, confidence, detector, reason, status, decided_by/at` | `(asset_id, column_name, category) WHERE status='open'` 部分唯一；`(status, asset_id)` 索引 | 同一列同类 open 建议不重复 |
| `waivers` | `id, asset_id, rule_id, reason, created_by/at, expires_at, revoked_at/by` | `(asset_id, rule_id) WHERE revoked_at IS NULL` 部分唯一 | 同一 (资产, 规则) 至多一条有效记录；过期后重申请前先撤销旧记录 |
| `events` | `seq, event_id, type, asset_id, payload, created_at` | `seq` 自增主键；`event_id` UNIQUE；`(asset_id, seq)` 索引 | 只追加领域事件日志 |
| `webhooks` | `id, url, description, events, secret, enabled, created_by/at, revoked_at` | — | `events` 为 JSON 模式数组 |
| `deliveries` | `id, webhook_id, event_id, event_type, event_seq, payload, state, attempts, available_at, lease_owner, lease_until, last_status, last_error, replay_count, created_at, updated_at, delivered_at` | UNIQUE `(webhook_id, event_id)`；`(state, available_at)` 索引；`(webhook_id, created_at)` 索引 | Outbox 投递队列；`attempts` 在领取时扣减 |
| `ingest_batches` | `source, batch_id, payload_hash, result_json, created_at` | PK `(source, batch_id)` | 批次幂等记录；同批异体 409 |
| `audit` | `seq, ts, actor, action, object_type, object_id, detail, prev_hash, hash` | `seq` 自增主键；`(object_type, object_id)` 索引 | 审计哈希链；`hash = sha256(canonical(ts, actor, action, object_type, object_id, detail, prev_hash))` |
| `api_keys` | `id, name, prefix, digest, scopes, created_at, revoked_at` | `name` UNIQUE、`prefix` UNIQUE | 不存明文；`digest = sha256(token)` |
| `idempotency` | `key, method, path, body_hash, status, body, created_at` | PK `key` | 幂等响应缓存；`body_hash` 为请求体规范 JSON 的 sha256 |

**为什么用部分唯一索引表达业务不变量**：并发场景下「先查再插」有竞态窗口；把「一个资产一条待审批」「一列一条 open 建议」「一资产一规则一条有效豁免」「一资产一事件一投递」交给数据库唯一索引兜底，应用层只需捕获冲突并转换为领域错误或幂等返回。

---

## 4. 运行时与事务模型

### 4.1 写路径

```
服务函数 ── with db.write() as conn: ── RLock ── BEGIN IMMEDIATE ── 业务写 ── 事件 + 投递 + 审计 ── COMMIT
                                           │                                       │
                                           └── touch_revision(conn) 同事务 +1 ──────┘
```

- 所有写事务经进程级 `RLock` 串行化，并使用 `BEGIN IMMEDIATE` 在事务开始即拿到 SQLite 写锁，避免升级锁时触发 busy 指数退避。
- `db.write()` 支持**嵌套**：内层服务（如 `catalog._apply_schema_locked` 调 `events.record_event`、`security.append_audit`）共享最外层事务；任何一层抛异常，回滚的是最外层整个事务。这是「整批摄入原子回滚」和「业务数据 + 事件 + 投递 + 审计同事务」的基础。
- 每个线程一条 SQLite 连接（`threading.local`），逐连接设置 `synchronous=NORMAL` 与 `busy_timeout=10000`；`journal_mode=WAL` 为库级设置一次。
- 每类目录变更同一事务内调用 `touch_revision(conn)` 自增 `catalog.revision`；搜索索引与客户端轮询据此判断数据是否变化。

### 4.2 读路径

- 路由同步函数跑在线程池，使用线程局部连接的只读查询；不做全局读锁。
- 返回的数据保证是同一事务/同一一致性读下的视图（SQLite WAL 快照读）。
- 语义上需要「绝对新鲜」的读（治理发现、影响面、总览）每次实时计算，不缓存；搜索是唯一带缓存的读，以 `catalog.revision` 作失效键，与数据同事务提交，不存在「缓存说最新、数据是旧的」。

### 4.3 后台投递线程

`lifespan` 启动 `cartograph-worker` 守护线程，每 `worker_interval`（默认 0.3s）调用 `dispatcher.tick(now)`：回收过期租约 → 领取到期任务 → 发送 → 写回结果。关闭时通过 `threading.Event` 通知退出并 `join(timeout=3)`。`CARTOGRAPH_WORKER=0` 可关闭（测试与演练里用显式 `tick()` 驱动，保证确定性）。

---

## 5. Schema 契约引擎

### 5.1 规范化

- 列名：小写化、仅允许 `^[a-z_][a-z0-9_]{0,62}$`，重复列名拒绝；上限 500 列。
- 类型归一表：`varchar/char/nvarchar/str → string`、`integer/int32 → int`、`long/int64 → bigint`、`float32/real → float`、`float64 → double`、`numeric → decimal`、`bool → boolean`、`datetime → timestamp`、`bytes → binary` 等；未知类型 422。
- 默认值：`bool → "true"/"false"`，空串视作无默认值。
- 注解：`description` 最长 2000 字符；`sensitivity` 0–3（0 公开 / 1 内部 / 2 受限 / 3 机密）；`tags` 小写去重，每个最长 64 字符。
- `previous_name`：显式声明重命名，用于 diff 识别 `RENAMED`；`previous_name` 与现有列重名则拒绝。

### 5.2 指纹与注解

- 结构指纹只覆盖 `(name, type, nullable, default)`，按列名排序后取 sha256，**不含顺序与注解**。
- 指纹相同 = 结构不变：只更新 `description / sensitivity / tags`（原地改 `columns` 表），不产生新版本，避免版本噪音；若连注解都没变则返回 `unchanged=true` 的幂等结果（不写库、不发事件）。
- 指纹不同才走兼容性判定。

### 5.3 兼容矩阵

`backward` 指「旧消费者按旧契约读新数据/新 Schema 仍成立」；`forward` 指「新消费者按新契约读旧数据仍成立」；`full` 要求两者都成立。资产策略 `policy` 决定哪一方向是放行门槛（`backward` 看 `backward_ok`，`forward` 看 `forward_ok`，`full` 两者都要）。

| 变更 | backward | forward | 说明 |
| --- | --- | --- | --- |
| `ADDED` 可空或有默认值 | 通过 | 通过 | 旧写入方不提供该列也可写入 |
| `ADDED` 非空且无默认值 | 拒绝 | 拒绝 | 旧写入方与历史数据都会失败 |
| `DROPPED` | 拒绝 | 通过 | 旧消费者按旧契约读取缺失列会失败 |
| `RENAMED`（`previous_name`） | 拒绝 | 仅新列可空或有默认值时通过 | 旧消费者按旧列名读失败；新消费者读旧数据需要可空/默认兜底 |
| `TYPE_CHANGED` 放宽（`int→bigint`、`float→double`、`string→text`、`date→timestamp`） | 通过 | 通过 | 白名单式放宽 |
| `TYPE_CHANGED` 收窄或跨族 | 拒绝 | 拒绝 | 保守判定，不猜测隐式转换 |
| `NULLABILITY_TIGHTENED`（可空→非空） | 拒绝 | 拒绝 | 历史空值与旧写入方失败 |
| `NULLABILITY_RELAXED`（非空→可空） | 通过 | 通过 | 读取方需容忍空值，视为兼容 |
| `DEFAULT_REMOVED`（原列非空） | 拒绝 | 通过 | 旧写入方不再被默认值兜底；列可空时通过 |
| `DEFAULT_ADDED` | 通过 | 通过 | — |

每条 diff 项附带 `reason` 中文说明；所有不通过项汇总进 `violations`（含 `blocks: ["backward"|"forward"]`）。

### 5.4 提交与审批流程

```mermaid
stateDiagram-v2
    [*] --> applied: 首次 v1 / 结构不变 / 策略允许
    [*] --> pending_approval: 策略不允许（不兼容）
    pending_approval --> approved: 非申请人 + 基线版本仍为当前版本
    pending_approval --> rejected: 审批人驳回
    pending_approval --> stale: 审批时 base_version 已过期
    pending_approval --> stale: 其他路径先应用了新版本（落新版本时顺带作废旧待审批）
    pending_approval --> pending_approval: 同指纹重复提交（幂等返回）
```

- `put_schema` 在写事务内完成：指纹判定 → 兼容判定 → 落新版本（兼容）或建变更单（不兼容）。
- 不兼容时调用 `lineage.impact_for_columns` 计算「删除/改型列的下游受影响资产与受限字段」，存入 `impact_json` 供审批人查看。
- 同一资产已有 `pending_approval`：若新提交指纹与它相同 → 幂等返回该变更单；不同 → 409（数据库部分唯一索引也会兜底）。
- 批准：`approve_change` 校验 `decided_by != proposer`（否则 403）；若 `base_version != 资产当前 schema_version` → 变更单标 `stale` 并 409；否则在新写事务里按 `proposed_version` 应用新版本并标 `applied`。
- 任何一步落新版本（`_apply_schema_locked`）都会把该资产其他 `pending_approval` 变更单标为 `stale`，防止基于旧基线的批准误落。

---

## 6. 血缘与影响分析

### 6.1 边规则

- 列级边 `(src_asset, src_column, dst_asset, dst_column, job)`；`src_column`/`dst_column` 均为空表示资产级依赖。
- 写边校验：两端资产存在；非空列必须在对应资产的当前列中存在；禁止自环（同资产同列）；**资产级环检测**——把边按资产对建图做 DFS，成环则 422 并在 `cycle` 中返回完整路径（如 `["dws.c","ods.a","dwd.b","dws.c"]`）。
- 自然键重复时幂等返回已有边（`created=false`）。

### 6.2 列级传播

`traverse` 用带访问集合的 BFS：

| 起点 | 允许经过的边 | 产出 |
| --- | --- | --- |
| 指定 `column` | 仅 `src_column == column` 且（`dst_column == column` 或 `dst_column == ''` 资产级边）；资产级边视为「整资产依赖」，会把该列带入目标资产 | 下游 `(asset, via_column, depth, job, kind)` |
| 资产级（`column == ''`） | 所有从当前资产出发的边，记录经由列 | 受影响资产集合，`via_columns` 汇总 |

预算：`MAX_DEPTH = 8`、`MAX_STATES = 2000`、`MAX_RESULTS = 500`，超限以截断标记返回而非无限扩张。方向支持 `downstream` / `upstream` / `both`。

### 6.3 影响面 `impact`

对资产（或指定列）返回：受影响资产清单（`asset_id, namespace, tier, lifecycle, depth, via_columns, jobs`）、受影响列集合、受限字段清单（`sensitivity >= 3`）、关键/高分级资产计数；`impact_for_columns` 是变更单场景下的批量入口，输入被删除/改型的列集合。

---

## 7. 敏感字段分级

11 条确定性检测器，按顺序匹配，命中即止（先具体后宽泛，例如 `ip_address` 排在 `address` 之前，避免 `ip_address` 被 `address` 误吞）：

| 检测器 | 类别 | 建议敏感级 | 备注 |
| --- | --- | --- | --- |
| `email` | `pii.email` | 3 机密 | 列名含 `email / e_mail`，字符串类型 |
| `phone` | `pii.phone` | 3 机密 | 手机/联系电话命名 |
| `government_id` | `pii.government_id` | 3 机密 | 身份证/证件号 |
| `bank_card` | `financial.bank_card` | 3 机密 | 银行卡/卡号 |
| `credential` | `credential.secret` | 3 机密 | 密码/密钥/令牌类 |
| `person_name` | `pii.name` | 2 受限 | 姓名类 |
| `ip_address` | `pii.ip` | 2 受限 | 先于 `address` 匹配 |
| `address` | `pii.address` | 2 受限 | 地址类 |
| `birthdate` | `pii.birthdate` | 2 受限 | 出生日期/生日 |
| `geo` | `pii.location` | 2 受限 | 经纬度/地区 |
| `income` | `financial.income` | 2 受限 | 收入/薪资 |

规则只读取**列名 + 归一类型**，输出 `detector / category / sensitivity / confidence / reason`。以下列不再生成建议：列已有不低于建议值的敏感级（人工确认过），或列标签里已有同类别标记（由 `_needs_detection` 判断），以及已有同类 open 建议的列（由 `idx_sugg_open` 保证）。接受建议时可传 `sensitivity` 覆写（人工可调级），结果写回 `columns.sensitivity`，并记 `classification.accepted` 事件与审计；拒绝记 `classification.rejected`。`scan` 只扫非 `archived` 资产。

---

## 8. 治理规则与豁免

6 条内置规则，`evaluate()` 每次从当前数据实时计算，不落中间表：

| 规则 ID | 严重级 | 触发条件 |
| --- | --- | --- |
| `ownership_gap` | high | `critical`/`high` 分级的活跃资产缺少 `owner` 或 `steward` |
| `restricted_unowned` | high | 存在 `sensitivity >= 3` 字段的资产缺少 `steward` |
| `sensitive_column_unclassified` | high | 存在 open 的敏感分类建议（待人工确认） |
| `deprecated_with_consumers` | medium | `lifecycle` 为 `deprecated`/`archived` 的资产仍有下游出边 |
| `schema_missing` | medium | 活跃且类型为 `table/view/topic` 的资产 `schema_version == 0` |
| `missing_description` | low | 活跃资产描述缺失或少于 10 个字符 |

豁免逻辑：
- 有效豁免 = `revoked_at IS NULL AND (expires_at IS NULL OR expires_at > now)`；
- `create_waiver` 先清理同 `(asset_id, rule_id)` 已过期的旧记录（置 `revoked_at = now`）再插入新记录——避免撞 `idx_waiver_active`；若已有未过期的有效豁免则 409；
- 发现输出默认剔除被豁免项并计入 `summary.waived`；`include_waived=true` 可看全部标记 `waived: true/false`；
- 豁免到期不需要后台任务：下次评估时自然不再命中的就是过期项；`list_waivers` 同样按 `now` 计算状态。

---

## 9. 搜索索引

- **文档**：每个资产一条，字段 `namespace / name / domain / owner / steward / tags / description / column_name / column_desc / column_tag`（后三者来自全部列）。
- **分词**：ASCII 标识符按 `_` 切段并保留整词（`dwd.order_detail` 可被 `dwd`、`order`、`detail`、`order_detail` 命中）；中文按 bigram + 单字（`交易`、`易报`、`报` 等）。大小写归一。
- **权重**：`name 8.0`、`tags 5.0`、`namespace 4.0`、`column_name 4.0`、`column_tag 3.0`、`domain/owner 2.0`、`steward/description 1.5`、`column_desc 0.8`。得分 = 各查询词在命中字段最高权重之和。
- **查询**：所有查询词 AND；对每个查询词做前缀扩展（倒排词项以该词开头的都算命中前缀匹配），支持过滤 `kind/domain/lifecycle/tier/owner/tag/sensitivity`；返回 `items`（含 `score`、`matched_fields`）、`total`、`facets`。分面统计在当前过滤结果上进行，但**忽略自身维度**的过滤，便于前端做同维度多选。
- **缓存**：`SearchIndex` 记录上次构建时的 `catalog.revision`；`query` 先比较 `db.revision()`，相同则复用内存索引，不同则全量重建。写操作与 `touch_revision` 同事务，因此不会读到「新数据 + 旧索引」或反之。
- **列名建议**：`propose_columns(q)` 从索引的列名词表里按前缀/包含匹配返回建议列名，辅助建模时复用已有命名。

---

## 10. 批量摄入与幂等

```mermaid
sequenceDiagram
    participant C as 摄入客户端
    participant API as /api/ingest
    participant ING as ingest_batch
    participant CAT as catalog
    participant DB as SQLite

    C->>API: POST {source, batch_id, assets[]} (+ Idempotency-Key 可选)
    API->>ING: 计算 payload sha256
    ING->>DB: SELECT (source, batch_id)
    alt 已存在且 hash 相同
        ING-->>API: replayed=true（返回首次 result）
    else 已存在且 hash 不同
        ING-->>API: 409 conflict
    else 新批次
        ING->>DB: with db.write(): 逐资产 create_asset 或 update_asset + put_schema
        Note over ING,DB: 任何一条失败（校验/权限/冲突）→ 整批回滚，批次记录也不写入
        ING->>DB: 写 ingest_batches + events(ingest.completed)
        ING-->>API: 201/200 汇总
    end
```

- 批次内新资产按 `external_id` 去重；已有资产按 `(source, external_id)` 匹配后更新元数据并提交 Schema（走兼容门禁：不兼容不会跳过，而是按 `put_schema` 流程生成变更单或报错回滚）。
- 批次内不允许修改已有资产的 `namespace`（改名拒绝，防止摄入端误改标识）。
- HTTP 层通用幂等：`Idempotency-Key` 写入 `idempotency` 表，键绑定「方法 + 规范化路径 + 请求体指纹」；同键同体直接回放首次状态码与响应体，不重新执行 `produce`；同键异体 409。

---

## 11. 事件驱动与 Webhook 投递

### 11.1 事务性 Outbox

`events.record_event(db, now, event_type, asset_id, data)` 在**调用方已有的写事务内**执行：

1. `INSERT INTO events`（自增 `seq`、`event_id` 唯一）；
2. 查询 `enabled=1 AND revoked_at IS NULL` 的 Webhook，按订阅模式（`*`、精确类型、fnmatch 通配）匹配；
3. 对每个命中 Webhook `INSERT INTO deliveries`（`state='pending'`，`UNIQUE(webhook_id, event_id)` 防重）。

因此「业务写入成功但事件没写」或「事件写了但业务回滚」都不会发生。`deliveries.payload` 是事件载荷的规范 JSON 字符串，签名直接对该字符串算 MAC，避免发送时重新序列化产生差异。

### 11.2 投递状态机

```mermaid
stateDiagram-v2
    [*] --> pending: Outbox 展开
    pending --> leased: tick() 领取（attempts+1, 设 lease_owner/lease_until）
    leased --> delivered: 2xx 响应
    leased --> pending: 非 2xx 或异常 → attempts < max_attempts，available_at = now + backoff
    leased --> dead: 非 2xx 或异常 → attempts >= max_attempts
    leased --> pending: 租约过期被 reclaim（旧持有者写回被 fencing 拒绝）
    dead --> pending: replay（replay_count+1, attempts 重置）
    delivered --> pending: replay（人工重放已投递记录，attempts 重置）
    pending --> dead: 所属 Webhook 被吊销
    leased --> dead: 所属 Webhook 被吊销
```

- **领取**：`UPDATE deliveries SET state='leased', lease_owner=?, lease_until=?, attempts=attempts+1 ... WHERE id=? AND state='pending' AND available_at<=?` 仅当 `rowcount == 1` 成功，多 worker 安全。
- **fencing**：发送完成后写回结果时带 `WHERE id=? AND state='leased' AND lease_owner=? AND lease_until IS NOT NULL`；若租约被回收/重新领取，旧持有者更新影响 0 行，结果记为 `lost`，不会覆盖新状态。
- **退避**：`available_at = now + min(backoff_cap, backoff_base * 2 ** (attempts - 1))`，默认 base 2s、cap 300s、max_attempts 5；`attempts` 在领取时即加 1，崩溃的投递也计入次数，避免毒消息无限重投。
- **回收**：每次 `tick` 先把 `state='leased' AND lease_until < now` 的记录置回 `pending`（或 `dead`，若 attempts 已耗尽）。
- **重放**：`replay` 仅允许 `dead` 或 `delivered` 记录（其他状态 409），置为 `pending`、`attempts=0`、清空租约与错误、`replay_count+1` 并记录审计。
- **吊销**：`revoke_webhook` 把该 Webhook 的 `pending/leased` 记录置 `dead`，`last_error='webhook_revoked'`。
- **签名**：`X-Cartograph-Signature: t=<unix>,v1=<hex>`，`v1 = HMAC-SHA256(secret, f"{t}.".encode() + body)`；接收方校验 `|now - t| <= 300s` 且签名相等（常量时间比较）。
- **出站限制**：URL 仅 `http/https`，禁止 userinfo，可配 `CARTOGRAPH_WEBHOOK_ALLOWED_HOSTS`（原样匹配或以 `.` 开头做后缀匹配），默认超时 3s；非 2xx 或异常都是可重试失败。

---

## 12. 安全模型

### 12.1 API Key 与作用域

- 令牌格式 `sk_<8位前缀>.<48位随机>`；数据库只存 `prefix` 与 `digest = sha256(token)`；明文仅在创建时返回一次，引导管理员令牌写入 `data/admin.token`（权限 0600）。
- 鉴权：`Authorization: Bearer <token>` → 查摘要且 `revoked_at IS NULL` → 令牌桶检查 → `Principal`。失败分别 401 / 429。
- 作用域与接口对应：

| 作用域 | 授予的接口 |
| --- | --- |
| `read` | 所有 GET 查询（资产、血缘、变更单、治理发现、搜索、事件、总览） |
| `asset:write` | `POST /api/assets`、`PATCH /api/assets/{id}`、`/api/ingest`（需同时具备 `schema:write`） |
| `schema:write` | `PUT /api/assets/{id}/schema`、`/api/ingest` |
| `schema:approve` | `POST /api/changes/{id}/approve`、`/reject` |
| `lineage:write` | 增删血缘边 |
| `classification:write` | 扫描、接受、拒绝分类建议 |
| `waiver:write` | 申请、撤销豁免 |
| `webhook:admin` | Webhook 管理与投递查看、重放 |
| `audit` | `/api/audit`、`/api/audit/verify` |
| `metrics` | `/metrics` |
| `admin` | `/api/keys*`（同时 `admin` 视为拥有全部权限） |

- 职责分离：变更审批人不能是申请人（服务层比较 `principal.name` 与 `change.proposer`）。

### 12.2 限流与输入防护

- 令牌桶按 `key_id` 维度、进程内实现，`TokenBucket.allow(key, cost, now)`；超限 429 并带 `Retry-After: 1`。
- 请求体大小：中间件检查 `Content-Length`，超过 `max_body_bytes`（默认 2 MiB）直接 413，不进入路由。
- 字段级上限：Schema 最多 500 列、列名/标签/描述长度限制、事件模式数组校验、分页 `limit` 限制等。

### 12.3 审计哈希链

- 每次写操作在同一事务内 `append_audit`：`payload = canonical({ts, actor, action, object_type, object_id, detail, prev_hash})`，`hash = sha256(payload)`；`prev_hash` 为上一行 `hash`，首行 `prev_hash = "genesis"`。
- `ts` 以 `round(float(ts), 6)` 落库后参与计算，校验时从数据库读同格式值重算，避免浮点表示差异造成误报。
- `verify_audit_chain` 顺序遍历全部记录，发现不一致立即返回 `{ok: false, broken_at: seq, checked: seq}`；全部通过返回 `{ok: true, checked: N, head: hash}`。

---

## 13. 可观测性

- `/metrics`（需 `metrics` 作用域）：`cartograph_http_requests_total{method,status}`、`cartograph_http_rate_limited_total{key}`、`cartograph_delivery_attempts_total{outcome}`、`cartograph_worker_errors_total{error}`，以及由 `MetricRegistry.render` 实时读取数据库生成的资产/版本/待审批/治理/建议/血缘/投递/事件等 gauge。
- `/healthz`（公开）：`status`、`db`、`revision`、`worker_running`、`time`。
- `/api/overview`：控制台总览聚合（资产按类型/生命周期/分级/领域分布、Schema 版本与待审批、血缘摘要、分类建议状态、治理汇总、投递统计、Webhook 数量、最近事件）。
- `cartograph.cli verify`：离线校验审计链与核心计数，适合在备份恢复后 / 迁移后做冒烟检查。

---

## 14. 关键取舍回顾

| 主题 | 选择 | 收益 | 代价 |
| --- | --- | --- | --- |
| 存储 | SQLite WAL + 进程锁 + 可嵌套写事务 | 部署简单，事务边界清晰，Outbox 天然原子 | 单写进程；多实例需换库 |
| 契约判定 | 显式规则表 + 类型放宽白名单 | 可解释、可穷举测试、不猜测隐式转换 | 保守，新型类型需补表 |
| 血缘 | 列级精确 + 资产级兜底，显式边 | 影响面粒度够用且不漏 | 不解析 SQL，需采集器写边 |
| 敏感检测 | 确定性正则规则，只看元数据 | 不碰数据、可复现、可测试 | 覆盖依赖命名质量 |
| 治理 | 实时重算 + TTL 豁免 | 无陈旧报告、无永久豁免 | 大目录需物化优化 |
| 搜索 | 内存倒排 + revision 缓存 | 读多写少时近零成本、延迟低 | 写入后全量重建 |
| 并发控制 | 行级 `revision` 乐观锁 + 部分唯一索引 | 无长事务锁行，冲突可预期 | 调用方需处理 409 重试 |
| 投递 | 租约 + fencing + 领取扣减 attempts | 多 worker 安全、毒消息可控 | 至少一次语义，接收方需幂等 |
| 审计 | 逐行哈希链 | 可校验、可定位篡改 | 单链顺序写，无分片 |

---

## 15. 已知限制与扩展路径

- **多实例**：令牌桶、进程锁、搜索缓存均为进程内状态；扩展到多实例需共享数据库（PostgreSQL）、分布式限流与跨进程索引失效（如基于 revision 的版本化快照）。
- **索引规模**：搜索是全量内存索引，十万级以上资产应改段式 / 增量索引并持久化。
- **血缘自动采集**：目前边靠 API / 摄入写入，未实现 SQL AST 解析与调度日志解析；列级环未单独检测。
- **数据面联动**：未实现分类结果的自动脱敏策略下发与字段级访问控制（属于执行面，不在本控制面范围）。
- **清理与保留**：`events / deliveries / audit / idempotency` 无自动 TTL 清理，长期运行需外部清理任务或加后台 Sweeper。
- **Webhook 安全**：未实现自定义 CA / mTLS 与出站 IP 固定；secret 存库明文（仅通过 `webhook:admin` 保护），生产可改存 KMS 引用。
- **多租户**：当前为单组织目录，未内置租户隔离；如需要可按 `domain` 或独立部署拆分。
