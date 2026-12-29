import logging
import os
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest

import db as db_module

log = logging.getLogger(__name__)

TEST_DB_DSN = os.getenv(
    "DATABASE_URL",
    "postgresql://postgres:postgres@localhost:5432/smokerfit_test",
)

# None — ещё не проверяли; True/False — результат первой попытки подключения
_pg_available: bool | None = None


@pytest.fixture
async def db():
    """
    Реальная PostgreSQL для интеграционных тестов (opt-in: запрашивайте фикстуру явно).
    Поднимается через `docker-compose -f docker-compose.test.yml up -d db`.
    Если БД недоступна — тест пропускается.
    """
    global _pg_available
    if _pg_available is False:
        pytest.skip("Test PostgreSQL not available")
    try:
        conn = await asyncpg.connect(TEST_DB_DSN, timeout=5)
        await conn.close()
    except Exception as exc:
        _pg_available = False
        log.warning("Could not connect to test PostgreSQL (%s)", exc)
        pytest.skip(f"Test PostgreSQL not available: {exc}")
    _pg_available = True

    os.environ["DATABASE_URL"] = TEST_DB_DSN
    db_module.pool = None
    await db_module.init_db()
    async with db_module.acquire_conn() as conn:
        await conn.execute("TRUNCATE users, subscriptions, payments, promocodes RESTART IDENTITY CASCADE")
    try:
        yield db_module
    finally:
        await db_module.close_db()


class FakeTx:
    """Подмена db.transaction(): фиксирует commit/rollback, отдаёт фиктивное соединение."""

    def __init__(self):
        self.conn = object()
        self.committed = 0
        self.rolled_back = 0

    @asynccontextmanager
    async def __call__(self):
        try:
            yield self.conn
        except BaseException:
            self.rolled_back += 1
            raise
        else:
            self.committed += 1


@pytest.fixture
def fake_tx():
    """Изолирует billing.service от реальной БД в части транзакций и защиты от двойного списания."""
    tx = FakeTx()
    with (
        patch("billing.service.transaction", new=tx),
        patch("billing.service.lock_user_billing", new=AsyncMock()),
        patch("billing.service.get_unapplied_succeeded_payment_id", new=AsyncMock(return_value=None)),
    ):
        yield tx
