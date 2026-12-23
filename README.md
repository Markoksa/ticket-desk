# ticket-desk

Support tickets for Discord and Telegram in one panel. Customers write to the bot, your team answers from the panel, and every reply goes back to the channel they used. One process, one SQLite file.

[![tests](https://github.com/Markoksa/ticket-desk/actions/workflows/tests.yml/badge.svg)](https://github.com/Markoksa/ticket-desk/actions/workflows/tests.yml) ![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-0d1117?style=flat-square&logo=python&logoColor=7fd9bd) ![Docker](https://img.shields.io/badge/docker-ready-0d1117?style=flat-square&logo=docker&logoColor=7fd9bd) ![MIT license](https://img.shields.io/badge/license-MIT-0d1117?style=flat-square)

![ticket view](docs/ticket.png)

Keyboard first: `Ctrl/Cmd+K` jump palette, `g t` / `g c` / `g s` / `g a` to switch pages, `j` / `k` / `Enter` to move through tickets, `/` to search.

## What it does

- **Discord**: `/setup` in a server turns it into a workspace. `/ticket` opens a private thread for one customer, and staff replying in the thread are relayed. `/close` closes it and asks for a star rating. Works in many servers at once and can be limited to chosen servers (`DISCORD_GUILD_IDS`).
- **Telegram**: a customer just writes to the bot. `/status` and `/close` are available. A rating prompt with buttons appears when a ticket closes.
- **Panel**: ticket list with filters and search, conversation view, assign, priority, internal notes (never sent to the customer), canned replies with `{user}`, `{agent}`, `{ticket}` placeholders, stats, agent management, light and dark mode, works on a phone.
- **Smart parts**
  - Triage reads the first message and sets priority and a tag (billing, bug, question).
  - Least-loaded auto-assignment skips agents who set themselves away.
  - A customer never gets two live tickets in one workspace. Follow-ups join the open one.
  - A canned reply is suggested from keywords in the ticket.
  - First-reply SLA countdown per priority.
  - A reply that could not be delivered is marked **NOT delivered** instead of looking sent.
  - Disabling an agent ends their session at once and frees their tickets.

![dark mode](docs/tickets-dark.png)

## Run it

```bash
pip install -r requirements.txt
cp .env.example .env      # put in one or both bot tokens
set -a; . ./.env; set +a
python -m ticketdesk
```

Open http://localhost:8080. The first visit creates the admin account, then setup closes. Or `docker compose up` with a `.env` file.

Discord needs the **Message Content** intent switched on for the bot and the permission to create private threads.

## Roles

| Role | Can |
| --- | --- |
| Customer | Open, follow up, check, close and rate tickets from Discord or Telegram |
| Agent | See and answer tickets, notes, assign, priority, close, reopen, use canned replies, go away or available |
| Admin | Everything above plus manage agents (add, disable, enable, promote, demote) and canned replies |

## Tests

```bash
python -m pytest
```

35 tests pass. They cover the service rules, the Telegram handlers over a mocked Bot API (including polling that survives errors and backs off), the Discord pieces that do not need a gateway (message classification, guild allowlist, rating buttons), and the whole web panel clicked through as visitor, agent and admin (setup, login lockout, CSRF, filters, replies, failed delivery, notes, close and reopen, canned replies, agent admin).

## What was actually tested

- **Tested for real**: the full server in a headless Chrome. It ran with the Telegram bot talking over HTTP to a local stand-in for the Telegram Bot API. Three customers wrote in, tickets appeared, a canned reply was filled in, sent from the panel and arrived at the right chat, in light, dark and phone width.
- **Not tested against the real services**: the real Telegram servers and a real Discord gateway. The slash commands and thread relay are written against discord.py but were not run in a live server. Treat the Discord side as untested until you try it once.
- Docker files are written but were not built here.

## License

MIT
