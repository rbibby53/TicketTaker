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

**AI triage (optional: a local model, Claude, or both)**
- A model suggests the category, assignment group,
  impact and urgency of every new portal/public ticket, with a one-line reason. Agents apply or dismiss it
  on the ticket; or Admin → AI assistant → "Apply automatically" applies it to tickets nobody has touched yet
  (the new-ticket email to agents then waits for the result, at most 3 minutes, so it reaches the right group).
- The ticket text is treated as untrusted: the model can only pick from your own lists (enforced by a JSON
  schema while it generates and validated again), never sends email or changes state on its own, and is told
  to ignore instructions inside tickets.
- **Which model answers** is up to you. A small model on your own [Ollama](https://ollama.com) server
  (`OLLAMA_URL`): nothing leaves your server. Claude through the Anthropic API (`ANTHROPIC_API_KEY`,
  `claude-haiku-5-5` by default): better answers and no GPU needed, but ticket text and check results are sent
  to Anthropic. **Both**: Claude answers, and the local model takes over whenever Claude can't (no network, an
  API error, a spent budget, a declined request), so the features keep working during an outage. After a
  failure Claude is left alone for 5 minutes (30 when the key is refused or the budget is spent). Every
  suggestion and reply records the model that wrote it, and Admin → AI assistant shows both models' state.
  `ANTHROPIC_BASE_URL` can point at a gateway that holds the real key; the key here is then that gateway's token.
- **Shares a GPU politely**: with `AI_YIELD_GPU=true` the app watches the GPU's video encoder/decoder (used by
  Plex/Jellyfin transcodes, never by the model). While they're busy, the local model is unloaded from GPU memory
  and anything only it could answer waits (Claude, when set up, keeps answering); it resumes when the transcode ends. Idle models unload after `OLLAMA_KEEP_ALIVE`.
- `python -m tools.triage_eval <model> …` compares local models on sample tickets. `qwen3.5:4b` scored best
  (15/16 fully right, ~1 s per ticket on a Quadro RTX 4000, ~3.7 GB of VRAM).

**Assistant (optional, same local model)**
- A named assistant ("Rocky" by default; Admin → AI assistant) answers new tickets on its own when a *public*
  knowledge-base article clearly covers the question: a short reply that links the article, always marked as
  automated, with a "This solved it" button for the requester. It never closes or changes a ticket by itself, and
  stays quiet once a person has replied.
- For agents it drafts a reply and an internal note on every new ticket, citing the evidence it used: KB
  articles, similar past tickets (with their resolutions), Plex checks and the site's recent errors (from the ops
  helper's read-only `site-errors`). "Use as reply" puts the draft in the reply box; nothing is sent without you.

**Ask Rocky (admins)**
- A console where an admin asks in plain words ("is Plex OK on Wheatley?", "is anything stuck downloading?",
  "restart sonarr on GLaDOS", "on woolheater.us change X to Y"). The model picks ONE action from a fixed list and
  fills validated arguments; checks run at once and are explained, changes come back as a proposal with Confirm.
  Quick-check buttons work without the model (and while Plex has the GPU).
- Every change made through TicketTaker (restart, update, site edit or undo, from a ticket or the console) adds an
  entry to the server change log through the helper's `changelog` verb, built from fixed fields only, so ticket
  or model text can never reach that file.

**Command line**
- `python -m app.cli check downloads|server-health|plex|containers|container NAME|site DOMAIN` prints the
  helper's findings per server without the model (deterministic); `ask "…"` goes through Rocky (`--yes` confirms an
  allowlisted change). `ops/rocky` is a host wrapper for `docker exec`. Used by Claude sessions on the servers so simple
  checks don't mean reading raw command output.

**Nightly and weekly checks (optional, no model)**
- With `OPS_TARGETS` set, Rocky checks every server each night (default 05:30): array, disks, temperatures, free
  space, containers, Plex, and website errors. Each real problem becomes one ticket, routed and prioritised by fixed
  rules. A problem is re-checked 5 minutes later before it counts, so a container caught mid-restart isn't one.
  Later runs add a "still present" note instead of a second ticket, and a note when the problem is gone.
