# tests/test_payment_apply.py
"""Применение платежей: атомарность (#1), ответы вебхука (#2), защита плана в upsert_subscription (#3)."""

import json
import types
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

import billing.service as svc
import db
from web.yk_handlers import yookassa_webhook

# ---------- helpers ----------


def make_payment(pid="pay_1", status="succeeded", value="350.00", plan="month", pm_id="pm_new", saved=True):
    return types.SimpleNamespace(
        id=pid,
        status=status,
        amount=types.SimpleNamespace(value=value, currency="RUB"),
        metadata={"plan": plan},
        payment_method=types.SimpleNamespace(id=pm_id, saved=saved),
        confirmation=None,
        json=lambda: "{}",
    )


def make_sub(status="active", pmid="pm_old", cpe=None, plan="month"):
    now = datetime.now(timezone.utc)
    return (42, status, pmid, cpe, None, 35000, "RUB", "u@test.com", now, now, plan, 0, False)


# ---------- #1: check_and_activate применяет платёж атомарно ----------


async def test_check_and_activate_applies_in_transaction(fake_tx):
    with (
        patch("billing.service.get_payment", new=AsyncMock(return_value=make_payment(plan="year"))),
        patch("billing.service.upsert_payment_status", new=AsyncMock()),
        patch("billing.service.mark_payment_applied", new=AsyncMock(return_value=True)) as m_applied,
        patch("billing.service.get_subscription", new=AsyncMock(return_value=None)) as m_get,
        patch("billing.service.upsert_subscription", new=AsyncMock()) as m_upsert,
        patch("billing.service.cancel_other_pendings", new=AsyncMock()) as m_cancel,
    ):
        res = await svc.check_and_activate(42, "pay_1")

    assert res == "succeeded"
    assert fake_tx.committed == 1
    m_applied.assert_awaited_once_with("pay_1", conn=fake_tx.conn)
    # подписка перечитывается под блокировкой внутри транзакции
    assert m_get.call_args.kwargs == {"conn": fake_tx.conn, "for_update": True}
    kw = m_upsert.call_args.kwargs
    assert kw["conn"] is fake_tx.conn
    assert kw["plan"] == "year"
    assert kw["status"] == "active"
    assert kw["payment_method_id"] == "pm_new"
    assert kw["amount"] == 35000
    m_cancel.assert_awaited_once_with(42, keep_payment_id="pay_1", conn=fake_tx.conn)


async def test_check_and_activate_keeps_old_payment_method_if_not_saved(fake_tx):
    with (
        patch("billing.service.get_payment", new=AsyncMock(return_value=make_payment(saved=False))),
        patch("billing.service.upsert_payment_status", new=AsyncMock()),
        patch("billing.service.mark_payment_applied", new=AsyncMock(return_value=True)),
        patch("billing.service.get_subscription", new=AsyncMock(return_value=make_sub(pmid="pm_old"))),
        patch("billing.service.upsert_subscription", new=AsyncMock()) as m_upsert,
        patch("billing.service.cancel_other_pendings", new=AsyncMock()),
    ):
        await svc.check_and_activate(42, "pay_1")
    assert m_upsert.call_args.kwargs["payment_method_id"] == "pm_old"


async def test_check_and_activate_rolls_back_when_extension_fails(fake_tx):
    with (
        patch("billing.service.get_payment", new=AsyncMock(return_value=make_payment())),
        patch("billing.service.upsert_payment_status", new=AsyncMock()),
        patch("billing.service.mark_payment_applied", new=AsyncMock(return_value=True)),
        patch("billing.service.get_subscription", new=AsyncMock(return_value=None)),
        patch("billing.service.upsert_subscription", new=AsyncMock(side_effect=RuntimeError("boom"))),
        patch("billing.service.cancel_other_pendings", new=AsyncMock()),
        pytest.raises(RuntimeError),
    ):
        await svc.check_and_activate(42, "pay_1")
    # отметка applied_at откатывается вместе с продлением → платёж можно применить повторно
    assert fake_tx.rolled_back == 1
    assert fake_tx.committed == 0


async def test_check_and_activate_idempotent(fake_tx):
    with (
        patch("billing.service.get_payment", new=AsyncMock(return_value=make_payment())),
        patch("billing.service.upsert_payment_status", new=AsyncMock()),
        patch("billing.service.mark_payment_applied", new=AsyncMock(return_value=False)),
        patch("billing.service.get_subscription", new=AsyncMock()) as m_get,
        patch("billing.service.upsert_subscription", new=AsyncMock()) as m_upsert,
        patch("billing.service.cancel_other_pendings", new=AsyncMock()),
    ):
        res = await svc.check_and_activate(42, "pay_1")
    assert res == "succeeded"
    m_get.assert_not_awaited()
    m_upsert.assert_not_awaited()


