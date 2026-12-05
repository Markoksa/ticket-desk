import time

import pytest

from conftest import add_agent
from ticketdesk.service import TicketError, TicketService, render_canned, sla_status, triage


def open_ticket(svc, text="hello", user="u1", ws="telegram:main", now=None):
    svc.ensure_workspace(ws, "telegram", "TG")
    return svc.open_or_append(ws, "telegram", user, "Sam", "c1", text, now=now)


def test_triage_sets_priority_and_tags():
    assert triage("URGENT my server is down")[0] == "urgent"
    assert triage("I was charged twice, need a refund") == ("high", ["billing"])
    assert triage("I forgot my password") == ("normal", ["account"])
    assert triage("how can I change my name?")[0] == "low"
    assert triage("hello there") == ("normal", [])
    assert triage("the bot crashed, refund me") == ("high", ["bug", "billing"])


def test_second_message_lands_on_the_open_ticket(service):
    first, created = open_ticket(service, "first")
    second, created2 = open_ticket(service, "second")
    assert created and not created2 and first["id"] == second["id"]
    assert [m["body"] for m in service.messages(first["id"])] == ["first", "second"]
    other, created3 = open_ticket(service, "mine", user="u2")
    assert created3 and other["id"] != first["id"]
    service.ensure_workspace("discord:9", "discord", "Other")
    elsewhere, created4 = service.open_or_append("discord:9", "discord", "u1", "Sam", "t1", "hi")
    assert created4                                                    # same person, different server, separate ticket


def test_status_flow_with_agent_and_customer_replies(service, settings):
    t, _ = open_ticket(service)
    tid = t["id"]
    service.add_message(tid, "note", "ann", "checking")
    assert service.get(tid)["status"] == "open" and service.get(tid)["first_response_at"] is None   # notes are not replies
    service.add_message(tid, "agent", "ann", "Try this")
    assert service.get(tid)["status"] == "pending" and service.get(tid)["first_response_at"] is not None
    service.add_message(tid, "user", "Sam", "Thanks, one more thing")
    assert service.get(tid)["status"] == "open"
    service.close(tid)
    assert service.get(tid)["status"] == "closed" and service.get(tid)["closed_at"]
    with pytest.raises(TicketError):
        service.close(tid)
    service.add_message(tid, "user", "Sam", "still broken")
    assert service.get(tid)["status"] == "open" and service.get(tid)["closed_at"] is None
    with pytest.raises(TicketError):
        service.reopen(tid)


def test_auto_assignment_balances_load_and_skips_away_agents(service, settings):
    add_agent(settings, "ann"); add_agent(settings, "bob"); add_agent(settings, "cat", available=False)
    owners = []
    for i in range(4):
        t, _ = open_ticket(service, f"q{i}", user=f"u{i}")
        owners.append(service.conn.execute("SELECT username FROM agents WHERE id=?", (t["assignee_id"],)).fetchone()[0])
    assert sorted(owners) == ["ann", "ann", "bob", "bob"]               # evenly split, away agent never picked


def test_no_agents_means_unassigned(service):
    t, _ = open_ticket(service)
    assert t["assignee_id"] is None


def test_assign_and_priority_validation(service, settings):
    add_agent(settings, "ann")
    t, _ = open_ticket(service)
    service.assign(t["id"], 1)
    assert service.get(t["id"])["assignee_id"] == 1
    service.assign(t["id"], None)
    with pytest.raises(TicketError):
        service.assign(t["id"], 99)
    service.set_priority(t["id"], "urgent")
    with pytest.raises(TicketError):
        service.set_priority(t["id"], "whenever")
    with pytest.raises(TicketError):
        service.get(12345)


def test_sla_states():
    base = {"priority": "high", "created_at": 1000.0, "first_response_at": None, "status": "open"}
    assert sla_status(base, now=1000 + 30 * 60).state == "ok" and round(sla_status(base, now=1000 + 30 * 60).minutes_left) == 30
    assert sla_status(base, now=1000 + 90 * 60).state == "breached"
    assert sla_status({**base, "first_response_at": 1000 + 10 * 60}).state == "met"
    assert sla_status({**base, "first_response_at": 1000 + 120 * 60}).state == "breached"
    assert sla_status({**base, "status": "closed"}).state == "none"


