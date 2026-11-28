"""First-run defaults: groups, categories, SLAs, catalog items and a starter KB article.
Runs once (app setting `seeded`); everything can be edited or switched off in Admin afterwards."""

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import appsettings
from .models import CatalogItem, Category, Group, KbArticle, SlaDefinition, utcnow
from .tickets import next_number

SLAS = [
    # name, target, priority, minutes, schedule
    ("P1 response (1 hour, 24x7)", "response", 1, 60, "24x7"),
    ("P1 resolution (8 hours, 24x7)", "resolution", 1, 8 * 60, "24x7"),
    ("P2 response (4 business hours)", "response", 2, 4 * 60, "business"),
    ("P2 resolution (2 business days)", "resolution", 2, 16 * 60, "business"),
    ("P3 response (1 business day)", "response", 3, 8 * 60, "business"),
    ("P3 resolution (5 business days)", "resolution", 3, 40 * 60, "business"),
    ("P4 response (2 business days)", "response", 4, 16 * 60, "business"),
    ("P4 resolution (10 business days)", "resolution", 4, 80 * 60, "business"),
]

CATALOG = [
    {
        "slug": "general-request", "name": "General request", "icon": "request", "section": "General",
        "summary": "Questions, ideas and anything else that isn't a problem.",
        "fields": [
            {"label": "What do you need?", "type": "textarea", "required": True},
            {"label": "Needed by", "type": "date", "help": "Leave empty if there's no deadline."},
        ],
    },
    {
        "slug": "account-access", "name": "Account or access", "icon": "key", "section": "Accounts",
        "summary": "A new account, access to a service, or a password / passkey reset.",
        "fields": [
            {"label": "What kind?", "type": "radio", "required": True,
             "options": ["New account", "Access to a service", "Reset password or passkey", "Remove access"]},
            {"label": "Which service?", "type": "text",
             "help": "For example Plex, a website editor, Wi-Fi, file shares."},
            {"label": "Anything else we should know?", "type": "textarea"},
        ],
    },
    {
        "slug": "website-change", "name": "Website change", "icon": "globe", "section": "Websites",
        "summary": "Update text, photos or pages on a site we host.",
        "fields": [
            {"label": "Page address", "type": "url", "required": True, "help": "Copy it from the browser bar."},
            {"label": "What should change?", "type": "textarea", "required": True},
            {"label": "Needed by", "type": "date"},
        ],
    },
    {
        "slug": "device-help", "name": "Help with a device", "icon": "laptop", "section": "Devices",
        "summary": "Set up or fix a computer, phone, TV, printer or network gear.",
        "fields": [
            {"label": "Device", "type": "select", "required": True,
             "options": ["Computer", "Phone or tablet", "TV / streaming box", "Printer", "Wi-Fi / network",
                         "Other"]},
            {"label": "Make and model", "type": "text"},
            {"label": "What do you need help with?", "type": "textarea", "required": True},
        ],
    },
]

CATEGORIES = ["Website or online service", "Sign-in / account", "Media / streaming", "Network / Wi-Fi",
              "Device", "Other"]

WELCOME = """There are two ways to contact support:

- **Report an issue** if something is broken or not working as expected.
- **Submit a request** from the service catalog for accounts, website changes, device help and similar.

An account is not required. Enter your email address and you will receive a private link to the ticket.
From that link you can add information or files, answer questions, cancel the ticket, or reopen it.

## After you submit

1. You receive a confirmation email with the ticket number (INC for incidents, REQ for requests).
2. A support agent is assigned and replies in the ticket. You are emailed on every reply.
3. When the work is complete the ticket is set to **Resolved**. Reopen it from the link if the problem
   is not fixed. Resolved tickets close automatically after seven days.

Replies to notification emails are not monitored. Use the link in the email to respond.

## Priority

Priority is set from **impact** (how many people are affected) and **urgency** (how much it blocks
work). Tickets are worked in priority order, then oldest first.
"""


def run(db: Session) -> None:
    if appsettings.get(db, "seeded"):
        return
    if db.scalar(select(Group).limit(1)) is None:
        desk = Group(name="Service Desk", description="Default queue: everything lands here first.")
        sites = Group(name="Web Sites", description="Websites, editors and hosting.")
        infra = Group(name="Infrastructure", description="Servers, network, accounts, media.")
        db.add_all([desk, sites, infra])
        db.flush()
        appsettings.put(db, "default_group_id", desk.id)
        routes = {"Website or online service": sites, "Network / Wi-Fi": infra, "Media / streaming": infra}
        for i, c in enumerate(CATEGORIES):
            db.add(Category(name=c, sort=i, group_id=(routes.get(c) or desk).id))
        group_for = {"website-change": sites, "account-access": infra}
        for i, item in enumerate(CATALOG):
            db.add(CatalogItem(slug=item["slug"], name=item["name"], icon=item["icon"], section=item["section"],
                               summary=item["summary"], fields_json=json.dumps(_fields(item["fields"])), sort=i,
                               group_id=(group_for.get(item["slug"]) or desk).id))
    if db.scalar(select(SlaDefinition).limit(1)) is None:
        for name, target, prio, minutes, sched in SLAS:
            db.add(SlaDefinition(name=name, target=target, kind="any", priority=prio, minutes=minutes,
                                 schedule=sched))
    if db.scalar(select(KbArticle).limit(1)) is None:
        now = utcnow()
        db.add(KbArticle(number=next_number(db, "KB"), title="How to get help and follow your ticket",
                         summary="Reporting an issue vs. asking for something, what happens next, and how "
                                 "priority works.",
                         body=WELCOME, category="Using the help desk", visibility="public", state="published",
                         created_at=now, updated_at=now, published_at=now))
    appsettings.put(db, "seeded", True)
    db.commit()


def _fields(raw: list[dict]) -> list[dict]:
    from .catalog import clean_fields

    return clean_fields(raw)