- A weekly deep check (default Sunday 06:30) also looks at SMART data (never spinning up sleeping disks), parity
  age and errors, backup ages, the most frequent error in each container's logs, plugin and OS updates, the
  security scan, certificates, CrowdSec, the *arr health checks, Plex library scans and download queues. Problems
  open tickets the same way. A report covering everything is emailed to every admin and kept under Admin → Server checks.
- Closing a ticket while the problem is still there means "accepted": no new ticket until the problem goes away
  and comes back. Counters that only grow (reallocated sectors, CRC errors) open a new ticket when the number rises.
- **Knowledge-base drafts from resolved tickets.** "Draft a knowledge-base article" on a resolved ticket writes a
  general how-to from the ticket, its conversation and the resolution. It is saved as a draft for agents only and
  opens in the editor: a person checks it and decides who may read it. Nothing is published automatically.
- **Rocky's first look (optional, needs Claude).** The checks decide what is a problem with fixed rules; with
  `ANTHROPIC_API_KEY` set, Claude then reads the check's own output for each *new* ticket and adds a work note: the
  likely cause with a confidence, what points to it, next steps, whether Rocky could restart something if you ask,
  and what to watch for. The weekly report and email also open with a short "what matters this week". Neither
  changes a ticket or a server, both can be wrong and say so, and both can be switched off under Admin → Server
  checks. The local model is never asked for these. The check output (log lines with IP addresses removed) is
  sent to Anthropic; set `CLAUDE_DEEP_MODEL` to use a stronger model for them than for everyday questions.
  A server that can't be reached doesn't clear its open tickets. Times, checks and ignored containers are set in Admin → Server checks. Tickets opened by the checks skip AI triage and reply drafts (the rules already set category and priority, and the requester is Rocky).

**Troubleshooting actions (optional)**
- With `OPS_TARGETS` set, agents get a Troubleshooting panel on each ticket: check, restart or update Plex on
  each server, and make small text changes to hosted sites (the model drafts the exact replacement, you see a
  diff, Apply is journaled and can be undone). For Plex tickets the read-only check runs on its own and the model
  reads the result and recommends restart, update or nothing.
- TicketTaker never gets Docker or a shell. Each server accepts its SSH key only as a forced command running
  [`ops/tt-ops.php`](ops/tt-ops.php), which knows a fixed list of verbs and validates every argument; see the
  header of that file for the `authorized_keys` line. Nothing that changes a server runs without an agent's click.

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

  # optional: AI triage on an NVIDIA GPU (alone, or as the fallback when ANTHROPIC_API_KEY is set too)
  #   add to tickettaker:  runtime: nvidia, OLLAMA_URL: "http://ollama:11434", AI_YIELD_GPU: "true",
  #                        NVIDIA_VISIBLE_DEVICES: all, NVIDIA_DRIVER_CAPABILITIES: utility
  ollama:
    image: ollama/ollama:latest
    restart: unless-stopped
    runtime: nvidia
    cpu_shares: 256                        # below a media server's default 1024
    environment:
      NVIDIA_VISIBLE_DEVICES: all
      NVIDIA_DRIVER_CAPABILITIES: compute,utility
      OLLAMA_NO_CLOUD: "true"
      OLLAMA_MAX_LOADED_MODELS: "1"
    volumes:
      - ./ollama:/root/.ollama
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

Roles are refreshed at every sign-in, and sign-in is re-checked every `REAUTH_HOURS` (24 by default). The
re-check is silent while the provider still knows the person, and it waits for a page load, so a reply being
typed is never lost to it. Public pages never ask for it: the request form keeps working when the provider is
down. Someone who used the public form and later signs in with the same email address sees their earlier
tickets.

**Sign-out from the provider (optional, recommended).** On the Authentik provider set **Logout URI** to
`<BASE_URL>/auth/backchannel-logout` and **Logout method** to **Back-channel** (Authentik 2025.8 or newer).
Authentik then tells TicketTaker when someone signs out of it, is deactivated, or has their session ended, and
that person is signed out here at once. **Sign out** in TicketTaker also ends the session at the provider.

