"""One process: the web panel plus whichever bots have a token. Run with `python -m ticketdesk`."""
import asyncio

import httpx
import uvicorn

from .config import Settings
from .db import connect
from .discord_bot import DeskClient, DiscordNotifier
from .notifiers import Router
from .service import TicketService
from .telegram_bot import TelegramAPI, TelegramBot, TelegramNotifier
from .web import create_app


def build(settings: Settings | None = None):
    settings = settings or Settings()
    router = Router()

    async def guarded(name, job):
        """One bot failing (for example a wrong token) must not take the other bot or the panel down."""
        try:
            await job
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[{name}] bot stopped: {type(exc).__name__}: {exc}")

    async def run_bots(app):
        service = TicketService(connect(settings.database_path))
        jobs = []
        if settings.telegram_token:
            api = TelegramAPI(settings.telegram_token, httpx.AsyncClient(), settings.telegram_api)
            router.register("telegram", TelegramNotifier(api))
            bot = TelegramBot(api, service, router)
            jobs.append(("telegram", bot.run_polling()))
            print("Telegram bot started")
        if settings.discord_token:
            client = DeskClient(service, settings.allowed_guilds, router)
            router.register("discord", DiscordNotifier(client))
            jobs.append(("discord", client.start(settings.discord_token)))
            print("Discord bot started")
        if not jobs:
            print("No bot tokens set: only the web panel is running. Set TELEGRAM_BOT_TOKEN and/or DISCORD_TOKEN.")
        await asyncio.gather(*(guarded(name, job) for name, job in jobs))

    return create_app(settings, router, background=run_bots), settings


def run() -> None:
    app, settings = build()
    uvicorn.run(app, host=settings.host, port=settings.port)
