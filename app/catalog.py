"""Service-catalog forms: field definitions (admin-built) and validating what people submit."""

import re
from datetime import date

from .mail import valid_email
from .models import FIELD_TYPES

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
URL_RE = re.compile(r"^https?://\S+$", re.I)


def clean_fields(raw: list[dict]) -> list[dict]:
    """Normalize the admin's field list; raises ValueError with a readable message."""
    out, seen = [], set()
    for i, f in enumerate(raw or [], 1):
        label = str(f.get("label", "")).strip()[:150]
        if not label:
            continue
        typ = str(f.get("type", "text"))
        if typ not in FIELD_TYPES:
            raise ValueError(f"Field {i}: unknown type {typ!r}")
        name = str(f.get("name") or "").strip().lower() or re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")
        name = (name or f"field_{i}")[:40]
        if not name[0].isalpha():
            name = "f_" + name
        name = name[:40]
        if not NAME_RE.match(name):
            raise ValueError(f"Field {i}: the key may only use a-z, 0-9 and _")
        if name in seen:
            raise ValueError(f"Two fields use the key {name!r}")
        seen.add(name)
        opts = f.get("options") or []
        if isinstance(opts, str):
            opts = [o.strip() for o in opts.splitlines() if o.strip()]
        opts = [str(o).strip()[:150] for o in opts if str(o).strip()][:50]
        if typ in ("select", "radio", "multi") and not opts:
            raise ValueError(f"Field {i} ({label}) needs at least one choice")
        out.append({"name": name, "label": label, "type": typ, "required": bool(f.get("required")),
                    "help": str(f.get("help", "")).strip()[:300], "options": opts})
    return out


def collect(fields: list[dict], form) -> tuple[list[dict], dict[str, str], dict[str, object]]:
    """Read a submitted catalog form. Returns (variables for the ticket, errors by field, values to refill)."""
    variables, errors, values = [], {}, {}
    for f in fields:
        key = f"v_{f['name']}"
        typ = f["type"]
        if typ == "multi":
            vals = [v for v in form.getlist(key) if v in f["options"]]
            values[f["name"]] = vals
            shown = ", ".join(vals)
        elif typ == "checkbox":
            on = form.get(key) in ("on", "1", "yes", "true")
            values[f["name"]] = on
            shown = "Yes" if on else "No"
            if f["required"] and not on:
                errors[f["name"]] = "Please tick this box."
            variables.append({"label": f["label"], "value": shown})
            continue
        else:
            v = str(form.get(key) or "").strip()
            values[f["name"]] = v
            shown = v
            if v:
                if typ in ("select", "radio") and v not in f["options"]:
                    errors[f["name"]] = "Pick one of the choices."
                elif typ == "email" and not valid_email(v):
                    errors[f["name"]] = "That doesn't look like an email address."
                elif typ == "url" and not URL_RE.match(v):
                    errors[f["name"]] = "Start the link with https://"
                elif typ == "number":
                    try:
                        float(v)
                    except ValueError:
                        errors[f["name"]] = "Enter a number."
                elif typ == "date":
                    try:
                        date.fromisoformat(v)
                    except ValueError:
                        errors[f["name"]] = "Enter a date."
                limit = 8000 if typ == "textarea" else 500
                if len(v) > limit:
                    errors[f["name"]] = f"Keep it under {limit} characters."
        if f["required"] and not shown:
            errors[f["name"]] = "This is required."
        if shown:
            variables.append({"label": f["label"], "value": shown})
    return variables, errors, values