Authentik's `groups` claim lists direct groups only. To count inherited ones, add a scope mapping returning
`{"all_groups": [g.name for g in request.user.all_groups()]}`, add its scope to `OIDC_SCOPES`, and set
`OIDC_GROUPS_CLAIM=all_groups`.

**Nicknames (optional).** When the provider sends a `nickname`, that is the name shown; the full name (`name`)
is kept beside it for agents and admins, and searching finds the person by either. Authentik's default
`profile` mapping sends the username as `nickname`, which is ignored. To send a real one:

1. Set `nickname: Bobby` in the user's **Attributes**.
2. Under **Customization → Property Mappings**, create a scope mapping with scope name `profile` and the
   default `profile` mapping's expression, changing its `nickname` line to
   `"nickname": request.user.attributes.get("nickname") or request.user.username,`.
3. On the provider, select it in place of the default `profile` mapping.

### Settings

| Variable | Default | Notes |
|---|---|---|
| `BASE_URL` | `http://localhost:8000` | Public URL; used in emails and the OIDC redirect |
| `SECRET_KEY` | (required) | Signs sessions and requester links |
| `TIMEZONE` | `America/New_York` | Business hours and display times |
| `OIDC_ALLOWED_GROUP` | empty | Optional extra gate on sign-in |
| `OIDC_SCOPES` | `openid profile email` | Scopes asked for at sign-in |
| `OIDC_GROUPS_CLAIM` | `groups` | Claim holding the group names |
| `REAUTH_HOURS` | 24 | Re-check sign-in (and roles) at least this often, on the next signed-in page load. `0` = never |
| `SMTP_HOST` | empty | Empty = mail is recorded in the outbox but not sent |
| `MAX_UPLOAD_MB` / `MAX_FILES_PER_POST` | 25 / 10 | Per file / per post |
| `PUBLIC_RATE_PER_HOUR` / `_PER_DAY` | 5 / 20 | Public submissions per IP |
| `BACKUP_HOUR` / `BACKUP_KEEP` | 3 / 14 | Nightly SQLite backup to `/data/backups` |
| `ANTHROPIC_API_KEY` | empty | Use Claude for the AI features (sends ticket text to Anthropic). Empty = not used |
| `ANTHROPIC_BASE_URL` | empty | A gateway in front of the Anthropic API, if you run one |
| `CLAUDE_MODEL` / `CLAUDE_EFFORT` | `claude-haiku-5-5` / empty | Effort: `low` … `max`; empty = the model's default |
| `CLAUDE_DEEP_MODEL` | empty | A stronger model (e.g. `claude-sonnet-5-5`) for first looks at check tickets and the weekly "what matters"; empty = `CLAUDE_MODEL` |
| `CLAUDE_TIMEOUT` | 60 | Seconds before the local model is tried instead |
| `OLLAMA_URL` | empty | e.g. `http://ollama:11434`. With no key and no URL the AI features are off |
| `OLLAMA_MODEL` | `qwen3.5:4b` | Admin → AI assistant can download it |
| `OLLAMA_KEEP_ALIVE` | `5m` | Unload the model after this much idle time |
| `AI_YIELD_GPU` | false | Wait (and unload) while the GPU's video engines are busy. Needs the NVIDIA runtime with the `utility` capability in the TicketTaker container |
| `OPS_TARGETS` | empty | `Name=user@host,…`; empty = troubleshooting off. Key and pinned host keys in `/ops` (`OPS_KEY`, `OPS_KNOWN_HOSTS`) |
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

### Releasing

Bump `VERSION`, add a section for it at the top of `CHANGELOG.md`, and merge to main. The image
workflow tags the image with the version (`X.Y.Z` and `X.Y`) as well as `latest`, then publishes
the GitHub release with that changelog section. A merge that leaves `VERSION` alone only updates
`latest`.
