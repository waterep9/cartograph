from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from cartograph.api import Settings, create_app  # noqa: E402
from cartograph.clock import ManualClock  # noqa: E402
from cartograph.db import Database  # noqa: E402


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def db(tmp_path) -> Database:
    return Database(str(tmp_path / "cartograph.db"))


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "app.db"),
        token_file=str(tmp_path / "admin.token"),
        start_worker=False,
        rate_capacity=100_000,
        rate_refill=100_000,
        backoff_base=2.0,
        max_attempts=3,
    )


@pytest.fixture
def app(settings, clock):
    return create_app(settings, clock)


@pytest.fixture
def client(app):
    from fastapi.testclient import TestClient

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def admin_headers(app) -> dict[str, str]:
    token = Path(app.state.settings.token_file).read_text(encoding="utf-8").strip()
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def make_headers(app):
    """创建具名 API Key 并返回 Authorization 头。"""

    def _make(name: str, scopes: list[str]) -> dict[str, str]:
        from cartograph import security

        created = security.create_api_key(app.state.db, app.state.clock.now(), name, scopes)
        return {"Authorization": f"Bearer {created['token']}"}

    return _make
