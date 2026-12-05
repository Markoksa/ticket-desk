"""The web panel, once as each role: visitor, ordinary agent and admin."""
import re
import time

from conftest import add_agent, new_ticket


# ---------- visitor ----------
def test_first_visit_creates_the_admin_then_closes_setup(app, browser):
    b = browser()
    assert b.get("/").headers["location"] == "/setup"
    assert b.get("/login").headers["location"] == "/setup"
    assert b.http.post("/setup", data={"username": "root", "password": "short", "csrf": b.token("/setup")}).status_code == 400
    assert b.http.post("/setup", data={"username": "root", "password": "correct horse battery", "csrf": b.token("/setup")}).status_code == 303
    assert b.get("/agents").status_code == 200                           # logged in as admin straight away
    other = browser()
    assert other.get("/setup").status_code == 403
    assert other.http.post("/setup", data={"username": "evil", "password": "correct horse battery", "csrf": "x"}).status_code == 403


def test_visitor_cannot_see_anything(app, settings, browser):
    add_agent(settings, "ann")
    tid = new_ticket(settings)
    b = browser()
    for path in ("/tickets", f"/tickets/{tid}", "/canned", "/stats", "/agents"):
        r = b.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/login", path
    assert b.http.get("/health").json() == {"status": "ok"}
    assert b.http.post(f"/tickets/{tid}/reply", data={"body": "hi"}).status_code in (403, 303)


def test_login_wrong_password_lockout_and_csrf(app, settings, browser):
    add_agent(settings, "ann")
    b = browser()
    assert b.login("ann", "nope nope nope").status_code == 400
    assert b.login("ann").status_code == 303
    assert b.http.post("/logout", data={}).status_code == 403             # no csrf token
    b.post("/logout", page="/tickets")
    attacker = browser()
    for _ in range(5):
        attacker.login("ann", "guess guess guess")
    assert attacker.login("ann").status_code == 429


# ---------- agent ----------
def test_agent_sees_tickets_with_filters_and_search(app, settings, staff):
    boss, ann = staff
    a = new_ticket(settings, "I was charged twice, refund please", user="u1", name="Sam")
    b = new_ticket(settings, "how do I invite friends?", user="u2", name="Lee", platform="discord", workspace="discord:5")
    page = ann.get("/tickets").text
    assert "charged twice" in page or "refund" in page and "Sam" in page and "Lee" in page
    assert "Test server" in page and "Support" in page
    assert "Lee" not in ann.get("/tickets?workspace=telegram:main").text
    assert "Sam" not in ann.get("/tickets?q=invite").text and "Lee" in ann.get("/tickets?q=invite").text
    assert "No tickets match" in ann.get("/tickets?q=zzzz").text
    assert "No tickets match" in ann.get("/tickets?status=closed").text


def test_agent_replies_and_customer_gets_it(app, settings, staff, notifier):
    boss, ann = staff
    tid = new_ticket(settings, "I cannot log in")
    r = ann.post(f"/tickets/{tid}/reply", {"body": "Try resetting your password"}, page=f"/tickets/{tid}")
    assert r.status_code == 303
    assert notifier.sent == [(tid, "Try resetting your password")]
    page = ann.get(f"/tickets/{tid}").text
    assert "Try resetting your password" in page and "NOT delivered" not in page and "pending" in page
    assert "met" in page or "reply SLA" in page


def test_reply_that_cannot_be_delivered_is_flagged_not_lost(app, settings, staff, notifier):
    boss, ann = staff
    tid = new_ticket(settings)
    notifier.fail = True
    r = ann.post(f"/tickets/{tid}/reply", {"body": "Hello?"}, page=f"/tickets/{tid}")
    assert r.status_code == 303
    page = ann.get(f"/tickets/{tid}").text
    assert "NOT delivered to the customer: customer blocked the bot" in page or "NOT delivered" in page


def test_internal_notes_never_reach_the_customer(app, settings, staff, notifier):
    boss, ann = staff
    tid = new_ticket(settings)
    ann.post(f"/tickets/{tid}/reply", {"body": "customer is on the free plan", "internal": "1"}, page=f"/tickets/{tid}")
    assert notifier.sent == []
    assert "internal note" in ann.get(f"/tickets/{tid}").text
    assert "open" in ann.get(f"/tickets/{tid}").text                       # a note does not count as the first reply


def test_close_asks_for_rating_and_blocks_replies_until_reopened(app, settings, staff, notifier):
    boss, ann = staff
    tid = new_ticket(settings)
    ann.post(f"/tickets/{tid}/close", page=f"/tickets/{tid}")
    assert notifier.rating_asked == [tid]
    page = ann.get(f"/tickets/{tid}").text
    assert "closed" in page and "Reopen" in page and 'name="body"' not in page
    ann.post(f"/tickets/{tid}/reply", {"body": "still there?"}, page=f"/tickets/{tid}")
    assert notifier.sent == []
    assert ann.post(f"/tickets/{tid}/close", page=f"/tickets/{tid}").status_code == 400
    ann.post(f"/tickets/{tid}/reopen", page=f"/tickets/{tid}")
    assert "Close ticket" in ann.get(f"/tickets/{tid}").text


