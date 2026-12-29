# tests/test_recurring_retries.py
import types
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

import billing.service as svc


def make_sub(
    active=True,
    pmid="pm_123",
    plan="month",
    email="u@test.com",
    cpe=None,
    nca=None,
    retry_attempts=0,
    precharge_notified=False,
):
    now = datetime.now(timezone.utc)
    cpe = cpe or (now + timedelta(days=5))
    nca = nca or (cpe - timedelta(days=1))
    # (user_id, status, payment_method_id, current_period_end, next_charge_at,
    #  amount, currency, email, created_at, updated_at, plan, retry_attempts, precharge_notified)
    return (
        42,
        "active" if active else "cancelled",
        pmid,
        cpe,
        nca,
        39900,
        "RUB",
        email,
        now,
        now,
        plan,
        retry_attempts,
        precharge_notified,
    )


def make_payment(pid: str, status: str, value: str = "399.00"):
    return types.SimpleNamespace(
        id=pid,
        status=status,
        amount=types.SimpleNamespace(value=value, currency="RUB"),
        json=lambda: "{}",
    )


@contextmanager
def billing_mocks(sub, payment, applied=True):
    with (
        patch("billing.service.get_subscription", new=AsyncMock(return_value=sub)),
        patch("billing.service.get_last_pending_payment_id", new=AsyncMock(return_value=None)),
        patch("billing.service.create_recurring_payment", new=AsyncMock(return_value=payment)) as m_create,
        patch("billing.service.mark_payment_applied", new=AsyncMock(return_value=applied)) as m_applied,
        patch("billing.service.upsert_payment_status", new=AsyncMock()),
        patch("billing.service.cancel_other_pendings", new=AsyncMock()) as m_cancel,
        patch("billing.service.upsert_subscription", new=AsyncMock()) as m_upsert,
    ):
        yield types.SimpleNamespace(create=m_create, applied=m_applied, cancel=m_cancel, upsert=m_upsert)


def _due_sub(**kw):
    return make_sub(nca=datetime.now(timezone.utc) - timedelta(seconds=1), **kw)


async def test_first_failure_schedules_retry(fake_tx):
    notifier = AsyncMock()
    with billing_mocks(_due_sub(retry_attempts=0), make_payment("p1", "failed")) as m:
        res = await svc.charge_recurring(42, notifier=notifier)
    assert res == "failed"
    notifier.assert_any_await(42, "charged_failed", {"plan": "month", "attempt": 1})
    assert m.upsert.call_args.kwargs["retry_attempts"] == 1


async def test_second_failure_schedules_retry(fake_tx):
    notifier = AsyncMock()
    with billing_mocks(_due_sub(retry_attempts=1), make_payment("p2", "failed")) as m:
        res = await svc.charge_recurring(42, notifier=notifier)
    assert res == "failed"
    for c in notifier.await_args_list:
        assert c.args[1] != "precharge"
    assert m.upsert.call_args.kwargs["retry_attempts"] == 2


async def test_third_failure_cancels(fake_tx):
    notifier = AsyncMock()
    with billing_mocks(_due_sub(retry_attempts=2), make_payment("p3", "failed")) as m:
        res = await svc.charge_recurring(42, notifier=notifier)
    assert res == "failed"
    args = m.upsert.call_args.kwargs
    assert args["next_charge_at"] is None
    assert args["retry_attempts"] == 2
    assert args["status"] == "cancelled"
    notifier.assert_any_await(42, "charged_failed_last", {"plan": "month", "attempt": 3})


async def test_success_resets_retry_and_notifies(fake_tx):
    notifier = AsyncMock()
    with billing_mocks(_due_sub(retry_attempts=1, plan="year"), make_payment("p_ok", "succeeded", "2990.00")) as m:
        res = await svc.charge_recurring(42, notifier=notifier)
    assert res == "succeeded"
    notifier.assert_any_await(42, "charged_success", {"plan": "year"})
    args = m.upsert.call_args.kwargs
    assert args["retry_attempts"] == 0
    assert "next_charge_at" in args
    # рекуррент не трогает сохранённый способ оплаты
    assert "payment_method_id" not in args


async def test_success_applies_atomically_in_one_transaction(fake_tx):
    with billing_mocks(_due_sub(), make_payment("p_ok", "succeeded")) as m:
        await svc.charge_recurring(42)
    assert fake_tx.committed == 1
    # все записи применения идут через соединение транзакции
    assert m.applied.call_args.kwargs["conn"] is fake_tx.conn
    assert m.upsert.call_args.kwargs["conn"] is fake_tx.conn
    assert m.cancel.call_args.kwargs["conn"] is fake_tx.conn


async def test_success_already_applied_does_not_extend(fake_tx):
    notifier = AsyncMock()
    with billing_mocks(_due_sub(), make_payment("p_ok", "succeeded"), applied=False) as m:
        res = await svc.charge_recurring(42, notifier=notifier)
    assert res == "succeeded"
    m.upsert.assert_not_awaited()
    m.cancel.assert_not_awaited()
    notifier.assert_any_await(42, "charged_success", {"plan": "month"})


async def test_apply_failure_rolls_back_and_propagates(fake_tx):
    with billing_mocks(_due_sub(), make_payment("p_ok", "succeeded")) as m:
        m.upsert.side_effect = RuntimeError("db down")
        with pytest.raises(RuntimeError):
            await svc.charge_recurring(42)
    assert fake_tx.rolled_back == 1
    assert fake_tx.committed == 0


async def test_unapplied_succeeded_payment_is_applied_instead_of_new_charge(fake_tx):
    notifier = AsyncMock()
    with (
        billing_mocks(_due_sub(), make_payment("p_new", "succeeded")) as m,
        patch("billing.service.get_unapplied_succeeded_payment_id", new=AsyncMock(return_value="p_old")),
        patch("billing.service.check_and_activate", new=AsyncMock(return_value="succeeded")) as m_activate,
    ):
        res = await svc.charge_recurring(42, notifier=notifier)
    assert res == "succeeded"
    m.create.assert_not_awaited()  # второй раз деньги не списываем
    m_activate.assert_awaited_once_with(42, "p_old")
    notifier.assert_any_await(42, "charged_success", {"plan": "month"})
