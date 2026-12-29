# tests/test_precharge.py
from unittest.mock import AsyncMock, patch

import billing.service as svc


def _sub(retry_attempts: int = 0, precharge_notified: bool = False) -> tuple:
    # (user_id, status, payment_method_id, current_period_end, next_charge_at,
    #  amount, currency, email, created_at, updated_at, plan, retry_attempts, precharge_notified)
    return (42, "active", "pm_123", None, None, 39900, "RUB", "u@test.com", None, None, "month",
            retry_attempts, precharge_notified)  # fmt: skip


async def test_precharge_sent_once_and_marked():
    notifier = AsyncMock()
    with (
        patch("billing.service.list_precharge_subscriptions", new=AsyncMock(return_value=[42])),
        patch("billing.service.get_subscription", new=AsyncMock(return_value=_sub())),
        patch("billing.service.mark_precharge_sent", new=AsyncMock()) as m_mark,
    ):
        sent = await svc.send_precharge_notifications(notifier=notifier)
    assert sent == 1
    notifier.assert_awaited_once_with(42, "precharge", {"plan": "month"})
    m_mark.assert_awaited_once_with(42)


async def test_precharge_skipped_if_already_sent():
    notifier = AsyncMock()
    with (
        patch("billing.service.list_precharge_subscriptions", new=AsyncMock(return_value=[42])),
        patch("billing.service.get_subscription", new=AsyncMock(return_value=_sub(precharge_notified=True))),
        patch("billing.service.mark_precharge_sent", new=AsyncMock()) as m_mark,
    ):
        sent = await svc.send_precharge_notifications(notifier=notifier)
    assert sent == 0
    notifier.assert_not_awaited()
    m_mark.assert_not_awaited()


async def test_precharge_skipped_on_retry():
    # Это уже ретрай — не шлём precharge
    notifier = AsyncMock()
    with (
        patch("billing.service.list_precharge_subscriptions", new=AsyncMock(return_value=[42])),
        patch("billing.service.get_subscription", new=AsyncMock(return_value=_sub(retry_attempts=1))),
        patch("billing.service.mark_precharge_sent", new=AsyncMock()) as m_mark,
    ):
        sent = await svc.send_precharge_notifications(notifier=notifier)
    assert sent == 0
    notifier.assert_not_awaited()
    m_mark.assert_not_awaited()