@pytest.mark.parametrize(("status", "expected"), [("pending", "pending"), ("canceled", "failed")])
async def test_check_and_activate_non_success_does_not_touch_subscription(fake_tx, status, expected):
    with (
        patch("billing.service.get_payment", new=AsyncMock(return_value=make_payment(status=status))),
        patch("billing.service.upsert_payment_status", new=AsyncMock()),
        patch("billing.service.mark_payment_applied", new=AsyncMock()) as m_applied,
        patch("billing.service.upsert_subscription", new=AsyncMock()) as m_upsert,
    ):
        res = await svc.check_and_activate(42, "pay_1")
    assert res == expected
    m_applied.assert_not_awaited()
    m_upsert.assert_not_awaited()
    assert fake_tx.committed == 0


# ---------- #2: вебхук отвечает не-200 при сбое, чтобы ЮKassa повторила ----------


def _request(body):
    async def _json():
        if isinstance(body, Exception):
            raise body
        return body

    return types.SimpleNamespace(json=_json)


_BODY = {"event": "payment.succeeded", "object": {"id": "pay_1", "status": "succeeded"}}


async def test_webhook_ok():
    with (
        patch("web.yk_handlers.get_user_id_by_payment_id", new=AsyncMock(return_value=42)),
        patch("web.yk_handlers.check_and_activate", new=AsyncMock(return_value="succeeded")) as m_act,
    ):
        resp = await yookassa_webhook(_request(_BODY))
    assert resp.status == 200
    m_act.assert_awaited_once_with(42, "pay_1")


async def test_webhook_returns_500_on_processing_error():
    with (
        patch("web.yk_handlers.get_user_id_by_payment_id", new=AsyncMock(return_value=42)),
        patch("web.yk_handlers.check_and_activate", new=AsyncMock(side_effect=RuntimeError("db down"))),
    ):
        resp = await yookassa_webhook(_request(_BODY))
    assert resp.status == 500


async def test_webhook_returns_500_when_db_lookup_fails():
    with patch("web.yk_handlers.get_user_id_by_payment_id", new=AsyncMock(side_effect=OSError("conn refused"))):
        resp = await yookassa_webhook(_request(_BODY))
    assert resp.status == 500


async def test_webhook_unknown_payment_is_acknowledged():
    with (
        patch("web.yk_handlers.get_user_id_by_payment_id", new=AsyncMock(return_value=None)),
        patch("web.yk_handlers.check_and_activate", new=AsyncMock()) as m_act,
    ):
        resp = await yookassa_webhook(_request(_BODY))
    assert resp.status == 200
    m_act.assert_not_awaited()


async def test_webhook_bad_json():
    resp = await yookassa_webhook(_request(json.JSONDecodeError("x", "", 0)))
    assert resp.status == 400


# ---------- #3: upsert_subscription читает старый план из asyncpg.Record ----------


class FakeRecord:
    """Как asyncpg.Record: доступ по ключу, но НЕ dict (на этом и был баг)."""

    def __init__(self, **data):
        self._data = data

    def __getitem__(self, key):
        return self._data[key]


class FakeConn:
    def __init__(self, row):
        self.row = row
        self.executed: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql, *args):
        return self.row

    async def execute(self, sql, *args):
        self.executed.append((sql, args))

    @asynccontextmanager
    async def _tx(self):
        yield

    def transaction(self):
        return self._tx()


def _written_columns(conn: FakeConn) -> dict:
    sql, args = conn.executed[-1]
    cols_part = sql.split("INSERT INTO subscriptions (", 1)[1].split(")", 1)[0]
    cols = [c.strip() for c in cols_part.split(",")]
    # user_id, <fields...>, created_at, updated_at — значения только у user_id и fields
    return dict(zip(cols[:-2], args, strict=True))


def _active_row(plan: str):
    return FakeRecord(status="active", current_period_end=datetime.now(timezone.utc) + timedelta(days=200), plan=plan)


async def test_upsert_does_not_switch_plan_of_active_year_subscription():
    conn = FakeConn(_active_row("year"))
    await db.upsert_subscription(42, conn=conn, plan="month", status="active")
    written = _written_columns(conn)
    assert "plan" not in written
    assert written["status"] == "active"


async def test_upsert_allows_same_plan_on_active_subscription():
    conn = FakeConn(_active_row("year"))
    await db.upsert_subscription(42, conn=conn, plan="year")
    assert _written_columns(conn)["plan"] == "year"


async def test_upsert_allows_plan_change_after_expiry():
    expired = FakeRecord(
        status="active", current_period_end=datetime.now(timezone.utc) - timedelta(days=1), plan="year"
    )
    conn = FakeConn(expired)
    await db.upsert_subscription(42, conn=conn, plan="month")
    assert _written_columns(conn)["plan"] == "month"


async def test_upsert_does_not_shorten_active_period():
    conn = FakeConn(_active_row("month"))
    await db.upsert_subscription(42, conn=conn, current_period_end=datetime.now(timezone.utc) + timedelta(days=1))
    assert "current_period_end" not in _written_columns(conn)


async def test_upsert_with_all_fields_dropped_is_valid_sql():
    # раньше: "INSERT INTO subscriptions (user_id, , created_at, ...)" → синтаксическая ошибка
    conn = FakeConn(_active_row("year"))
    await db.upsert_subscription(42, conn=conn, plan="month")
    sql, args = conn.executed[-1]
    assert ", ," not in sql
    assert args == (42,)