def test_rating_rules(service):
    t, _ = open_ticket(service)
    with pytest.raises(TicketError, match="after it is closed"):
        service.rate(t["id"], "u1", 5)
    service.close(t["id"])
    with pytest.raises(TicketError, match="not your ticket"):
        service.rate(t["id"], "someone-else", 5)
    with pytest.raises(TicketError, match="1 to 5"):
        service.rate(t["id"], "u1", 6)
    service.rate(t["id"], "u1", 4)
    with pytest.raises(TicketError, match="Already rated"):
        service.rate(t["id"], "u1", 1)
    assert service.get(t["id"])["rating"] == 4


def test_canned_suggestion_and_rendering(service):
    service.conn.execute("INSERT INTO canned (title, body, keywords) VALUES ('Refund policy', 'Hi {user}, {agent} here about {ticket}.', 'refund money charged')")
    service.conn.execute("INSERT INTO canned (title, body, keywords) VALUES ('Reset password', 'Use the reset link.', 'password reset login')")
    service.conn.commit()
    t, _ = open_ticket(service, "I was charged twice, I want my money back")
    assert service.suggest_canned(t["id"])["title"] == "Refund policy"
    t2, _ = open_ticket(service, "Nothing relevant here", user="u2")
    assert service.suggest_canned(t2["id"]) is None
    assert render_canned("Hi {user}, {agent} here about {ticket}.", "Sam", "ann", 7) == "Hi Sam, ann here about #7."


def test_list_filters_and_search(service, settings):
    add_agent(settings, "ann")
    a, _ = open_ticket(service, "billing question about invoice", user="u1")
    b, _ = open_ticket(service, "bot is down!!", user="u2")
    service.close(a["id"])
    service.assign(b["id"], None)
    assert [r["id"] for r in service.list(status="live")] == [b["id"]]
    assert [r["id"] for r in service.list(status="closed")] == [a["id"]]
    assert [r["id"] for r in service.list(status="all")][0] == b["id"]            # live tickets first
    assert [r["id"] for r in service.list(assignee="none")] == [b["id"]]
    assert [r["id"] for r in service.list(search="invoice", status="all")] == [a["id"]]
    assert service.list(search="nonexistent") == []
    assert [r["id"] for r in service.list(assignee="me", me=1, status="all")] == [a["id"]]


def test_stats(service, settings):
    add_agent(settings, "ann")
    now = time.time()
    t, _ = open_ticket(service, "refund please", now=now - 7200)               # high priority: 60 min SLA
    service.add_message(t["id"], "agent", "ann", "On it", now=now - 7200 + 600)   # answered in 10 min
    service.close(t["id"], now=now - 3600)
    service.rate(t["id"], "u1", 5)
    u, _ = open_ticket(service, "slow one", user="u2", now=now - 90000)
    service.add_message(u["id"], "agent", "ann", "Sorry", now=now - 90000 + 3600 * 6)   # 6 h on a normal ticket (4 h SLA)
    s = service.stats(now)
    assert s["total"] == 2 and s["by_status"] == {"open": 0, "pending": 1, "closed": 1}
    assert round(s["avg_first_response_min"]) == round((10 + 360) / 2)
    assert s["sla_breach_pct"] == 50.0 and s["csat"] == 5 and s["rated"] == 1
    assert round(s["avg_resolution_min"]) == 60
    assert s["per_workspace"][0]["tickets"] == 2 and s["per_agent"][0]["closed"] == 1
    assert len(s["per_day"]) >= 1


def test_empty_stats(service):
    s = service.stats()
    assert s["total"] == 0 and s["avg_first_response_min"] is None and s["csat"] is None and s["sla_breach_pct"] is None
