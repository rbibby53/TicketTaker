# Changelog

## 1.6.0 — 2027-01-01

### Added

- **Draft a knowledge-base article from a resolved ticket.** A resolved or closed ticket with resolution notes has
  a "Draft a knowledge-base article" button (agents, when the AI is on). The model reads the ticket, the last
  twelve comments and the resolution and writes a general how-to: the problem, then the fix as steps. It is
  saved as a **draft visible to agents only** and opens in the editor; nothing is published and nobody is
  notified. When the ticket teaches nothing (a one-off, something that fixed itself) no article is made and the
  reason is shown. The ticket's history records the draft.
- E-mail addresses are cut from the text before it is sent and from the draft; links to other sites are removed.
  The prompt asks for no names, ticket numbers or server details, but read the draft before publishing: that part
  is the model's judgment, not a filter.
- Uses Claude when it is set up, the local model otherwise (and waits for Plex like every other AI feature).

## 1.5.0 — 2027-01-01

### Added

- **Rocky's first look at check tickets.** When the nightly or weekly check opens a ticket, Claude reads the
  check's own output (container state and recent log lines, Plex and site findings, drive and space figures) and
  adds a work note: the likely cause with a confidence, what points to it, suggested next steps, whether Rocky
  could restart something on request, and what to watch for. The checks keep their fixed rules: a first look never
  opens, closes or changes a ticket, and nothing on a server is changed. New tickets only, at most six per run.
- **"What matters this week"** at the top of the weekly report and its email: a headline and up to five points
  written by Claude from that week's findings. The report below it stays the record.
- `CLAUDE_DEEP_MODEL`: an optional stronger model for these two (empty = `CLAUDE_MODEL`).
- Admin → Server checks has a switch for both. They need Claude (`ANTHROPIC_API_KEY`); the local model is never
  asked for a first look. Without Claude, or while it can't be reached, the checks work exactly as before.

### Privacy

- With the switch on, check output (log lines with IP addresses already removed, container and drive names) goes to
  Anthropic, or to the gateway set in `ANTHROPIC_BASE_URL`.

## 1.4.0 — 2027-01-01

AI assistant

- **Claude can answer, with the local model as the fallback.** Set `ANTHROPIC_API_KEY` and triage, the
  assistant's answers and drafts, Plex advice and Ask Rocky go to Claude (`claude-haiku-5-5` unless
  `CLAUDE_MODEL` says otherwise). If Claude can't answer (no network, an API error, a spent budget, a declined
  request) the local Ollama model answers instead, and Claude is left alone for a few minutes. Without a key
  nothing changes. Claude alone, without a local model, works too.
- Claude doesn't need the GPU, so a Plex transcode no longer holds the AI features up while Claude is
  answering. The local model still gives its GPU memory to Plex.
- Each suggestion and reply shows the model that wrote it and whether it ran on this server or through the
  Claude API. Admin → AI assistant shows Claude's state, its last error and what takes over.
- **Privacy:** with a key set, ticket text (public form included) and server check results are sent to
  Anthropic. With only the local model, nothing leaves the server, as before.
- `ANTHROPIC_BASE_URL` can point at a gateway that holds the real key and a budget.
- The sign-in library now uses `httpx2` (it came with the Anthropic SDK and is the library's preferred
  client). Sign-in behaves the same.

## 1.3.0 — 2026-12-27

- **People are found by nickname or full name.** Someone shown by their nickname keeps their full name from
  the sign-in provider too, so the ticket search and **Admin → People** find them either way, including a mix
  such as nickname and surname. Usernames work in the ticket search as well.
- Agents and admins see the full name beside a nickname in Admin → People, in the assignee and owner lists,
  and on a ticket's Requester panel. Requesters only ever see the nickname.
- README: how to send a nickname from Authentik.

Full names are filled in at each person's next sign-in, or within a day by the sign-in re-check.

## 1.2.0 — 2026-12-27

Sign-in

- **The sign-in provider can sign people out here** (OpenID Connect back-channel logout). Set the
  provider's Logout URI to `BASE_URL/auth/backchannel-logout`, method Back-channel (Authentik 2025.8
  or later). Signing out of the provider, or being deactivated there, then ends that person's sessions
  here at once. See the README.
- **Sign-in is re-checked once a day** (`REAUTH_HOURS`, 24 by default; `0` for never). The next page a
  signed-in person opens goes through the provider and straight back, without asking anything while
  they are still signed in there. A reply or form being saved is never interrupted, and the public
  side never asks.
- Sign-in problems say what happened in plain words and offer "Try again". Someone outside the
  allowed group is told they can still send a request without signing in.
- `OIDC_GROUPS_CLAIM` names the claim that lists someone's groups (`groups` by default).
- Signing out says "You're signed out."

Pages

- Phones: buttons, fields, nav links and the file picker are at least 44px tall, fields no longer
  make iPhones zoom, the Admin tabs wrap, and no page scrolls sideways at 360px.
- Hint text, the footer and the P2/P3 priority colours meet AA contrast in both themes; the header
  search box and the comment/work-note switch read properly in either theme.
- A subject that is one long word wraps instead of widening the page, in lists, headings and emails.
- A form that comes back with problems puts the cursor in the first one; there is a "Skip to the page
  content" link, and the current page is marked in the nav and tabs.
- A resolved ticket's reply box is labelled "Add a comment".
- Admin: category, SLA and group rows line up under their headings and stack on a phone.
- An unknown address shows the normal error page in plain words instead of raw JSON, with "Find my
  tickets" or "Sign in" where that helps.

Upgrading: signed-in people are sent through the sign-in provider once, the next time they open a
page. They are not asked anything if they are still signed in there.

## 1.1.0 — 2026-12-27

- Sign-in: a person's preferred name (the OIDC `nickname` claim) is used as their name on the desk when the
  sign-in provider sends one. A `nickname` that is only the username (Authentik's default) is ignored.

## 1.0.0 — 2026-12-20

First versioned release of TicketTaker. Until now the only image tag was `latest`; this release adds
pinned tags:

```
ghcr.io/rbibby53/tickettaker:1.0.0
ghcr.io/rbibby53/tickettaker:1.0
```

It includes the recent hardening and dependency updates (#11, #12). See the README for features
and setup.
