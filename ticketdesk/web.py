import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import security
from .config import Settings, ensure_secret
from .db import connect, init_db
from .notifiers import Router
from .service import PRIORITIES, STATUSES, SLA_MINUTES, TicketError, TicketService, render_canned, sla_status

BASE = Path(__file__).parent


class NeedLogin(Exception):
    pass


def create_app(settings: Settings | None = None, router: Router | None = None, background=None) -> FastAPI:
    """background: optional async function(app) started with the app, used to run the bots next to the panel."""
    settings = settings or Settings()
    init_db(settings.database_path).close()
    router = router or Router()
    templates = Jinja2Templates(directory=str(BASE / "templates"))
    templates.env.filters["stamp"] = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if ts else ""
    templates.env.filters["minutes"] = lambda m: "-" if m is None else (f"{m:.0f} min" if m < 120 else f"{m / 60:.1f} h")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        import asyncio
        task = asyncio.create_task(background(app)) if background else None
        yield
        if task:
            task.cancel()

    app = FastAPI(title="Ticket Desk", lifespan=lifespan)
    app.state.router = router
    app.state.settings = settings
    app.add_middleware(SessionMiddleware, secret_key=ensure_secret(settings), same_site="lax", https_only=settings.secure_cookies, max_age=14 * 86400)

    def db():
        conn = connect(settings.database_path)
        try:
            yield conn
        finally:
            conn.close()

    def render(request: Request, name: str, status_code: int = 200, **ctx):
        token = request.session.get("csrf") or security.new_csrf_token()
        request.session["csrf"] = token
        flash = request.session.pop("flash", None)
        return templates.TemplateResponse(request, name, {"csrf": token, "flash": flash, "agent": getattr(request.state, "agent", None), **ctx}, status_code=status_code)

    def redirect(request: Request, url: str, message: str | None = None):
        if message:
            request.session["flash"] = message
        return RedirectResponse(url, status_code=303)

    def current_agent(request: Request, conn: sqlite3.Connection = Depends(db)):
        aid = request.session.get("aid")
        agent = conn.execute("SELECT * FROM agents WHERE id=?", (aid,)).fetchone() if aid else None
        if agent is None or agent["disabled"]:
            request.session.clear()
            raise NeedLogin()
        request.state.agent = agent
        return agent

    def admin_only(agent=Depends(current_agent)):
        if not agent["is_admin"]:
            raise HTTPException(403, "Admins only")
        return agent

    async def csrf(request: Request):
        if request.method == "POST":
            form = await request.form()
            if not request.session.get("csrf") or form.get("csrf") != request.session["csrf"]:
                raise HTTPException(403, "Invalid or missing CSRF token")

    @app.exception_handler(NeedLogin)
    async def _need_login(request: Request, exc: NeedLogin):
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException):
        if "text/html" in request.headers.get("accept", ""):
            return templates.TemplateResponse(request, "error.html", {"code": exc.status_code, "message": exc.detail, "agent": None, "flash": None, "csrf": ""}, status_code=exc.status_code)
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    # ----- accounts -----
    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, conn=Depends(db)):
        if conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0] == 0:
            return redirect(request, "/setup")
        return redirect(request, "/tickets")

    @app.get("/setup", response_class=HTMLResponse)
    def setup_page(request: Request, conn=Depends(db)):
        if conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0]:
            raise HTTPException(403, "Already set up")
        return render(request, "setup.html")

    @app.post("/setup", dependencies=[Depends(csrf)])
    def setup(request: Request, username: str = Form(...), password: str = Form(...), conn=Depends(db)):
        if conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0]:
            raise HTTPException(403, "Already set up")
        username = username.strip()
        if not username or len(password) < 10:
            return render(request, "setup.html", status_code=400, error="Pick a username and a password of at least 10 characters.")
        cur = conn.execute("INSERT INTO agents (username, pw_hash, is_admin, created_at) VALUES (?,?,1,?)", (username, security.hash_password(password), time.time()))
        conn.commit()
        request.session.clear()
        request.session["aid"] = cur.lastrowid
        return redirect(request, "/tickets", "Admin account created.")

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, conn=Depends(db)):
        if conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0] == 0:
            return redirect(request, "/setup")
        return render(request, "login.html")

    @app.post("/login", dependencies=[Depends(csrf)])
    def login(request: Request, username: str = Form(...), password: str = Form(...), conn=Depends(db)):
        key = f"{username.strip().lower()}|{request.client.host if request.client else '-'}"
        if security.too_many_logins(conn, key):
            return render(request, "login.html", status_code=429, error="Too many failed attempts. Try again in 15 minutes.")
        agent = conn.execute("SELECT * FROM agents WHERE username=?", (username.strip(),)).fetchone()
        valid = agent is not None and security.verify_password(password, agent["pw_hash"])
        if agent is None:
            security.verify_password(password, "scrypt$00$00")
        if not valid or agent["disabled"]:
            security.record_login_failure(conn, key)
            return render(request, "login.html", status_code=400, error="Wrong username or password.")
        security.clear_login_failures(conn, key)
        request.session.clear()
        request.session["aid"] = agent["id"]
        return redirect(request, "/tickets")

    @app.post("/logout", dependencies=[Depends(csrf)])
    def logout(request: Request):
        request.session.clear()
        return redirect(request, "/login")

    @app.post("/availability", dependencies=[Depends(csrf)])
    def availability(request: Request, agent=Depends(current_agent), conn=Depends(db)):
        conn.execute("UPDATE agents SET available=? WHERE id=?", (0 if agent["available"] else 1, agent["id"]))
        conn.commit()
        return redirect(request, "/tickets", "You are now away. New tickets skip you." if agent["available"] else "You are available for new tickets.")

    # ----- tickets -----
    @app.get("/tickets", response_class=HTMLResponse)
    def tickets(request: Request, status: str = "live", assignee: str = "", workspace: str = "", q: str = "", agent=Depends(current_agent), conn=Depends(db)):
        svc = TicketService(conn)
        rows = svc.list(status=status, assignee=assignee, workspace=workspace or None, search=q.strip() or None, me=agent["id"])
        now = time.time()
        return render(request, "tickets.html", rows=[(r, sla_status(r, now)) for r in rows], status=status, assignee=assignee, workspace=workspace, q=q,
                      workspaces=conn.execute("SELECT * FROM workspaces ORDER BY name").fetchall())

    @app.get("/tickets/{ticket_id}", response_class=HTMLResponse)
    def ticket_page(request: Request, ticket_id: int, agent=Depends(current_agent), conn=Depends(db)):
        svc = TicketService(conn)
        try:
            ticket = svc.get(ticket_id)
        except TicketError:
            raise HTTPException(404, "Ticket not found")
        return render(request, "ticket.html", t=ticket, messages=svc.messages(ticket_id), sla=sla_status(ticket), suggestion=svc.suggest_canned(ticket_id),
                      canned=conn.execute("SELECT * FROM canned ORDER BY title").fetchall(), agents=conn.execute("SELECT * FROM agents WHERE disabled=0 ORDER BY username").fetchall(),
                      workspace=conn.execute("SELECT * FROM workspaces WHERE key=?", (ticket["workspace"],)).fetchone(),
                      sla_minutes=SLA_MINUTES, priorities=PRIORITIES, bot_running=router.available(ticket["platform"]))

    @app.post("/tickets/{ticket_id}/reply", dependencies=[Depends(csrf)])
    async def reply(request: Request, ticket_id: int, body: str = Form(...), internal: str = Form(""), agent=Depends(current_agent), conn=Depends(db)):
        svc = TicketService(conn)
        try:
            ticket = svc.get(ticket_id)
        except TicketError:
            raise HTTPException(404, "Ticket not found")
        body = body.strip()
        if not body:
            return redirect(request, f"/tickets/{ticket_id}", "Write something first.")
        if internal:
            svc.add_message(ticket_id, "note", agent["username"], body)
            return redirect(request, f"/tickets/{ticket_id}", "Internal note saved. The customer does not see it.")
        if ticket["status"] == "closed":
            return redirect(request, f"/tickets/{ticket_id}", "Reopen the ticket before replying.")
        svc.add_message(ticket_id, "agent", agent["username"], body)
        if ticket["assignee_id"] is None:
            svc.assign(ticket_id, agent["id"])
        message_id = svc.last_message_id(ticket_id)
        try:
            await router.send(ticket, body)
            return redirect(request, f"/tickets/{ticket_id}", "Reply sent.")
        except Exception as exc:
            svc.mark_undelivered(message_id)
            return redirect(request, f"/tickets/{ticket_id}", f"Saved, but NOT delivered to the customer: {exc}")

    @app.post("/tickets/{ticket_id}/assign", dependencies=[Depends(csrf)])
    def assign(request: Request, ticket_id: int, agent_id: str = Form(""), agent=Depends(current_agent), conn=Depends(db)):
        try:
            TicketService(conn).assign(ticket_id, int(agent_id) if agent_id else None)
        except TicketError as exc:
            raise HTTPException(404 if "not found" in str(exc) else 400, str(exc))
        return redirect(request, f"/tickets/{ticket_id}", "Assignment updated.")

    @app.post("/tickets/{ticket_id}/priority", dependencies=[Depends(csrf)])
    def priority(request: Request, ticket_id: int, priority: str = Form(...), agent=Depends(current_agent), conn=Depends(db)):
        try:
            TicketService(conn).set_priority(ticket_id, priority)
        except TicketError as exc:
            raise HTTPException(404 if "not found" in str(exc) else 400, str(exc))
        return redirect(request, f"/tickets/{ticket_id}", "Priority updated.")

    @app.post("/tickets/{ticket_id}/close", dependencies=[Depends(csrf)])
    async def close(request: Request, ticket_id: int, agent=Depends(current_agent), conn=Depends(db)):
        svc = TicketService(conn)
        try:
            ticket = svc.close(ticket_id)
        except TicketError as exc:
            raise HTTPException(404 if "not found" in str(exc) else 400, str(exc))
        svc.add_message(ticket_id, "system", agent["username"], f"Closed by {agent['username']}")
        try:
            await router.ask_rating(ticket)
            return redirect(request, f"/tickets/{ticket_id}", "Ticket closed. The customer was asked to rate the support.")
        except Exception as exc:
            return redirect(request, f"/tickets/{ticket_id}", f"Ticket closed, but the rating request failed: {exc}")

    @app.post("/tickets/{ticket_id}/reopen", dependencies=[Depends(csrf)])
    def reopen(request: Request, ticket_id: int, agent=Depends(current_agent), conn=Depends(db)):
        try:
            TicketService(conn).reopen(ticket_id)
        except TicketError as exc:
            raise HTTPException(404 if "not found" in str(exc) else 400, str(exc))
        return redirect(request, f"/tickets/{ticket_id}", "Ticket reopened.")

    @app.get("/tickets/{ticket_id}/canned/{canned_id}", response_class=HTMLResponse)
    def use_canned(request: Request, ticket_id: int, canned_id: int, agent=Depends(current_agent), conn=Depends(db)):
        """Opens the ticket with the reply box pre-filled so the agent can edit before sending."""
        svc = TicketService(conn)
        try:
            ticket = svc.get(ticket_id)
        except TicketError:
            raise HTTPException(404, "Ticket not found")
        reply_row = conn.execute("SELECT * FROM canned WHERE id=?", (canned_id,)).fetchone()
        if reply_row is None:
            raise HTTPException(404, "Canned reply not found")
        return render(request, "ticket.html", t=ticket, messages=svc.messages(ticket_id), sla=sla_status(ticket), suggestion=None,
                      prefill=render_canned(reply_row["body"], ticket["user_name"], agent["username"], ticket_id),
                      canned=conn.execute("SELECT * FROM canned ORDER BY title").fetchall(), agents=conn.execute("SELECT * FROM agents WHERE disabled=0 ORDER BY username").fetchall(),
                      workspace=conn.execute("SELECT * FROM workspaces WHERE key=?", (ticket["workspace"],)).fetchone(),
                      sla_minutes=SLA_MINUTES, priorities=PRIORITIES, bot_running=router.available(ticket["platform"]))

    # ----- canned replies -----
    @app.get("/canned", response_class=HTMLResponse)
    def canned_page(request: Request, agent=Depends(current_agent), conn=Depends(db)):
        return render(request, "canned.html", canned=conn.execute("SELECT * FROM canned ORDER BY title").fetchall())

    @app.post("/canned", dependencies=[Depends(csrf)])
    def canned_add(request: Request, title: str = Form(...), body: str = Form(...), keywords: str = Form(""), agent=Depends(admin_only), conn=Depends(db)):
        if not title.strip() or not body.strip():
            return redirect(request, "/canned", "Title and text are required.")
        try:
            conn.execute("INSERT INTO canned (title, body, keywords) VALUES (?,?,?)", (title.strip(), body.strip(), keywords.strip()))
            conn.commit()
        except sqlite3.IntegrityError:
            return redirect(request, "/canned", "A canned reply with that title exists.")
        return redirect(request, "/canned", "Canned reply saved.")

    @app.post("/canned/{canned_id}/delete", dependencies=[Depends(csrf)])
    def canned_delete(request: Request, canned_id: int, agent=Depends(admin_only), conn=Depends(db)):
        conn.execute("DELETE FROM canned WHERE id=?", (canned_id,))
        conn.commit()
        return redirect(request, "/canned", "Canned reply deleted.")

    # ----- stats, agents, workspaces -----
    @app.get("/stats", response_class=HTMLResponse)
    def stats(request: Request, agent=Depends(current_agent), conn=Depends(db)):
        return render(request, "stats.html", s=TicketService(conn).stats())

    @app.get("/agents", response_class=HTMLResponse)
    def agents_page(request: Request, agent=Depends(admin_only), conn=Depends(db)):
        return render(request, "agents.html", agents=conn.execute("SELECT * FROM agents ORDER BY username").fetchall())

    @app.post("/agents", dependencies=[Depends(csrf)])
    def agents_add(request: Request, username: str = Form(...), password: str = Form(...), is_admin: str = Form(""), agent=Depends(admin_only), conn=Depends(db)):
        username = username.strip()
        if not username or len(password) < 10:
            return redirect(request, "/agents", "Username and a password of at least 10 characters are required.")
        try:
            conn.execute("INSERT INTO agents (username, pw_hash, is_admin, created_at) VALUES (?,?,?,?)", (username, security.hash_password(password), int(bool(is_admin)), time.time()))
            conn.commit()
        except sqlite3.IntegrityError:
            return redirect(request, "/agents", "That username is taken.")
        return redirect(request, "/agents", f"Agent {username} added.")

    @app.post("/agents/{agent_id}/{action}", dependencies=[Depends(csrf)])
    def agents_action(request: Request, agent_id: int, action: str, me=Depends(admin_only), conn=Depends(db)):
        columns = {"disable": ("disabled", 1), "enable": ("disabled", 0), "promote": ("is_admin", 1), "demote": ("is_admin", 0)}
        if action not in columns:
            raise HTTPException(404, "Unknown action")
        target = conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
        if target is None:
            raise HTTPException(404, "Agent not found")
        if target["id"] == me["id"] and action in ("disable", "demote"):
            return redirect(request, "/agents", "You cannot do that to your own account.")
        column, value = columns[action]
        conn.execute(f"UPDATE agents SET {column}=? WHERE id=?", (value, agent_id))
        if action == "disable":
            conn.execute("UPDATE tickets SET assignee_id=NULL WHERE assignee_id=? AND status!='closed'", (agent_id,))
        conn.commit()
        return redirect(request, "/agents", f"{target['username']}: {action} done.")

    return app
