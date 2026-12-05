"""Platform-neutral ticket logic. Discord, Telegram and the web panel all go through this one class."""
import re
import sqlite3
import time
from dataclasses import dataclass

STATUSES = ("open", "pending", "closed")      # pending = waiting for the customer
PRIORITIES = ("low", "normal", "high", "urgent")
SLA_MINUTES = {"urgent": 15, "high": 60, "normal": 240, "low": 1440}

# (words that trigger it, priority it implies, tag)
TRIAGE_RULES = [
    ({"urgent", "asap", "emergency", "immediately", "critical"}, "urgent", None),
    ({"down", "outage", "broken", "crash", "crashed", "error", "bug", "fails", "failing"}, "high", "bug"),
    ({"refund", "charged", "charge", "invoice", "payment", "billing", "paid"}, "high", "billing"),
    ({"password", "login", "locked", "banned", "hacked", "account"}, "normal", "account"),
    ({"how", "question", "where", "can", "help"}, "low", "question"),
]
_RANK = {p: i for i, p in enumerate(PRIORITIES)}
_WORD = re.compile(r"[a-z0-9']+")


def tokens(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


def triage(text: str) -> tuple[str, list[str]]:
    """Guess priority and tags from the first message. Agents can always change both."""
    words = tokens(text)
    priority, tags = "normal", []
    matched = False
    for keywords, rule_priority, tag in TRIAGE_RULES:
        if words & keywords:
            if not matched or _RANK[rule_priority] > _RANK[priority]:
                priority = rule_priority
            matched = True
            if tag and tag not in tags:
                tags.append(tag)
    return priority, tags


@dataclass
class Sla:
    state: str            # "met", "breached", "ok" (still inside the target) or "none"
    minutes_left: float | None = None


def sla_status(ticket: sqlite3.Row, now: float | None = None) -> Sla:
    target = SLA_MINUTES[ticket["priority"]] * 60
    if ticket["first_response_at"] is not None:
        took = ticket["first_response_at"] - ticket["created_at"]
        return Sla("met" if took <= target else "breached")
    if ticket["status"] == "closed":
        return Sla("none")
    left = target - ((now or time.time()) - ticket["created_at"])
    return Sla("breached" if left < 0 else "ok", left / 60)


def render_canned(body: str, user: str, agent: str, ticket_id: int) -> str:
    return body.replace("{user}", user).replace("{agent}", agent).replace("{ticket}", f"#{ticket_id}")


class TicketError(Exception):
    pass


class TicketService:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # ----- workspaces -----
    def ensure_workspace(self, key: str, platform: str, name: str, support_channel: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO workspaces (key, platform, name, support_channel) VALUES (?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET name=excluded.name, support_channel=COALESCE(excluded.support_channel, support_channel)",
            (key, platform, name, support_channel))
        self.conn.commit()

    # ----- tickets -----
    def get(self, ticket_id: int) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
        if row is None:
            raise TicketError("Ticket not found")
        return row

    def active_ticket_for(self, workspace: str, user_ref: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM tickets WHERE workspace=? AND user_ref=? AND status!='closed' ORDER BY id DESC LIMIT 1",
            (workspace, user_ref)).fetchone()

    def ticket_by_chat(self, workspace: str, chat_ref: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM tickets WHERE workspace=? AND chat_ref=? ORDER BY id DESC LIMIT 1", (workspace, chat_ref)).fetchone()

    def open_or_append(self, workspace: str, platform: str, user_ref: str, user_name: str, chat_ref: str, text: str,
                       subject: str | None = None, now: float | None = None) -> tuple[sqlite3.Row, bool]:
        """Add a customer message. One person never has two live tickets in a workspace: a second message
        lands on the one that is already open. Returns (ticket, created)."""
        now = now or time.time()
        existing = self.active_ticket_for(workspace, user_ref)
        if existing:
            self.add_message(existing["id"], "user", user_name, text, now=now)
            return self.get(existing["id"]), False
        priority, tags = triage(f"{subject or ''} {text}")
        cur = self.conn.execute(
            "INSERT INTO tickets (workspace, platform, user_ref, user_name, chat_ref, subject, priority, tags, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (workspace, platform, user_ref, user_name, chat_ref, (subject or text)[:80].strip(), priority, ",".join(tags), now, now))
        ticket_id = cur.lastrowid
        self.conn.execute("INSERT INTO messages (ticket_id, kind, author, body, ts) VALUES (?,?,?,?,?)", (ticket_id, "user", user_name, text, now))
        agent_id = self.least_loaded_agent()
        if agent_id:
            self.conn.execute("UPDATE tickets SET assignee_id=? WHERE id=?", (agent_id, ticket_id))
        self.conn.commit()
        return self.get(ticket_id), True

    def least_loaded_agent(self) -> int | None:
        """Available agent with the fewest live tickets; ties go to whoever has waited longest for a new one."""
        row = self.conn.execute(
            """SELECT a.id FROM agents a WHERE a.available=1 AND a.disabled=0
               ORDER BY (SELECT COUNT(*) FROM tickets t WHERE t.assignee_id=a.id AND t.status!='closed'),
                        COALESCE((SELECT MAX(t.created_at) FROM tickets t WHERE t.assignee_id=a.id), 0), a.id LIMIT 1""").fetchone()
        return row["id"] if row else None

    def add_message(self, ticket_id: int, kind: str, author: str, body: str, now: float | None = None, delivered: bool = True) -> None:
        now = now or time.time()
        ticket = self.get(ticket_id)
        self.conn.execute("INSERT INTO messages (ticket_id, kind, author, body, ts, delivered) VALUES (?,?,?,?,?,?)",
                          (ticket_id, kind, author, body, now, int(delivered)))
        updates, params = ["updated_at=?"], [now]
        if kind == "user" and ticket["status"] in ("pending", "closed"):
            updates.append("status='open'")
            if ticket["status"] == "closed":
                updates.append("closed_at=NULL")
        if kind == "agent":
            if ticket["first_response_at"] is None:
                updates.append("first_response_at=?")
                params.append(now)
            if ticket["status"] == "open":
                updates.append("status='pending'")
        self.conn.execute(f"UPDATE tickets SET {', '.join(updates)} WHERE id=?", (*params, ticket_id))
        self.conn.commit()

    def messages(self, ticket_id: int) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM messages WHERE ticket_id=? ORDER BY ts, id", (ticket_id,)).fetchall()

    def mark_undelivered(self, message_id: int) -> None:
        self.conn.execute("UPDATE messages SET delivered=0 WHERE id=?", (message_id,))
        self.conn.commit()

    def last_message_id(self, ticket_id: int) -> int:
        return self.conn.execute("SELECT MAX(id) FROM messages WHERE ticket_id=?", (ticket_id,)).fetchone()[0]

    def assign(self, ticket_id: int, agent_id: int | None) -> None:
        if agent_id is not None and not self.conn.execute("SELECT 1 FROM agents WHERE id=? AND disabled=0", (agent_id,)).fetchone():
            raise TicketError("Unknown agent")
        self.get(ticket_id)
        self.conn.execute("UPDATE tickets SET assignee_id=?, updated_at=? WHERE id=?", (agent_id, time.time(), ticket_id))
        self.conn.commit()

    def set_priority(self, ticket_id: int, priority: str) -> None:
        if priority not in PRIORITIES:
            raise TicketError("Unknown priority")
        self.get(ticket_id)
        self.conn.execute("UPDATE tickets SET priority=? WHERE id=?", (priority, ticket_id))
        self.conn.commit()

    def close(self, ticket_id: int, now: float | None = None) -> sqlite3.Row:
        ticket = self.get(ticket_id)
        if ticket["status"] == "closed":
            raise TicketError("Ticket is already closed")
        self.conn.execute("UPDATE tickets SET status='closed', closed_at=?, updated_at=? WHERE id=?", (now or time.time(), now or time.time(), ticket_id))
        self.conn.commit()
        return self.get(ticket_id)

    def reopen(self, ticket_id: int) -> None:
        ticket = self.get(ticket_id)
        if ticket["status"] != "closed":
            raise TicketError("Ticket is not closed")
        self.conn.execute("UPDATE tickets SET status='open', closed_at=NULL, updated_at=? WHERE id=?", (time.time(), ticket_id))
        self.conn.commit()

    def rate(self, ticket_id: int, user_ref: str, stars: int) -> None:
        ticket = self.get(ticket_id)
        if ticket["user_ref"] != user_ref:
            raise TicketError("This is not your ticket")
        if ticket["status"] != "closed":
            raise TicketError("You can rate a ticket after it is closed")
        if not 1 <= stars <= 5:
            raise TicketError("Rating must be 1 to 5")
        if ticket["rating"] is not None:
            raise TicketError("Already rated, thank you")
        self.conn.execute("UPDATE tickets SET rating=? WHERE id=?", (stars, ticket_id))
        self.conn.commit()

    def list(self, status: str | None = None, assignee: str | None = None, workspace: str | None = None,
             search: str | None = None, me: int | None = None, limit: int = 100) -> list[sqlite3.Row]:
        where, params = [], []
        if status == "live":
            where.append("t.status!='closed'")
        elif status in STATUSES:
            where.append("t.status=?"); params.append(status)
        if assignee == "me" and me:
            where.append("t.assignee_id=?"); params.append(me)
        elif assignee == "none":
            where.append("t.assignee_id IS NULL")
        if workspace:
            where.append("t.workspace=?"); params.append(workspace)
        if search:
            where.append("(t.subject LIKE ? OR t.user_name LIKE ? OR EXISTS (SELECT 1 FROM messages m WHERE m.ticket_id=t.id AND m.body LIKE ?))")
            like = f"%{search}%"
            params += [like, like, like]
        sql = ("SELECT t.*, a.username AS assignee_name, w.name AS workspace_name FROM tickets t "
               "LEFT JOIN agents a ON a.id=t.assignee_id LEFT JOIN workspaces w ON w.key=t.workspace "
               + (f"WHERE {' AND '.join(where)} " if where else "") +
               "ORDER BY CASE t.status WHEN 'closed' THEN 1 ELSE 0 END, CASE t.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END, t.created_at LIMIT ?")
        return self.conn.execute(sql, (*params, limit)).fetchall()

    # ----- canned replies -----
    def suggest_canned(self, ticket_id: int) -> sqlite3.Row | None:
        """The saved reply whose keywords overlap most with what the customer wrote."""
        text = " ".join(m["body"] for m in self.messages(ticket_id) if m["kind"] == "user")
        words = tokens(text)
        best, best_score = None, 0
        for reply in self.conn.execute("SELECT * FROM canned").fetchall():
            score = len(words & tokens(reply["keywords"]))
            if score > best_score:
                best, best_score = reply, score
        return best

    # ----- statistics -----
    def stats(self, now: float | None = None) -> dict:
        now = now or time.time()
        c = self.conn
        scalar = lambda sql, *p: c.execute(sql, p).fetchone()[0]
        total = scalar("SELECT COUNT(*) FROM tickets")
        answered = c.execute("SELECT priority, created_at, first_response_at FROM tickets WHERE first_response_at IS NOT NULL").fetchall()
        breached = sum(1 for r in answered if r["first_response_at"] - r["created_at"] > SLA_MINUTES[r["priority"]] * 60)
        per_day = {}
        for r in c.execute("SELECT created_at FROM tickets WHERE created_at>?", (now - 14 * 86400,)):
            day = time.strftime("%m-%d", time.gmtime(r["created_at"]))
            per_day[day] = per_day.get(day, 0) + 1
        return {
            "total": total,
            "by_status": {s: scalar("SELECT COUNT(*) FROM tickets WHERE status=?", s) for s in STATUSES},
            "unassigned_live": scalar("SELECT COUNT(*) FROM tickets WHERE assignee_id IS NULL AND status!='closed'"),
            "avg_first_response_min": (scalar("SELECT AVG(first_response_at - created_at) FROM tickets WHERE first_response_at IS NOT NULL") or 0) / 60 if answered else None,
            "avg_resolution_min": (scalar("SELECT AVG(closed_at - created_at) FROM tickets WHERE closed_at IS NOT NULL") or 0) / 60 if scalar("SELECT COUNT(*) FROM tickets WHERE closed_at IS NOT NULL") else None,
            "sla_breach_pct": 100.0 * breached / len(answered) if answered else None,
            "csat": scalar("SELECT AVG(rating) FROM tickets WHERE rating IS NOT NULL"),
            "rated": scalar("SELECT COUNT(*) FROM tickets WHERE rating IS NOT NULL"),
            "per_agent": [dict(r) for r in c.execute(
                """SELECT a.username, COUNT(t.id) AS live,
                          (SELECT COUNT(*) FROM tickets x WHERE x.assignee_id=a.id AND x.status='closed') AS closed
                   FROM agents a LEFT JOIN tickets t ON t.assignee_id=a.id AND t.status!='closed' GROUP BY a.id ORDER BY a.username""")],
            "per_workspace": [dict(r) for r in c.execute(
                "SELECT w.name, w.platform, COUNT(t.id) AS tickets FROM workspaces w LEFT JOIN tickets t ON t.workspace=w.key GROUP BY w.key ORDER BY tickets DESC")],
            "per_day": sorted(per_day.items()),
        }