def test_assign_priority_and_unknown_ticket(app, settings, staff):
    boss, ann = staff
    tid = new_ticket(settings)
    assert ann.post(f"/tickets/{tid}/priority", {"priority": "urgent"}, page=f"/tickets/{tid}").status_code == 303
    assert ann.post(f"/tickets/{tid}/priority", {"priority": "asap-ish"}, page=f"/tickets/{tid}").status_code == 400
    assert ann.post(f"/tickets/{tid}/assign", {"agent_id": "2"}, page=f"/tickets/{tid}").status_code == 303
    assert ann.post(f"/tickets/{tid}/assign", {"agent_id": "99"}, page=f"/tickets/{tid}").status_code == 400
    page = ann.get(f"/tickets/{tid}").text
    assert re.search(r'<option value="2" selected>ann</option>', page) and re.search(r"<option selected>urgent</option>", page)
    assert ann.get("/tickets/9999").status_code == 404
    assert ann.post("/tickets/9999/close", page="/tickets").status_code == 404


def test_ticket_gets_auto_assigned_to_available_agent(app, settings, staff):
    boss, ann = staff
    tid = new_ticket(settings)
    assert "unassigned" not in ann.get("/tickets").text
    ann.post("/availability", page="/tickets")                              # ann goes away
    boss.post("/availability", page="/tickets")                             # so does the boss
    tid2 = new_ticket(settings, user="u2", name="Lee")
    assert "unassigned" in ann.get(f"/tickets").text
    ann.post(f"/tickets/{tid2}/reply", {"body": "on it"}, page=f"/tickets/{tid2}")   # replying claims an unassigned ticket
    assert "unassigned" not in ann.get("/tickets").text


def test_canned_replies_suggestion_and_prefill(app, settings, staff):
    boss, ann = staff
    assert ann.post("/canned", {"title": "Refund", "body": "x"}, page="/canned").status_code == 403
    assert boss.post("/canned", {"title": "Refund policy", "body": "Hi {user}, this is {agent} about {ticket}. Refunds take 5 days.", "keywords": "refund charged money"}, page="/canned").status_code == 303
    assert "Refund policy" in ann.get("/canned").text and "Add one" not in ann.get("/canned").text
    tid = new_ticket(settings, "I was charged twice, refund me")
    page = ann.get(f"/tickets/{tid}").text
    assert "Suggested saved reply" in page
    cid = re.search(r"/canned/(\d+)", page).group(1)
    filled = ann.get(f"/tickets/{tid}/canned/{cid}").text
    assert f"Hi Sam, this is ann about #{tid}. Refunds take 5 days." in filled
    assert ann.get(f"/tickets/{tid}/canned/999").status_code == 404
    assert boss.post("/canned", {"title": "Refund policy", "body": "dup"}, page="/canned").status_code == 303
    assert "exists" in boss.get("/canned").text
    assert ann.post(f"/canned/{cid}/delete", page="/canned").status_code == 403
    boss.post(f"/canned/{cid}/delete", page="/canned")
    assert "Refund policy" not in boss.get("/canned").text


def test_stats_page_reflects_work_done(app, settings, staff, notifier):
    boss, ann = staff
    tid = new_ticket(settings, "refund please")
    ann.post(f"/tickets/{tid}/reply", {"body": "done"}, page=f"/tickets/{tid}")
    ann.post(f"/tickets/{tid}/close", page=f"/tickets/{tid}")
    page = ann.get("/stats").text
    assert "customer rating" in page and "Support" in page and "ann" in page
    assert re.search(r"<b>1</b>tickets", page) and re.search(r"<b>1</b>closed", page)


# ---------- admin ----------
def test_agent_cannot_manage_agents_but_admin_can(app, settings, staff, browser):
    boss, ann = staff
    assert ann.get("/agents").status_code == 403
    assert ann.post("/agents", {"username": "x", "password": "correct horse battery"}, page="/tickets").status_code == 403
    assert boss.post("/agents", {"username": "cat", "password": "correct horse battery"}, page="/agents").status_code == 303
    assert "cat" in boss.get("/agents").text
    boss.post("/agents", {"username": "cat", "password": "correct horse battery"}, page="/agents")
    assert "taken" in boss.get("/agents").text
    boss.post("/agents", {"username": "zed99", "password": "short"}, page="/agents")
    assert "zed99" not in boss.get("/agents").text
    assert browser().login("cat").status_code == 303


def test_disabling_an_agent_ends_their_session_and_frees_their_tickets(app, settings, staff, browser):
    boss, ann = staff
    boss.post("/availability", page="/tickets")
    tid = new_ticket(settings)
    ann_id = 2
    assert "ann" in boss.get("/tickets").text
    assert boss.post(f"/agents/{ann_id}/disable", page="/agents").status_code == 303
    assert ann.get("/tickets").status_code == 303                           # her session is dead at once
    assert browser().login("ann").status_code == 400
    assert "unassigned" in boss.get("/tickets").text
    boss.post(f"/agents/{ann_id}/enable", page="/agents")
    assert browser().login("ann").status_code == 303
    boss.post(f"/agents/{ann_id}/promote", page="/agents")
    assert re.search(r"ann</td><td>admin", boss.get("/agents").text)
    boss.post(f"/agents/{ann_id}/demote", page="/agents")
    assert boss.post("/agents/1/disable", page="/agents").status_code == 303
    page = boss.get("/agents")                                              # the admin cannot lock themselves out
    assert page.status_code == 200 and "cannot do that" in page.text
    assert boss.post("/agents/1/explode", page="/agents").status_code == 404
    assert boss.post("/agents/999/disable", page="/agents").status_code == 404
