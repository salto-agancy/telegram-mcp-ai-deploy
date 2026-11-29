"""Per-chat delivery permissions and short-lived proposals for the owner."""

import asyncio
import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta

from fastmcp.exceptions import ToolError
from telethon import utils
from telethon.errors import RandomIdDuplicateError
from telethon.tl.functions.messages import SendMessageRequest

DELIVERY_MODES = {"read", "draft", "confirm", "schedule", "direct"}
PROPOSAL_TIMEOUT = 600


def schedule_time(value):
    try:
        result = datetime.fromisoformat(value)
        now = datetime.now(UTC)
        if result.tzinfo is not None and now + timedelta(minutes=1) <= result <= now + timedelta(days=30):
            return result.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        pass
    raise ToolError("Укажите время с часовым поясом от одной минуты до 30 дней вперёд.")  # noqa: RUF001


class Delivery:
    def __init__(self, telegram):
        self.telegram = telegram
        self.proposals = {}

    def clear(self):
        self.proposals.clear()

    async def record(self, key, ref, chat_id, text, request_id, scheduled):
        if not ref or not re.fullmatch(r"[a-zA-Z0-9_-]{16,80}", ref):
            raise ToolError("Разрешите действия для этого приложения в Mini App.")
        if not text.strip() or not re.fullmatch(r"[a-zA-Z0-9_-]{8,80}", request_id):
            raise ToolError("Нужны текст сообщения и постоянный идентификатор запроса.")
        telegram = self.telegram
        async with telegram.lock:
            state = telegram.reading_state(key, chat_id)
            mode = state.get("delivery", {}).get(str(chat_id), "read")
            if mode == "read":
                raise ToolError("Для этого чата разрешено только чтение.")
            if mode != "schedule" and scheduled is not None:
                raise ToolError("Для этого чата нельзя поставить сообщение в расписание.")
            if mode == "schedule":
                scheduled = schedule_time(scheduled).isoformat()
            random_id = int.from_bytes(hmac.digest(key, f"{ref}:{request_id}".encode(), "sha256")[:8], "big", signed=True)
            if mode == "direct":
                await self.send(state, chat_id, text, random_id, None)
                return {"status": "sent"}

            ident = secrets.token_urlsafe(18)
            matching = next((i for i, row in self.proposals.items() if row["random_id"] == random_id), None)
            if matching:
                row = self.proposals[matching]
                if (row["chat_id"], row["text"], row["scheduled"], row["mode"]) != (chat_id, text, scheduled, mode):
                    raise ToolError("Этот идентификатор уже связан с другим запросом.")  # noqa: RUF001
                return {"status": "draft" if mode == "draft" else "awaiting_confirmation", "proposal": matching}
            if len(self.proposals) >= 30:
                raise ToolError("Слишком много черновиков и запросов. Разберите их в Mini App.")

            async def title(client):
                peer = await telegram.allowed_peer(client, state, chat_id)
                return utils.get_display_name(await client.get_entity(peer)) or "Чат Telegram"

            self.proposals[ident] = {
                "ref": ref, "chat_id": chat_id, "chat": await telegram.run(state, title),
                "text": text, "mode": mode, "scheduled": scheduled, "random_id": random_id,
            }
            asyncio.get_running_loop().call_later(PROPOSAL_TIMEOUT, self.proposals.pop, ident, None)
            return {"status": "draft" if mode == "draft" else "awaiting_confirmation", "proposal": ident}

    async def send(self, state, chat_id, text, random_id, scheduled):
        async def deliver(client):
            peer = await self.telegram.allowed_peer(client, state, chat_id)
            try:
                await client(SendMessageRequest(peer, text, no_webpage=True, random_id=random_id,
                                                schedule_date=scheduled))
            except RandomIdDuplicateError:
                # Retrying an uncertain response with the same random_id must never resend.
                raise ToolError("Telegram уже получил запрос с этим идентификатором. Проверьте чат.") from None  # noqa: RUF001

        await self.telegram.run(state, deliver)

    async def manage(self, state, action, value):
        refs = value["writers"]
        delivered = None
        if action in {"approve_delivery", "reject_delivery"}:
            proposal = self.proposals.pop(value.get("id"), None)
            if not proposal or proposal["ref"] not in refs:
                return {"error": "Запрос устарел или приложение отключено."}
            if action == "approve_delivery":
                chat_id = proposal["chat_id"]
                mode = state.get("delivery", {}).get(str(chat_id), "read")
                if mode not in {"confirm", "schedule"} or mode != proposal["mode"]:
                    return {"error": "Права для этого чата изменились."}
                scheduled = schedule_time(proposal["scheduled"]) if mode == "schedule" else None
                await self.send(state, chat_id, proposal["text"], proposal["random_id"], scheduled)
                delivered = mode
        return {"step": "deliveries", "delivered": delivered, "items": [
            {**{field: row[field] for field in ("ref", "chat", "text", "mode", "scheduled")}, "id": ident}
            for ident, row in self.proposals.items() if row["ref"] in refs
        ]}
