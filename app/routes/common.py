from fastapi import HTTPException, Request

from ..mail import valid_email


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


async def read_form(request: Request):
    return await request.form(max_files=50, max_fields=400)


def int_or_none(v) -> int | None:
    try:
        return int(v) if v not in (None, "", "none") else None
    except (TypeError, ValueError):
        return None


def level(v, default: int = 3) -> int:
    i = int_or_none(v)
    return i if i in (1, 2, 3) else default


def text(form, key: str, limit: int, required: bool = False, label: str = "") -> str:
    v = str(form.get(key) or "").strip()
    if required and not v:
        raise HTTPException(400, f"{label or key} is required.")
    return v[:limit]


def clean_email(v: str | None) -> str | None:
    v = (v or "").strip().lower()
    return v if valid_email(v) else None


def clean_watch_list(raw: str) -> str:
    out = []
    for part in (raw or "").replace(";", ",").replace("\n", ",").split(","):
        e = clean_email(part)
        if e and e not in out:
            out.append(e)
    return ", ".join(out[:20])
