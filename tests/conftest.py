import re

import pytest
from fastapi.testclient import TestClient

from ticketdesk.config import Settings
from ticketdesk.db import connect, init_db
from ticketdesk.notifiers import Router
from ticketdesk.service import TicketService
from ticketdesk.web import create_app


class FakeNotifier:
    def __init__(self):
        self.sent, self.rating_asked, self.fail = [], [], False

    async def send(self, ticket, text):
        if self.fail:
            raise RuntimeError("customer blocked the bot")
        self.sent.append((ticket["id"], text))

    async def ask_rating(self, ticket):
        self.rating_asked.append(ticket["id"])


@pytest.fixture
def settings(tmp_path):
    return Settings(database_path=str(tmp_path / "t.db"), secret_key="test-secret", discord_token="", telegram_token="")


@pytest.fixture
def service(settings):
    return TicketService(init_db(settings.database_path))


@pytest.fixture
def notifier():
    return FakeNotifier()


@pytest.fixture
def app(settings, notifier):
    router = Router()
    router.register("telegram", notifier)
    router.register("discord", notifier)
    return create_app(settings, router)


def add_agent(settings, name, admin=False, available=True):
    from ticketdesk import security
    import time
    conn = connect(settings.database_path)
    conn.execute("INSERT INTO agents (username, pw_hash, is_admin, available, created_at) VALUES (?,?,?,?,?)",
                 (name, security.hash_password("correct horse battery"), int(admin), int(available), time.time()))
    conn.commit()
    conn.close()


def new_ticket(settings, text="How do I reset my password?", user="u1", name="Sam", platform="telegram", workspace="telegram:main"):
    conn = connect(settings.database_path)
    svc = TicketService(conn)
    svc.ensure_workspace(workspace, platform, "Support" if platform == "telegram" else "Test server", "1")
    ticket, _ = svc.open_or_append(workspace, platform, user, name, f"chat-{user}", text)
    conn.close()
    return ticket["id"]


class Browser:
    def __init__(self, app):
        self.http = TestClient(app, follow_redirects=False)

    def token(self, path="/login"):
        html = self.http.get(path, headers={"accept": "text/html"}).text
        return re.search(r'name="csrf" value="([^"]+)"', html).group(1)

    def get(self, path):
        return self.http.get(path, headers={"accept": "text/html"})

    def post(self, path, data=None, page="/login"):
        return self.http.post(path, data={**(data or {}), "csrf": self.token(page)})

    def login(self, name, password="correct horse battery"):
        return self.http.post("/login", data={"username": name, "password": password, "csrf": self.token("/login")})


@pytest.fixture
def browser(app):
    return lambda: Browser(app)


@pytest.fixture
def staff(app, settings, browser):
    """An admin 'boss' and an ordinary agent 'ann', both logged in."""
    add_agent(settings, "boss", admin=True)
    add_agent(settings, "ann")
    boss, ann = browser(), browser()
    assert boss.login("boss").status_code == 303 and ann.login("ann").status_code == 303
    return boss, ann
