# tests/test_billing_db.py
"""
Интеграционные тесты применения платежей на реальной PostgreSQL.
Запуск: docker-compose -f docker-compose.test.yml up -d db && pytest tests/ -v
Без БД тесты пропускаются (см. фикстуру `db` в conftest.py).
"""

import types
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

import billing.service as svc


def make_payment(pid="pay_1", value="350.00", plan="month"):
    return types.SimpleNamespace(
        id=pid,
        status="succeeded",
        amount=types.SimpleNamespace(value=value, currency="RUB"),
        metadata={"plan": plan},
        payment_method=types.SimpleNamespace(id="pm_1", saved=True),
        confirmation=None,
        json=lambda: "{}",
    )


async def _applied_at(db, payment_id):
    async with db.acquire_conn() as conn:
        return await conn.fetchval("SELECT applied_at FROM payments WHERE payment_id = $1", payment_id)


async def test_failed_extension_leaves_payment_unapplied_and_retry_works(db):
    p = make_payment()
    with patch("billing.service.get_payment", new=AsyncMock(return_value=p)):
        with (
            patch("billing.service.cancel_other_pendings", new=AsyncMock(side_effect=RuntimeError("boom"))),
            pytest.raises(RuntimeError),
        ):
            await svc.check_and_activate(42, "pay_1")

        # откат: платёж не помечен, подписка не создана
        assert await _applied_at(db, "pay_1") is None
        assert await db.get_subscription(42) is None
        assert await db.get_unapplied_succeeded_payment_id(42) == "pay_1"

        # повтор (ретрай вебхука / кнопка «проверить») применяет платёж
        assert await svc.check_and_activate(42, "pay_1") == "succeeded"

    assert await _applied_at(db, "pay_1") is not None
    sub = await db.get_subscription(42)
    assert sub[1] == "active"
    assert sub[2] == "pm_1"
    assert await db.get_unapplied_succeeded_payment_id(42) is None


async def test_payment_applied_only_once(db):
    p = make_payment()
    with patch("billing.service.get_payment", new=AsyncMock(return_value=p)):
        await svc.check_and_activate(42, "pay_1")
        cpe_first = (await db.get_subscription(42))[3]
        await svc.check_and_activate(42, "pay_1")
    assert (await db.get_subscription(42))[3] == cpe_first


async def test_two_payments_extend_from_latest_period(db):
    with patch("billing.service.get_payment", new=AsyncMock(return_value=make_payment("pay_1"))):
        await svc.check_and_activate(42, "pay_1")
    cpe1 = (await db.get_subscription(42))[3]
    with patch("billing.service.get_payment", new=AsyncMock(return_value=make_payment("pay_2"))):
        await svc.check_and_activate(42, "pay_2")
    cpe2 = (await db.get_subscription(42))[3]
    assert cpe2 > cpe1 + timedelta(days=27)


async def test_active_year_plan_is_not_downgraded(db):
    future = datetime.now(timezone.utc) + timedelta(days=200)
    await db.upsert_subscription(42, status="active", plan="year", current_period_end=future)
    await db.upsert_subscription(42, plan="month")
    assert (await db.get_subscription(42))[10] == "year"


async def test_upsert_with_no_effective_fields(db):
    future = datetime.now(timezone.utc) + timedelta(days=200)
    await db.upsert_subscription(42, status="active", plan="year", current_period_end=future)
    await db.upsert_subscription(42, plan="bogus")  # все поля отброшены — не должно падать
    assert (await db.get_subscription(42))[1] == "active"


async def test_old_unapplied_payment_is_ignored_by_double_charge_guard(db):
    # платежи до появления applied_at (2025-08) имеют applied_at IS NULL — их нельзя «применять» повторно
    async with db.acquire_conn() as conn:
        await conn.execute(
            """INSERT INTO payments (user_id, payment_id, amount, currency, status, created_at, raw)
               VALUES (42, 'legacy', 35000, 'RUB', 'succeeded', NOW() - INTERVAL '30 days', '{}')"""
        )
    assert await db.get_unapplied_succeeded_payment_id(42) is None
