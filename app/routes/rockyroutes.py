"""Ask Rocky (admin console)."""

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from .. import ops, rocky, triage
from ..auth import require_admin, verify_csrf
from ..config import get_settings
from ..db import SessionLocal, get_db
from ..models import Person, RockyMessage
from ..templating import render
from .common import read_form

router = APIRouter(prefix="/rocky")


@router.get("")
def page(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    from .. import assistant

    msgs = rocky.history(db, user)
    return render(request, "rocky.html", {
        "msgs": msgs, "name": assistant.name(db), "targets": list(ops.targets()), "ai": triage.enabled(db),
        "ops_on": ops.enabled(), "busy": triage.waiting_reason() if triage.enabled(db) else None,
        "running": any(m.status == "running" for m in msgs)})


def _in_thread(fn, user_id: int, *args):
    with SessionLocal() as db:
        me = db.get(Person, user_id)
        fn(db, me, *args)


@router.post("", dependencies=[Depends(verify_csrf)])
async def ask(request: Request, user: Person = Depends(require_admin)):
    form = await read_form(request)
    q = " ".join(str(form.get("q") or "").split())[:2000]
    if q:
        if not get_settings().ai_configured:
            raise HTTPException(400, "Ask Rocky needs a model (ANTHROPIC_API_KEY or OLLAMA_URL). The quick checks "
                                     "still work.")
        await asyncio.to_thread(_in_thread, rocky.handle, user.id, q)
    return RedirectResponse("/rocky#end", status_code=303)


@router.post("/quick", dependencies=[Depends(verify_csrf)])
async def quick(request: Request, user: Person = Depends(require_admin)):
    form = await read_form(request)
    act, server = str(form.get("action") or ""), str(form.get("server") or "both")
    if server not in list(ops.targets()) + ["both"]:
        raise HTTPException(400, "Unknown server.")
    await asyncio.to_thread(_in_thread, rocky.quick, user.id, act, server)
    return RedirectResponse("/rocky#end", status_code=303)


@router.post("/{msg_id}/confirm", dependencies=[Depends(verify_csrf)])
async def confirm(msg_id: int, request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    m = db.get(RockyMessage, msg_id)
    if m is None or m.person_id != user.id:
        raise HTTPException(404)
    rocky.confirm(db, user, m)
    return RedirectResponse("/rocky#end", status_code=303)


@router.post("/{msg_id}/cancel", dependencies=[Depends(verify_csrf)])
async def cancel(msg_id: int, request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    m = db.get(RockyMessage, msg_id)
    if m is None or m.person_id != user.id:
        raise HTTPException(404)
    if m.status == "pending":
        m.status = "cancelled"
        db.commit()
    return RedirectResponse("/rocky#end", status_code=303)


@router.post("/clear", dependencies=[Depends(verify_csrf)])
async def clear(request: Request, user: Person = Depends(require_admin), db: Session = Depends(get_db)):
    for m in rocky.history(db, user, 1000):
        if m.status != "running":
            m.hidden = True
    db.commit()
    return RedirectResponse("/rocky", status_code=303)
