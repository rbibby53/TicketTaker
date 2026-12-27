# Changelog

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
