"""How a message gets back to the customer. Each platform registers one notifier."""
from typing import Protocol


class Notifier(Protocol):
    async def send(self, ticket, text: str) -> None: ...
    async def ask_rating(self, ticket) -> None: ...


class Router:
    def __init__(self):
        self._by_platform: dict[str, Notifier] = {}

    def register(self, platform: str, notifier: Notifier) -> None:
        self._by_platform[platform] = notifier

    def available(self, platform: str) -> bool:
        return platform in self._by_platform

    async def send(self, ticket, text: str) -> None:
        notifier = self._by_platform.get(ticket["platform"])
        if notifier is None:
            raise RuntimeError(f"the {ticket['platform']} bot is not running")
        await notifier.send(ticket, text)

    async def ask_rating(self, ticket) -> None:
        notifier = self._by_platform.get(ticket["platform"])
        if notifier is not None:
            await notifier.ask_rating(ticket)
