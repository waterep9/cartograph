"""SQLite 持久层。

几条踩过坑的约束（与同系列项目保持同一套基础设施约定）：

1. **WAL + 逐连接 PRAGMA**：`journal_mode` 是库级设置只设一次；`synchronous` /
   `busy_timeout` 是每连接的，只在初始化连接上设等于没设（会导致每次 commit 都 fsync）。
2. **进程级写锁 + BEGIN IMMEDIATE**：把写事务在进程内串行化，避免 SQLite busy handler
   指数退避造成写 p99 到秒级。
3. **线程局部连接**：FastAPI 同步路由在线程池里执行，连接按线程复用且
   `check_same_thread=False`（后台投递 worker 也会用）。
4. **可嵌套写事务**：外层服务调用内层服务（schema 应用 → 事件 fanout）时共享最外层事务，
   保证「领域变更 + 事件 + 投递任务」在同一事务提交 —— 这就是事务性 Outbox。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterable, Sequence

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assets (
  id             TEXT PRIMARY KEY,
  namespace      TEXT NOT NULL UNIQUE,
  kind           TEXT NOT NULL DEFAULT 'table',
  domain         TEXT NOT NULL DEFAULT '',
  owner          TEXT NOT NULL DEFAULT '',
  steward        TEXT NOT NULL DEFAULT '',
  description    TEXT NOT NULL DEFAULT '',
  tier           TEXT NOT NULL DEFAULT 'medium',
  lifecycle      TEXT NOT NULL DEFAULT 'active',
  policy         TEXT NOT NULL DEFAULT 'backward',
  schema_version INTEGER NOT NULL DEFAULT 0,
  tags           TEXT NOT NULL DEFAULT '[]',
  source         TEXT NOT NULL DEFAULT '',
  external_id    TEXT NOT NULL DEFAULT '',
  revision       INTEGER NOT NULL DEFAULT 1,
  created_by     TEXT NOT NULL DEFAULT '',
  created_at     REAL NOT NULL,
  updated_at     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS columns (
  asset_id      TEXT NOT NULL,
  name          TEXT NOT NULL,
  ordinal       INTEGER NOT NULL,
  type          TEXT NOT NULL,
  nullable      INTEGER NOT NULL DEFAULT 1,
  default_value TEXT,
  description   TEXT NOT NULL DEFAULT '',
  sensitivity   INTEGER NOT NULL DEFAULT 0,
  tags          TEXT NOT NULL DEFAULT '[]',
  PRIMARY KEY (asset_id, name)
);

CREATE TABLE IF NOT EXISTS schema_versions (
  asset_id     TEXT NOT NULL,
  version      INTEGER NOT NULL,
  fingerprint  TEXT NOT NULL,
  columns_json TEXT NOT NULL,
  summary_json TEXT NOT NULL DEFAULT '{}',
  created_by   TEXT NOT NULL DEFAULT '',
  created_at   REAL NOT NULL,
  note         TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (asset_id, version)
);

CREATE TABLE IF NOT EXISTS schema_changes (
  id               TEXT PRIMARY KEY,
  asset_id         TEXT NOT NULL,
  proposer         TEXT NOT NULL,
  base_version     INTEGER NOT NULL,
  proposed_version INTEGER NOT NULL,
  fingerprint      TEXT NOT NULL,
  columns_json     TEXT NOT NULL,
  diff_json        TEXT NOT NULL DEFAULT '[]',
  violations_json  TEXT NOT NULL DEFAULT '[]',
  impact_json      TEXT NOT NULL DEFAULT '{}',
  backward_ok      INTEGER NOT NULL DEFAULT 1,
  forward_ok       INTEGER NOT NULL DEFAULT 1,
  policy           TEXT NOT NULL DEFAULT 'backward',
  status           TEXT NOT NULL DEFAULT 'pending_approval',
  note             TEXT NOT NULL DEFAULT '',
  decided_by       TEXT,
  decided_at       REAL,
  decision_comment TEXT,
  applied_version  INTEGER,
  created_at       REAL NOT NULL,
  updated_at       REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS lineage_edges (
  id         TEXT PRIMARY KEY,
  src_asset  TEXT NOT NULL,
  src_column TEXT NOT NULL DEFAULT '',
  dst_asset  TEXT NOT NULL,
  dst_column TEXT NOT NULL DEFAULT '',
  kind       TEXT NOT NULL DEFAULT 'copy',
  job        TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS classification_suggestions (
  id           TEXT PRIMARY KEY,
  asset_id     TEXT NOT NULL,
  column_name  TEXT NOT NULL,
  category     TEXT NOT NULL,
  sensitivity  INTEGER NOT NULL,
  confidence   REAL NOT NULL,
  detector     TEXT NOT NULL,
  reason       TEXT NOT NULL DEFAULT '',
  status       TEXT NOT NULL DEFAULT 'open',
  decided_by   TEXT,
  decided_at   REAL,
  created_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS waivers (
  id         TEXT PRIMARY KEY,
  asset_id   TEXT NOT NULL,
  rule_id    TEXT NOT NULL,
  reason     TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at REAL NOT NULL,
  expires_at REAL,
  revoked_at REAL,
  revoked_by TEXT
);

CREATE TABLE IF NOT EXISTS events (
  seq        INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id   TEXT NOT NULL UNIQUE,
  type       TEXT NOT NULL,
  asset_id   TEXT NOT NULL DEFAULT '',
  payload    TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS webhooks (
  id          TEXT PRIMARY KEY,
  url         TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  events      TEXT NOT NULL DEFAULT '["*"]',
  secret      TEXT NOT NULL,
  enabled     INTEGER NOT NULL DEFAULT 1,
  created_by  TEXT NOT NULL DEFAULT '',
  created_at  REAL NOT NULL,
  revoked_at  REAL
);

CREATE TABLE IF NOT EXISTS deliveries (
  id           TEXT PRIMARY KEY,
  webhook_id   TEXT NOT NULL,
  event_id     TEXT NOT NULL,
  event_type   TEXT NOT NULL,
  event_seq    INTEGER NOT NULL DEFAULT 0,
  payload      TEXT NOT NULL,
  state        TEXT NOT NULL DEFAULT 'pending',
  attempts     INTEGER NOT NULL DEFAULT 0,
  available_at REAL NOT NULL,
  lease_owner  TEXT,
  lease_until  REAL,
  last_status  INTEGER,
  last_error   TEXT,
  replay_count INTEGER NOT NULL DEFAULT 0,
  created_at   REAL NOT NULL,
  updated_at   REAL NOT NULL,
  delivered_at REAL,
  UNIQUE(webhook_id, event_id)
);

CREATE TABLE IF NOT EXISTS ingest_batches (
  source       TEXT NOT NULL,
  batch_id     TEXT NOT NULL,
  payload_hash TEXT NOT NULL,
  result_json  TEXT NOT NULL,
  created_at   REAL NOT NULL,
  PRIMARY KEY (source, batch_id)
);

CREATE TABLE IF NOT EXISTS audit (
  seq         INTEGER PRIMARY KEY AUTOINCREMENT,
  ts          REAL NOT NULL,
  actor       TEXT NOT NULL,
  action      TEXT NOT NULL,
  object_type TEXT NOT NULL,
  object_id   TEXT NOT NULL DEFAULT '',
  detail      TEXT NOT NULL DEFAULT '{}',
  prev_hash   TEXT NOT NULL,
  hash        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_keys (
  id         TEXT PRIMARY KEY,
  name       TEXT NOT NULL UNIQUE,
  prefix     TEXT NOT NULL UNIQUE,
  digest     TEXT NOT NULL,
  scopes     TEXT NOT NULL,
  created_at REAL NOT NULL,
  revoked_at REAL
);

CREATE TABLE IF NOT EXISTS idempotency (
  key        TEXT PRIMARY KEY,
  method     TEXT NOT NULL,
  path       TEXT NOT NULL,
  body_hash  TEXT NOT NULL DEFAULT '',
  status     INTEGER NOT NULL,
  body       TEXT NOT NULL,
  created_at REAL NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_assets_external ON assets(source, external_id)
  WHERE external_id != '';
CREATE INDEX IF NOT EXISTS idx_assets_lifecycle ON assets(lifecycle, kind);
CREATE INDEX IF NOT EXISTS idx_assets_domain ON assets(domain, lifecycle);
CREATE INDEX IF NOT EXISTS idx_changes_asset ON schema_changes(asset_id, created_at);
-- 同一资产最多一条待审批变更：并发提交第二个不兼容变更会被数据库直接挡住
CREATE UNIQUE INDEX IF NOT EXISTS idx_changes_one_pending ON schema_changes(asset_id)
  WHERE status = 'pending_approval';
CREATE UNIQUE INDEX IF NOT EXISTS idx_edge_unique ON lineage_edges(src_asset, src_column, dst_asset, dst_column, job);
CREATE INDEX IF NOT EXISTS idx_edge_src ON lineage_edges(src_asset, src_column);
CREATE INDEX IF NOT EXISTS idx_edge_dst ON lineage_edges(dst_asset, dst_column);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sugg_open ON classification_suggestions(asset_id, column_name, category)
  WHERE status = 'open';
CREATE INDEX IF NOT EXISTS idx_sugg_status ON classification_suggestions(status, asset_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_waiver_active ON waivers(asset_id, rule_id)
  WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_events_asset ON events(asset_id, seq);
CREATE INDEX IF NOT EXISTS idx_deliveries_due ON deliveries(state, available_at);
CREATE INDEX IF NOT EXISTS idx_deliveries_webhook ON deliveries(webhook_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_obj ON audit(object_type, object_id);
"""


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._local = threading.local()
        self._write_lock = threading.RLock()
        parent = os.path.dirname(os.path.abspath(path))
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        with self._write_lock:
            conn = self.conn()
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            conn.commit()
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '1')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES ('catalog.revision', '0')"
            )
            conn.commit()

    # -- 连接 -------------------------------------------------------------
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=10.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            # per-connection：不设这里，每次 commit 都会 fsync
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    # -- 读写 -------------------------------------------------------------
    @contextmanager
    def write(self):
        """写事务。嵌套调用共享最外层事务（同一线程）。"""
        with self._write_lock:
            conn = self.conn()
            outer = not conn.in_transaction
            if outer:
                conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                if outer:
                    conn.rollback()
                raise
            else:
                if outer:
                    conn.commit()

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        return list(self.conn().execute(sql, params).fetchall())

    def one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        return self.conn().execute(sql, params).fetchone()

    def scalar(self, sql: str, params: Sequence[Any] = (), default: Any = None) -> Any:
        row = self.one(sql, params)
        if row is None:
            return default
        value = row[0]
        return default if value is None else value

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        """需要 rowcount / lastrowid 时的便捷入口（写事务内使用）。"""
        return self.conn().execute(sql, params)

    def execute_many(self, sql: str, rows: Iterable[Sequence[Any]]) -> None:
        self.conn().executemany(sql, list(rows))

    # -- meta -------------------------------------------------------------
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.write() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def revision(self) -> int:
        try:
            return int(self.get_meta("catalog.revision", "0") or 0)
        except (TypeError, ValueError):
            return 0

    def table_counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for table in (
            "assets",
            "columns",
            "schema_versions",
            "schema_changes",
            "lineage_edges",
            "classification_suggestions",
            "waivers",
            "events",
            "webhooks",
            "deliveries",
            "audit",
        ):
            out[table] = int(self.scalar(f"SELECT COUNT(*) FROM {table}", default=0))
        return out


def touch_revision(conn: sqlite3.Connection) -> int:
    """把目录数据修订号 +1（与业务写在同一事务内提交）。

    搜索索引缓存、控制台轮询都靠这个单调递增的修订号判断是否过期 ——
    修订号和数据同事务落库，所以不会出现「缓存说最新、数据却是旧的」。
    """
    row = conn.execute("SELECT value FROM meta WHERE key='catalog.revision'").fetchone()
    try:
        rev = int(row["value"]) + 1 if row else 1
    except (TypeError, ValueError):
        rev = 1
    conn.execute(
        "INSERT INTO meta(key, value) VALUES ('catalog.revision', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(rev),),
    )
    return rev
