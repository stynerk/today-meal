import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from .service import format_breakfast_reminder, format_proposal, format_shopping
from .state import BREAKFAST_REMINDER, REMINDER_HELD, Store

log = logging.getLogger(__name__)
Send = Callable[[dict[str, Any], str], Awaitable[int]]


class DeliverySkipped(Exception):
    """A queued meal message is no longer eligible to send."""


async def dispatch_pending(store: Store, send: Send) -> None:
    store.hold_interrupted_deliveries()
    while (message := store.take_delivery()) is not None:
        if message["kind"] in ("household", "clarification"):
            content = message["payload"]["label"]
        elif message["kind"] == "menu":
            content = format_proposal(message["payload"])
        elif message["kind"] == BREAKFAST_REMINDER:
            if message["proposal_state"] not in ("accepted", "offered"):
                store.finish_delivery(message, None, REMINDER_HELD)
                continue
            content = format_breakfast_reminder(
                message["payload"], confirmed=message["proposal_state"] == "accepted"
            )
        else:
            content = format_shopping(message["payload"])
        try:
            message_id = await asyncio.wait_for(send(message, content), timeout=45)
        except DeliverySkipped as exc:
            store.finish_delivery(message, None, str(exc))
        except Exception as exc:  # noqa: BLE001 — a failed transport can still have accepted the message.
            # The API may have accepted the request before a timeout/network failure.
            # Record the hold instead of risking duplicate notifications on retry.
            store.finish_delivery(
                message, None, f"Discord 발송 상태 확인 필요 ({type(exc).__name__})"
            )
            log.warning("제안 발송 확인 필요 (%s)", type(exc).__name__)
        else:
            store.finish_delivery(message, message_id)
