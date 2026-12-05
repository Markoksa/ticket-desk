import asyncio
import json
import types

import httpx
import pytest

from ticketdesk.discord_bot import DeskClient, RatingView, classify_thread_message
from ticketdesk.notifiers import Router
from ticketdesk.service import TicketService
from ticketdesk.telegram_bot import WORKSPACE, TelegramAPI, TelegramBot, TelegramNotifier, rating_keyboard


class FakeTelegram:
    """Stands in for api.telegram.org and keeps what the bot sent."""

    def __init__(self):
        self.calls, self.updates, self.fail_next = [], [], 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        params = json.loads(request.content)
        if method == "getUpdates":
            if self.fail_next:
                self.fail_next -= 1
                return httpx.Response(502, json={"ok": False, "description": "bad gateway"})
            batch, self.updates = self.updates, []
            return httpx.Response(200, json={"ok": True, "result": batch})
        self.calls.append((method, params))
        return httpx.Response(200, json={"ok": True, "result": True})

    def texts(self):
        return [p["text"] for m, p in self.calls if m == "sendMessage"]


@pytest.fixture
def tg(service):
    fake = FakeTelegram()
    api = TelegramAPI("123:abc", httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))
    return fake, TelegramBot(api, service), service


def msg(text, user=7, chat=7, kind="private", name="Sam"):
    return {"update_id": 1, "message": {"chat": {"id": chat, "type": kind}, "from": {"id": user, "first_name": name}, "text": text}}


def test_telegram_ticket_lifecycle(tg):
    fake, bot, svc = tg
    run = lambda u: asyncio.run(bot.handle_update(u))
    run(msg("/start"))
    assert "Send me your question" in fake.texts()[-1]
    run(msg("/status"))
    assert "no open ticket" in fake.texts()[-1]
    run(msg("Hello, my bot crashed on startup"))
    ticket = svc.active_ticket_for(WORKSPACE, "7")
    assert ticket["priority"] == "high" and "Ticket #1 opened" in fake.texts()[-1] and ticket["chat_ref"] == "7"
    sent = len(fake.calls)
    run(msg("it says error 500"))
    assert len(fake.calls) == sent                                       # no second ticket, no spam
    assert len(svc.messages(ticket["id"])) == 2
    run(msg("/status"))
    assert "is open" in fake.texts()[-1]
    run(msg("/close"))
    last = fake.calls[-1]
    assert svc.get(ticket["id"])["status"] == "closed" and last[1]["reply_markup"]["inline_keyboard"][0][4]["callback_data"] == f"rate:{ticket['id']}:5"
    run(msg("/close"))
    assert "no open ticket" in fake.texts()[-1]
    run(msg("/nonsense"))
    assert "don't know that command" in fake.texts()[-1]


def test_telegram_ignores_groups_and_non_text(tg):
    fake, bot, svc = tg
    asyncio.run(bot.handle_update(msg("hi all", kind="group")))
    asyncio.run(bot.handle_update({"update_id": 2, "message": {"chat": {"id": 7, "type": "private"}, "from": {"id": 7}, "photo": []}}))
    assert fake.calls == [] and svc.list(status="all") == []


def test_telegram_rating_buttons(tg):
    fake, bot, svc = tg
    asyncio.run(bot.handle_update(msg("question about billing")))
    svc.close(1)
    cb = lambda data, user=7: {"update_id": 3, "callback_query": {"id": "cb1", "from": {"id": user}, "data": data}}
    asyncio.run(bot.handle_update(cb("rate:1:9")))
    assert "1 to 5" in fake.calls[-1][1]["text"]
    asyncio.run(bot.handle_update(cb("rate:1:4", user=666)))
    assert "not your ticket" in fake.calls[-1][1]["text"] and svc.get(1)["rating"] is None
    asyncio.run(bot.handle_update(cb("rate:1:4")))
    assert "Thank you" in fake.calls[-1][1]["text"] and svc.get(1)["rating"] == 4
    asyncio.run(bot.handle_update(cb("rate:1:2")))
    assert "Already rated" in fake.calls[-1][1]["text"]
    asyncio.run(bot.handle_update(cb("garbage")))
    assert "not valid" in fake.calls[-1][1]["text"]


