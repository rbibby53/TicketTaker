"""Settings admins change in the UI (stored in app_settings as JSON)."""

import json
from typing import Any

from sqlalchemy.orm import Session

from .models import AppSetting

DEFAULTS: dict[str, Any] = {
    # Mon=0 … Sun=6, local time (TIMEZONE)
    "business_hours": {"days": [0, 1, 2, 3, 4], "start": "09:00", "end": "17:00", "holidays": []},
    "auto_close_days": 7,
    "public_form": True,
    "portal_title": "How can we help?",
    "portal_intro": "Report a problem, ask for something, or search the knowledge base.",
    "support_name": "TicketTaker",
    "default_group_id": None,
    "ai_mode": "suggest",  # off | suggest | auto (only used when OLLAMA_URL is set)
    "ops_auto_checks": True,  # run read-only checks (Plex health) on their own for matching tickets
    "assistant_name": "Rocky",  # the AI assistant's name, shown on its replies (always marked as automated)
    "assistant_answers": True,  # reply to the requester on its own when a public KB article clearly answers it
    "assistant_drafts": True,  # prepare a suggested reply for agents on every new ticket
    "monitor_enabled": True,  # Rocky's nightly check (needs OPS_TARGETS)
    "monitor_time": "05:30",  # local time; after the nightly backups/updates (Ryan, 2026-11-28)
    "monitor_checks": ["server", "containers", "sites"],  # downloads deliberately not ticketed (Ryan)
    "monitor_first_look": True,  # Claude adds a first look to each new check ticket (needs ANTHROPIC_API_KEY)
    "monitor_ignore": "",  # comma-separated container names stopped on purpose
    "monitor_last": None,
    "monitor_last_date": None,
    "weekly_enabled": True,  # Rocky's weekly deep check (needs OPS_TARGETS)
    "weekly_day": 6,  # Mon=0 … Sun=6
    "weekly_time": "06:30",  # Sunday 06:30: after the 03:00 Appdata Backup and the 05:30 nightly check (Ryan, 2026-11-28)
    "weekly_last": None,  # last summary incl. the report (shown on the admin page)
    "weekly_last_date": None,
    "seeded": False,
}


def get(db: Session, key: str) -> Any:
    row = db.get(AppSetting, key)
    if row is None:
        d = DEFAULTS.get(key)
        return json.loads(json.dumps(d))  # copy
    try:
        return json.loads(row.value)
    except ValueError:
        return DEFAULTS.get(key)


def put(db: Session, key: str, value: Any) -> None:
    row = db.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key)
        db.add(row)
    row.value = json.dumps(value)


def all_settings(db: Session) -> dict[str, Any]:
    return {k: get(db, k) for k in DEFAULTS}
