"""命令行入口：serve / seed / verify。"""

from __future__ import annotations

import argparse
import json
import sys
import time

from . import governance, security
from .api import Settings, create_app
from .db import Database
from .errors import CartographError
from .seed import seed_demo


def _settings(args) -> Settings:
    settings = Settings()
    if getattr(args, "db", None):
        settings.db_path = args.db
    if getattr(args, "token_file", None):
        settings.token_file = args.token_file
    return settings


def cmd_serve(args) -> int:
    import uvicorn

    settings = _settings(args)
    if args.no_worker:
        settings.start_worker = False
    app = create_app(settings)
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


def cmd_seed(args) -> int:
    settings = _settings(args)
    settings.start_worker = False
    db = Database(settings.db_path)
    try:
        summary = seed_demo(db, time.time(), settings)
    except CartographError as exc:
        print(json.dumps(exc.as_dict(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_verify(args) -> int:
    settings = _settings(args)
    db = Database(settings.db_path)
    audit = security.verify_audit_chain(db)
    counts = db.table_counts()
    gov = governance.evaluate(db, time.time())["summary"]
    pending = int(db.scalar("SELECT COUNT(*) FROM schema_changes WHERE status='pending_approval'", default=0))
    report = {
        "db": settings.db_path,
        "audit": audit,
        "counts": counts,
        "pending_changes": pending,
        "governance": gov,
        "revision": db.revision(),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if audit.get("ok") else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cartograph", description="Cartograph 数据目录与元数据治理平台")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="启动 HTTP 服务与投递 worker")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8080)
    p_serve.add_argument("--db", default=None)
    p_serve.add_argument("--token-file", default=None)
    p_serve.add_argument("--no-worker", action="store_true")
    p_serve.add_argument("--log-level", default="info")
    p_serve.set_defaults(func=cmd_serve)

    p_seed = sub.add_parser("seed", help="写入电商数仓演示数据（仅空库）")
    p_seed.add_argument("--db", default=None)
    p_seed.add_argument("--token-file", default=None)
    p_seed.set_defaults(func=cmd_seed)

    p_verify = sub.add_parser("verify", help="校验审计哈希链并输出自检报告")
    p_verify.add_argument("--db", default=None)
    p_verify.add_argument("--token-file", default=None)
    p_verify.set_defaults(func=cmd_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
