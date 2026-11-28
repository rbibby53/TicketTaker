# TicketTaker

A self-hosted service desk and project tracker. Requesters report issues or pick from a request catalog,
with or without an account; agents work tickets against SLAs and track projects and tasks in the same place.

## Features

**Service desk**
- Incidents (`INC…`) and requests (`REQ…`) with ServiceNow-style priority (impact × urgency), assignment
  groups, categories, watch lists, comments vs. internal work notes, attachments, and a full activity trail.
- **Request catalog**: admins build a form per catalog item (text, choices, dates, checkboxes, …); answers are
  stored on the request.
- **SLAs**: a response clock and a resolution clock per ticket, matched by type and priority, on business hours
  (with holidays) or 24x7. Clocks pause while a ticket is On hold, follow priority changes, and email the
  assignee at 75% and on breach.
- **Knowledge base**: Markdown articles (public, signed-in or agents only), search, "was this helpful", and
  suggestions while people type their issue.
- Resolved tickets close automatically after a configurable number of days; requesters can reopen instead.

**Requesters without accounts**
- Public "Report an issue" and catalog forms. Each ticket gets a private link (emailed) to follow it, comment,
  attach files, cancel, close or reopen. "Find my tickets" re-sends the links.
- Spam protection without third parties: honeypot, form timer, a small proof-of-work solved by the browser,
  and per-IP / per-address rate limits. The public form can be switched off.

**Projects**
- Projects with owners, dates and progress; tasks with assignee, priority and due date, optionally linked to a
  ticket; tasks without a project act as a personal to-do list.

**Email (send only)**
- Every notification goes through an outbox with retries, so SMTP problems never block a page.
  Admin → Outbox shows what was sent and lets you retry failures.

## Running it

TicketTaker is one container with a SQLite database and an attachments folder in `/data`.

```yaml
services:
  tickettaker:
    image: ghcr.io/rbibby53/tickettaker:latest
    restart: unless-stopped
    ports:
      - "127.0.0.1:8000:8000"   # put a TLS reverse proxy in front
    environment:
      BASE_URL: "https://help.example.com"
      SECRET_KEY: ${SECRET_KEY}            # openssl rand -hex 32
      TIMEZONE: "America/New_York"
      OIDC_ISSUER: "https://auth.example.com/application/o/tickettaker/"
      OIDC_CLIENT_ID: "…"
      OIDC_CLIENT_SECRET: ${OIDC_CLIENT_SECRET}
      OIDC_AGENT_GROUP: "TicketTaker Agents"
      OIDC_ADMIN_GROUP: "TicketTaker Admins"
      SMTP_HOST: "smtp.example.com"
      SMTP_PORT: "465"
      SMTP_SECURITY: "ssl"                 # ssl | starttls | none
      SMTP_USERNAME: "…"
      SMTP_PASSWORD: ${SMTP_PASSWORD}
      MAIL_FROM: "Help Desk <help@example.com>"
    volumes:
      - ./data:/data                       # owned by uid 1000
```

On first start the database is created and seeded with three groups, incident categories, four catalog
items, a default SLA set and a starter article. All of it can be changed under **Admin**.

### Sign-in and roles

Sign-in is OpenID Connect (tested with Authentik). Redirect URI: `<BASE_URL>/auth/callback`; scopes
`openid profile email`, and the ID token must include a `groups` claim.

| Role | Who | Can |
|---|---|---|
| Requester | anyone who signs in, or nobody at all (public form) | open tickets, see their own |
| Agent | members of `OIDC_AGENT_GROUP` | work tickets, projects, tasks, write KB articles |
| Admin | members of `OIDC_ADMIN_GROUP` | everything, plus settings, catalog, SLAs, outbox, backups |

Roles are refreshed at every sign-in. Someone who used the public form and later signs in with the same email
address sees their earlier tickets.

### Settings

| Variable | Default | Notes |
|---|---|---|
| `BASE_URL` | `http://localhost:8000` | Public URL; used in emails and the OIDC redirect |
| `SECRET_KEY` | (required) | Signs sessions and requester links |
| `TIMEZONE` | `America/New_York` | Business hours and display times |
| `OIDC_ALLOWED_GROUP` | empty | Optional extra gate on sign-in |
| `SMTP_HOST` | empty | Empty = mail is recorded in the outbox but not sent |
| `MAX_UPLOAD_MB` / `MAX_FILES_PER_POST` | 25 / 10 | Per file / per post |
| `PUBLIC_RATE_PER_HOUR` / `_PER_DAY` | 5 / 20 | Public submissions per IP |
| `BACKUP_HOUR` / `BACKUP_KEEP` | 3 / 14 | Nightly SQLite backup to `/data/backups` |
| `DEV_MODE` | false | Bypasses sign-in. Never expose an instance with this on |

The container trusts `X-Forwarded-For` from private networks (`FORWARDED_ALLOW_IPS`), so rate limits see the
real client address behind a reverse proxy on the same host.

### Backups

A consistent SQLite snapshot is written nightly to `/data/backups` (Admin → Backups can also run one).
Attachments are files under `/data/attachments`; back up the whole `/data` folder.

## Development

```sh
pip install -r requirements-dev.txt
pytest -q
DEV_MODE=true DATA_DIR=./data DATABASE_URL=sqlite:///./data/tt.db uvicorn app.main:app --reload
python -m app.demo   # optional sample data (same environment variables)
```

`DEV_MODE` replaces sign-in with a picker that can create admin, agent or requester users.

Pages are server-rendered (FastAPI + Jinja), with one small script for progressive enhancement. The Content
Security Policy forbids inline scripts and styles; a test enforces it.
