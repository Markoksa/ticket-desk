"""Telegram side: a small Bot API client over httpx (long polling) and the update handler."""
import asyncio

import httpx

from .service import TicketError, TicketService

WORKSPACE = "telegram:main"
WELCOME = ("Hi! Send me your question and a support agent will answer here.\n"
           "/status shows your ticket, /close closes it.")


class TelegramAPI:
    def __init__(self, token: str, client: httpx.AsyncClient, base_url: str = "https://api.telegram.org"):
        self.client = client
        self.base = f"{base_url.rstrip('/')}/bot{token}"

    async def call(self, method: str, **params):
        resp = await self.client.post(f"{self.base}/{method}", json=params, timeout=params.get("timeout", 0) + 15)
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {data.get('description', resp.status_code)}")
        return data["result"]

    async def get_updates(self, offset: int, timeout: int = 25):
        return await self.call("getUpdates", offset=offset, timeout=timeout, allowed_updates=["message", "callback_query"])

    async def send_message(self, chat_id, text: str, reply_markup: dict | None = None):
        params = {"chat_id": chat_id, "text": text}
        if reply_markup:
            params["reply_markup"] = reply_markup
        return await self.call("sendMessage", **params)

    async def answer_callback(self, callback_id: str, text: str = ""):
        return await self.call("answerCallbackQuery", callback_query_id=callback_id, text=text)


def rating_keyboard(ticket_id: int) -> dict:
    return {"inline_keyboard": [[{"text": "⭐" * n, "callback_data": f"rate:{ticket_id}:{n}"} for n in range(1, 6)]]}


class TelegramNotifier:
    def __init__(self, api: TelegramAPI):
        self.api = api

    async def send(self, ticket, text: str) -> None:
        await self.api.send_message(ticket["chat_ref"], text)

    async def ask_rating(self, ticket) -> None:
        await self.api.send_message(ticket["chat_ref"], f"Your ticket #{ticket['id']} was closed. How did we do?", rating_keyboard(ticket["id"]))


class TelegramBot:
    def __init__(self, api: TelegramAPI, service: TicketService, router=None):
        self.api, self.service, self.router = api, service, router
        self.offset = 0
        self.service.ensure_workspace(WORKSPACE, "telegram", "Telegram")

    async def handle_update(self, update: dict) -> None:
        if "callback_query" in update:
            return await self._rating(update["callback_query"])
        msg = update.get("message")
        if not msg or msg.get("chat", {}).get("type") != "private" or "text" not in msg:
            return
        chat_id, text = msg["chat"]["id"], msg["text"].strip()
        sender = msg.get("from", {})
        name = sender.get("first_name") or sender.get("username") or str(chat_id)
        user_ref = str(sender.get("id", chat_id))
        if text.startswith("/start"):
            return await self._reply(chat_id, WELCOME)
        if text.startswith("/status"):
            ticket = self.service.active_ticket_for(WORKSPACE, user_ref)
            return await self._reply(chat_id, f"Ticket #{ticket['id']} is {ticket['status']}." if ticket else "You have no open ticket. Just write to me to open one.")
        if text.startswith("/close"):
            ticket = self.service.active_ticket_for(WORKSPACE, user_ref)
            if not ticket:
                return await self._reply(chat_id, "You have no open ticket.")
            self.service.close(ticket["id"])
            self.service.add_message(ticket["id"], "system", "customer", "Closed by the customer")
            return await self._after_close(self.service.get(ticket["id"]))
        if text.startswith("/"):
            return await self._reply(chat_id, "I don't know that command. Just write your question.")
        ticket, created = self.service.open_or_append(WORKSPACE, "telegram", user_ref, name, str(chat_id), text)
        if created:
            await self._reply(chat_id, f"Ticket #{ticket['id']} opened. An agent will reply here.")

    async def _rating(self, query: dict) -> None:
        try:
            _, ticket_id, stars = query["data"].split(":")
            self.service.rate(int(ticket_id), str(query["from"]["id"]), int(stars))
            answer = "Thank you for your feedback!"
        except (TicketError, ValueError, KeyError) as exc:
            answer = str(exc) if isinstance(exc, TicketError) else "That button is not valid."
        await self.api.answer_callback(query["id"], answer)

    async def _after_close(self, ticket) -> None:
        notifier = self.router._by_platform.get("telegram") if self.router else None
        if notifier:
            await notifier.ask_rating(ticket)
        else:
            await self.api.send_message(ticket["chat_ref"], f"Ticket #{ticket['id']} closed.", rating_keyboard(ticket["id"]))

    async def _reply(self, chat_id, text: str) -> None:
        await self.api.send_message(chat_id, text)

    async def run_polling(self) -> None:
        """Runs until cancelled. Network errors back off and retry, so a Telegram hiccup never kills the bot."""
        delay = 1
        while True:
            try:
                for update in await self.api.get_updates(self.offset):
                    self.offset = update["update_id"] + 1
                    try:
                        await self.handle_update(update)
                    except Exception as exc:
                        print(f"[telegram] update {update['update_id']} failed: {type(exc).__name__}: {exc}")
                delay = 1
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[telegram] polling error: {type(exc).__name__}: {exc}; retrying in {delay}s")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