def test_polling_survives_errors_and_processes_updates(tg, monkeypatch):
    fake, bot, svc = tg
    sleeps = []
    real_sleep = asyncio.sleep
    async def quick_sleep(seconds):
        sleeps.append(seconds)
        await real_sleep(0)
    monkeypatch.setattr("ticketdesk.telegram_bot.asyncio.sleep", quick_sleep)
    fake.fail_next = 2
    fake.updates = [{**msg("first question"), "update_id": 10}, {**msg("second", user=8, chat=8, name="Ann"), "update_id": 11}]
    async def go():
        task = asyncio.create_task(bot.run_polling())
        for _ in range(50):
            await real_sleep(0.01)
            if len(svc.list(status="all")) == 2:
                break
        task.cancel()
    asyncio.run(go())
    assert len(svc.list(status="all")) == 2 and bot.offset == 12
    assert [x for x in sleeps if x][:2] == [1, 2]                                           # exponential backoff after failures


def test_telegram_notifier_and_router(tg):
    fake, bot, svc = tg
    asyncio.run(bot.handle_update(msg("hello")))
    ticket = svc.get(1)
    router = Router()
    with pytest.raises(RuntimeError, match="not running"):
        asyncio.run(router.send(ticket, "x"))
    router.register("telegram", TelegramNotifier(bot.api))
    asyncio.run(router.send(ticket, "Hi from support"))
    assert fake.calls[-1][1] == {"chat_id": "7", "text": "Hi from support"}
    asyncio.run(router.ask_rating(ticket))
    assert fake.calls[-1][1]["reply_markup"] == rating_keyboard(1)


def test_telegram_api_error_is_raised():
    api = TelegramAPI("1:x", httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403, json={"ok": False, "description": "bot was blocked by the user"}))))
    with pytest.raises(RuntimeError, match="blocked by the user"):
        asyncio.run(api.send_message(1, "hi"))


# ---------- Discord ----------
def test_discord_thread_message_classification():
    ticket = {"user_ref": "42"}
    assert classify_thread_message(ticket, 42, False) == "user"
    assert classify_thread_message(ticket, 42, True) == "user"
    assert classify_thread_message(ticket, 7, True) == "agent"
    assert classify_thread_message(ticket, 7, False) is None


def test_discord_client_only_serves_allowed_servers(service):
    client = DeskClient(service, {111})
    assert client.permitted(types.SimpleNamespace(id=111)) and not client.permitted(types.SimpleNamespace(id=222)) and not client.permitted(None)
    assert DeskClient(service).permitted(types.SimpleNamespace(id=222))
    assert client.intents.message_content
    assert {c.name for c in client.tree.get_commands()} == {"setup", "ticket", "close"}
    assert client.workspace_key(types.SimpleNamespace(id=111)) == "discord:111"


def test_discord_rating_view_records_stars_once(service):
    service.ensure_workspace("discord:1", "discord", "S")
    t, _ = service.open_or_append("discord:1", "discord", "42", "Sam", "99", "help")
    service.close(t["id"])
    replies = []
    class Interaction:
        def __init__(self, uid):
            self.user = types.SimpleNamespace(id=uid)
            self.response = types.SimpleNamespace(send_message=self._send)
        async def _send(self, text, ephemeral=False):
            replies.append(text)
    async def go():
        view = RatingView(service, t["id"], "42")
        assert len(view.children) == 5
        await view.children[4].callback(Interaction(7))                  # a stranger clicks 5 stars
        await view.children[2].callback(Interaction(42))                 # the customer clicks 3 stars
        await view.children[4].callback(Interaction(42))                 # clicking again is refused
    asyncio.run(go())
    assert "not your ticket" in replies[0] and "Thank you" in replies[1] and "Already rated" in replies[2]
    assert service.get(t["id"])["rating"] == 3
