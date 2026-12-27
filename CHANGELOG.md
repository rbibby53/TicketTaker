# Changelog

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
