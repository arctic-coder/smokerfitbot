# tests/test_autobilling.py
from unittest.mock import AsyncMock, patch

import billing.service as svc


async def test_no_due_subscriptions():
    with (
        patch("db.list_due_subscriptions", new=AsyncMock(return_value=[])) as m_list_due,
        patch("billing.service.charge_recurring", new=AsyncMock()) as m_charge_recurring,
    ):
        result = await svc.charge_due_subscriptions()  # notifier по умолчанию None
    assert result == {"succeeded": 0, "pending": 0, "failed": 0, "skipped": 0}
    m_charge_recurring.assert_not_awaited()
    m_list_due.assert_awaited_once()


async def test_due_subscriptions_various_results():
    due_users = [101, 202, 303, 404]
    outcomes = {101: "succeeded", 202: "pending", 303: "failed", 404: "skipped"}

    async def fake_charge(user_id: int, notifier=None):
        return outcomes[user_id]

    with (
        patch("db.list_due_subscriptions", new=AsyncMock(return_value=due_users)) as m_list_due,
        patch("billing.service.charge_recurring", new=AsyncMock(side_effect=fake_charge)) as m_charge_recurring,
    ):
        result = await svc.charge_due_subscriptions()
    expected = {"succeeded": 0, "pending": 0, "failed": 0, "skipped": 0}
    for o in outcomes.values():
        expected[o] += 1
    assert result == expected
    m_list_due.assert_awaited_once()
    assert m_charge_recurring.await_count == len(due_users)


async def test_one_user_error_does_not_stop_others():
    async def fake_charge(user_id: int, notifier=None):
        if user_id == 202:
            raise RuntimeError("yookassa down")
        return "succeeded"

    with (
        patch("db.list_due_subscriptions", new=AsyncMock(return_value=[101, 202, 303])),
        patch("billing.service.charge_recurring", new=AsyncMock(side_effect=fake_charge)) as m_charge_recurring,
    ):
        result = await svc.charge_due_subscriptions()
    assert m_charge_recurring.await_count == 3
    assert result["succeeded"] == 2
    assert result["error"] == 1
