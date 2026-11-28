from datetime import datetime, timedelta

from sqlalchemy import select

from app import appsettings, sla, tickets
from app.models import OutboxMail, Person


def _setup(dbs):
    appsettings.put(dbs, "business_hours", {"days": [0, 1, 2, 3, 4, 5, 6], "start": "00:00", "end": "23:59",
                                            "holidays": []})
    agent = Person(name="Alex Agent", email="alex@example.com", sub="a1", is_agent=True)
    req = Person(name="Pat", email="pat@example.com")
    dbs.add_all([agent, req])
    dbs.commit()
    return agent, req


def _ticket(dbs, req, impact=3, urgency=3, now=None):
    t = tickets.create(dbs, kind="incident", title="x", description="y", requester=req, opened_by=req,
                       source="public", impact=impact, urgency=urgency)
    dbs.commit()
    return t


def test_clocks_start_with_priority(dbs):
    agent, req = _setup(dbs)
    t = _ticket(dbs, req, impact=1, urgency=1)  # P1: 60 min response, 8 h resolution, 24x7
    by = {s.target: s for s in t.slas}
    assert set(by) == {"response", "resolution"}
    assert by["response"].duration_s == 3600
    assert by["resolution"].duration_s == 8 * 3600
    assert by["response"].schedule == "24x7"
    assert abs((by["response"].due_at - by["response"].started_at).total_seconds() - 3600) < 2


def test_response_stops_on_agent_public_comment(dbs):
    agent, req = _setup(dbs)
    t = _ticket(dbs, req)
    tickets.add_comment(dbs, t, agent, "Looking now", internal=True)
    assert {s.target: s for s in t.slas}["response"].stage == "running"  # work notes don't count
    tickets.add_comment(dbs, t, agent, "On it", internal=False)
    r = {s.target: s for s in t.slas}["response"]
    assert r.stage == "achieved" and not r.breached


def test_on_hold_pauses_and_resume_extends(dbs):
    agent, req = _setup(dbs)
    t = _ticket(dbs, req, impact=1, urgency=1)
    res = {s.target: s for s in t.slas}["resolution"]
    start = res.started_at
    t0 = start + timedelta(hours=1)
    tickets.apply(dbs, t, agent, {"state": "on_hold", "hold_reason": "awaiting_requester"}, now=t0)
    assert res.stage == "paused" and res.due_at is None
    assert abs(res.elapsed_s - 3600) < 2
    t1 = t0 + timedelta(hours=5)
    tickets.apply(dbs, t, agent, {"state": "in_progress"}, now=t1)
    assert res.stage == "running"
    # 7 hours left after the 5-hour pause
    assert abs((res.due_at - t1).total_seconds() - 7 * 3600) < 2


def test_priority_change_switches_definition_and_keeps_used_time(dbs):
    agent, req = _setup(dbs)
    t = _ticket(dbs, req)  # P4
    res = {s.target: s for s in t.slas}["resolution"]
    assert res.duration_s == 80 * 3600
    later = res.started_at + timedelta(hours=2)
    tickets.apply(dbs, t, agent, {"impact": 1, "urgency": 1}, now=later)
    assert t.priority == 1
    assert res.duration_s == 8 * 3600
    assert abs((res.due_at - later).total_seconds() - 6 * 3600) < 5


def test_tick_warns_then_breaches_and_emails(dbs):
    agent, req = _setup(dbs)
    t = _ticket(dbs, req, impact=1, urgency=1)
    tickets.apply(dbs, t, agent, {"assignee_id": agent.id})  # assignment starts work: response met
    dbs.commit()
    by = {s.target: s for s in t.slas}
    assert by["response"].stage == "achieved"
    r = by["resolution"]  # P1: 8 hours, 24x7
    ev = sla.tick(dbs, now=r.started_at + timedelta(hours=6, minutes=5))
    assert [(e[0].target, e[1]) for e in ev] == [("resolution", "warn")]
    ev = sla.tick(dbs, now=r.started_at + timedelta(hours=8, minutes=1))
    assert [(e[0].target, e[1]) for e in ev] == [("resolution", "breach")]
    for s, e in ev:
        tickets.notify_sla(dbs, s, e)
    dbs.commit()
    subjects = [m.subject for m in dbs.scalars(select(OutboxMail).where(OutboxMail.to_addr == "alex@example.com"))]
    assert any("breached" in s for s in subjects)


def test_resolve_stops_and_reopen_resumes(dbs):
    agent, req = _setup(dbs)
    t = _ticket(dbs, req)
    tickets.apply(dbs, t, agent, {"state": "resolved", "resolution_code": "solved", "resolution_notes": "done"})
    res = {s.target: s for s in t.slas}["resolution"]
    assert res.stage == "achieved"
    assert t.first_response_at is not None
    tickets.apply(dbs, t, req, {"state": "in_progress"})
    assert res.stage == "running"
    assert t.resolved_at is None


def test_auto_close(dbs):
    agent, req = _setup(dbs)
    t = _ticket(dbs, req)
    tickets.apply(dbs, t, agent, {"state": "resolved", "resolution_code": "solved", "resolution_notes": "ok"})
    dbs.commit()
    assert tickets.auto_close(dbs, now=datetime.utcnow() + timedelta(days=3)) == 0
    assert tickets.auto_close(dbs, now=datetime.utcnow() + timedelta(days=8)) == 1
    assert t.state == "closed"
