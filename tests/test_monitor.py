"""Rocky's nightly check (app/monitor.py) and weekly deep check (app/weekly.py)."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app import monitor, ops, weekly

from .conftest import csrf_of, login

CLEAN_DEEP = {
    "ok": True,
    "smart": [{"name": "disk1", "device": "sdc", "source": "live", "passed": True,
               "attributes": {"reallocated": 0, "pending": 0, "offline_uncorrectable": 0, "crc": 0}},
              {"name": "cache", "device": "nvme0n1", "source": "live", "passed": True,
               "attributes": {"media_errors": 0, "wear_pct": 20, "spare_pct": 100, "critical_warning": 0}}],
    "parity": {"last": "2026-11-21", "days_ago": 7, "hours": 45, "errors": 0, "exit": 0, "action": "check P"},
    "backups_days_ago": {"Appdata Backup": 6.8, "TicketTaker database": 0.2, "Plex DB snapshots (taken before updates)": 30},
    "logs": {"radarr": {"total": 300, "top": [{"n": 200, "example": "Unable to parse x", "id": "aaaa"}]}},
    "updates": {"unraid": "7.4.1", "plugins_checked": "2026-11-25", "plugins": ["ca.plg 1 → 2"]},
    "security_scan": {"date": "2026-11-28", "days_ago": 1, "new_criticals": 0, "summary": "ok"},
    "certificates": [{"cert": "npm-69", "hosts": ["woolheater.us"], "days_left": 5}],
    "crowdsec": {"bouncers": [{"name": "npmplus", "minutes_since_pull": 0}], "capi": True},
    "arr_health": {"sonarr": [], "radarr": [{"type": "warning", "message": "Indexer slow"}]},
    "plex_libraries": [{"title": "Movies", "type": "movie", "days_since_scan": 0.8, "refreshing": False}],
}


def bad_deep():
    import copy

    r = copy.deepcopy(CLEAN_DEEP)
    r["smart"][0]["passed"] = False
    r["smart"][0]["attributes"]["reallocated"] = 8
    r["smart"][1]["attributes"]["media_errors"] = 3
    r["backups_days_ago"]["TicketTaker database"] = None  # folder there, no backup in it
    r["security_scan"]["new_criticals"] = 2
    r["certificates"][0]["days_left"] = 1
    r["crowdsec"]["bouncers"][0]["minutes_since_pull"] = 600
    r["arr_health"]["sonarr"] = [{"type": "error", "message": "Download client unavailable"}]
    r["logs"]["radarr"]["top"][0]["n"] = 1500
    return r


def test_clean_deep_check_finds_nothing():
    assert weekly.problems_from_deep("GLaDOS", CLEAN_DEEP) == []
    secs = dict(weekly.report_sections("GLaDOS", CLEAN_DEEP, {"ok": True, "findings": ["2 stalled torrents."]}))
    assert "Disks & backups" in secs and any("2 of 2 drives pass" in x for x in secs["Disks & backups"])
    assert any("ca.plg 1 → 2" in x for x in secs["Updates & security"])
    assert "2 stalled torrents." in secs["Media & downloads"]


def test_deep_check_rules():
    ps = {p.fp: p for p in weekly.problems_from_deep("GLaDOS", bad_deep())}
    assert "GLaDOS:weekly:smart:disk1:failed" in ps
    assert ps["GLaDOS:weekly:smart:disk1:failed"].impact == 1
    assert "GLaDOS:weekly:smart:disk1:reallocated:8" in ps  # value in the fingerprint: only a new ticket if it grows
    assert "GLaDOS:weekly:smart:cache:media:3" in ps
    assert "GLaDOS:weekly:backup:TicketTaker database" in ps
    assert "none found" in ps["GLaDOS:weekly:backup:TicketTaker database"].detail
    assert "GLaDOS:weekly:security:2026-11-28" in ps
    assert ps["GLaDOS:weekly:cert:npm-69"].group == "Web Sites"
    assert "GLaDOS:weekly:crowdsec:bouncer:npmplus" in ps
    assert any(k.startswith("GLaDOS:weekly:arr:sonarr:") for k in ps)
    assert "GLaDOS:weekly:log:radarr:aaaa" in ps
    # report-only: plugin updates, Plex snapshot age, arr warnings
    assert not any("plugin" in k or "Plex DB" in k or ":arr:radarr" in k for k in ps)


@pytest.fixture()
def fake_servers(app_env, monkeypatch):
    from app import config

    monkeypatch.setenv("OPS_TARGETS", "GLaDOS=root@10.10.5.10, Wheatley=root@10.20.5.5")
    config.get_settings.cache_clear()
    state = {"deep": {"GLaDOS": bad_deep(), "Wheatley": CLEAN_DEEP}, "calls": []}

    def fake(target, verb, *args, timeout=None):
        state["calls"].append((target, verb))
        if verb == "deep-check":
            return state["deep"][target]
        if verb == "downloads":
            return {"ok": True, "findings": []}
        return {"ok": True}

    monkeypatch.setattr(ops, "call", fake)
    return state


def _admin_with_email(dbs):
    from app.models import Person

    p = Person(name="Ryan", email="ryan@example.com", is_admin=True)
    dbs.add(p)
    dbs.commit()
    return p


def test_weekly_run_opens_tickets_once_and_emails_admins(client, dbs, fake_servers):
    from app.models import MonitorIssue, OutboxMail, Ticket

    _admin_with_email(dbs)
    s1 = weekly.run()
    assert len(s1["opened"]) == 9 and not s1["errors"]
    assert all(c[1] in ("deep-check", "downloads") for c in fake_servers["calls"])
    t = dbs.scalar(select(Ticket).where(Ticket.title == "GLaDOS: disk1 fails its SMART health check"))
    assert t is not None and t.source == "monitor" and t.priority <= 2
    mails = dbs.scalars(select(OutboxMail).where(OutboxMail.to_addr == "ryan@example.com",
                                                OutboxMail.subject.like("Weekly check%"))).all()  # plus the usual new-ticket mails
    assert len(mails) == 1 and "9 problem(s)" in mails[0].subject and "Disks & backups" in mails[0].text

    # same problems next week: no new tickets, a note on each
    s2 = weekly.run()
    assert s2["opened"] == [] and len(s2["updated"]) == 9
    # Wheatley unreachable + GLaDOS fixed: GLaDOS issues clear, Wheatley's are kept
    fake_servers["deep"]["GLaDOS"] = CLEAN_DEEP
    fake_servers["deep"]["Wheatley"] = {"ok": False, "error": "No answer"}
    s3 = weekly.run()
    assert len(s3["cleared"]) == 9 and s3["errors"] == ["Wheatley: No answer"]
    assert dbs.scalar(select(MonitorIssue).where(MonitorIssue.cleared_at.is_(None))) is None


def test_weekly_and_nightly_never_clear_each_other(client, dbs, fake_servers):
    from app.models import MonitorIssue, utcnow

    nightly = monitor.Problem("GLaDOS:container:sonarr", "GLaDOS: container sonarr is exited", "x", 2, 2,
                              monitor.SERVER_CATEGORY, "Infrastructure")
    monitor.record(dbs, [nightly], utcnow())
    fake_servers["deep"]["GLaDOS"] = CLEAN_DEEP
    weekly.run()  # finds nothing
    dbs.expire_all()
    i = dbs.scalar(select(MonitorIssue).where(MonitorIssue.fingerprint == "GLaDOS:container:sonarr"))
    assert i.cleared_at is None and i.scope == "nightly"
    # and a nightly run with a server error keeps that server's open issues
    res = monitor.record(dbs, [], utcnow(), keep=["GLaDOS:container:sonarr"])
    assert res["cleared"] == []


def test_closed_while_present_is_accepted_until_it_grows_or_returns(client, dbs, fake_servers):
    from app.models import Ticket

    title8 = "GLaDOS: disk1 has 8 reallocated sectors"
    weekly.run()
    t = dbs.scalar(select(Ticket).where(Ticket.title == title8))
    t.state = "closed"
    dbs.commit()
    s = weekly.run()  # still 8, ticket closed: accepted, no duplicate
    assert t.number in s["accepted"] and t.number not in s["opened"]
    assert len(dbs.scalars(select(Ticket).where(Ticket.title == title8)).all()) == 1
    fake_servers["deep"]["GLaDOS"]["smart"][0]["attributes"]["reallocated"] = 12  # grows: new ticket
    s = weekly.run()
    assert dbs.scalar(select(Ticket).where(Ticket.title == "GLaDOS: disk1 has 12 reallocated sectors")) is not None
    # a problem that goes away and comes back after its ticket was closed gets a new ticket
    tb = dbs.scalar(select(Ticket).where(Ticket.title == "GLaDOS: CrowdSec bouncer npmplus isn't updating"))
    tb.state = "closed"
    dbs.commit()
    fake_servers["deep"]["GLaDOS"]["crowdsec"]["bouncers"][0]["minutes_since_pull"] = 0
    weekly.run()
    fake_servers["deep"]["GLaDOS"]["crowdsec"]["bouncers"][0]["minutes_since_pull"] = 500
    weekly.run()
    assert len(dbs.scalars(select(Ticket).where(Ticket.title == tb.title)).all()) == 2


def test_weekly_due(client, dbs, fake_servers):
    from app import appsettings

    sun = datetime(2026, 11, 29, 6, 31)
    assert weekly.due(dbs, sun)
    assert not weekly.due(dbs, sun.replace(hour=6, minute=10))
    assert not weekly.due(dbs, sun + timedelta(days=1))
    assert not weekly.due(dbs, sun.replace(hour=10))  # more than 3 h late: wait for next week
    appsettings.put(dbs, "weekly_day", 0)  # Monday must not fall back to Sunday
    assert weekly.due(dbs, sun + timedelta(days=1)) and not weekly.due(dbs, sun)
    appsettings.put(dbs, "weekly_last_date", (sun + timedelta(days=1)).date().isoformat())
    assert not weekly.due(dbs, sun + timedelta(days=1))


def test_deep_check_is_an_allowed_action(app_env, monkeypatch):
    from app import config

    monkeypatch.setenv("OPS_TARGETS", "GLaDOS=root@10.10.5.10")
    config.get_settings.cache_clear()

    class P:
        stdout, stderr, returncode = '{"ok": true, "smart": []}', "", 0

    seen = {}
    monkeypatch.setattr(ops.subprocess, "run", lambda cmd, **kw: seen.update(cmd=cmd, t=kw["timeout"]) or P())
    assert ops.call("GLaDOS", "deep-check")["ok"]
    assert seen["cmd"][-1] == "deep-check" and seen["t"] == 300


def test_admin_page_settings_and_report(client, dbs, fake_servers):
    from app import appsettings

    login(client)
    page = client.get("/admin/ai").text
    assert 'id="weekly"' in page and "Not run yet." in page
    r = client.post("/admin/ai/weekly", data={"csrf": csrf_of(page), "weekly_enabled": "on", "weekly_day": "5",
                                              "weekly_time": "07:15"}, follow_redirects=False)
    assert r.status_code == 303
    dbs.expire_all()
    assert appsettings.get(dbs, "weekly_day") == 5 and appsettings.get(dbs, "weekly_time") == "07:15"
    client.post("/admin/ai/weekly", data={"csrf": csrf_of(page), "weekly_day": "9", "weekly_time": "25:00"})
    dbs.expire_all()
    assert appsettings.get(dbs, "weekly_day") == 6 and appsettings.get(dbs, "weekly_time") == "06:30"
    assert appsettings.get(dbs, "weekly_enabled") is False
    weekly.run()
    page = client.get("/admin/ai").text
    assert "Last weekly report" in page and "Disks &amp; backups" in page and "GLaDOS" in page
    assert 'style="' not in page


def test_nightly_rules():
    h = {"array": {"state": "STARTED"}, "disks": [{"name": "disk2", "status": "DISK_OK", "errors": 3, "temp_c": 52}],
         "space": {"/mnt/cache": {"used_pct": 95, "free_gb": 50, "size_gb": 1000}}}
    fps = {p.fp for p in monitor.problems_from_health("GLaDOS", h)}
    assert fps == {"GLaDOS:disk:disk2:errors", "GLaDOS:disk:disk2:hot", "GLaDOS:space:/mnt/cache"}
    c = {"containers": [{"name": "NPMplus", "state": "exited"}, {"name": "krusader", "state": "exited"},
                        {"name": "sonarr", "state": "running", "health": "healthy"}]}
    ps = monitor.problems_from_containers("GLaDOS", c, {"krusader"})
    assert [p.fp for p in ps] == ["GLaDOS:container:NPMplus"] and ps[0].impact == 1  # core container
    site = {"status": {"5xx": 12}, "top_4xx": ["7× 404 /menu.pdf", "2× 404 /x"]}
    assert {p.fp for p in monitor.problems_from_site("woolheater.us", "GLaDOS", site)} == {
        "site:woolheater.us:5xx", "site:woolheater.us:404:/menu.pdf"}


def test_nightly_run_keeps_issues_of_a_server_it_cannot_reach(client, dbs, monkeypatch):
    from app import config
    from app.models import MonitorIssue

    monkeypatch.setenv("OPS_TARGETS", "GLaDOS=root@10.10.5.10, Wheatley=root@10.20.5.5")
    config.get_settings.cache_clear()
    up = {"GLaDOS": True, "Wheatley": True}

    def fake(target, verb, *args, timeout=None):
        if verb == "ping":
            return {"ok": up[target]}
        if verb == "container-status":
            return {"ok": True, "containers": [{"name": "sonarr", "state": "exited"}]}
        if verb == "site-list":
            return {"ok": True, "sites": []}
        return {"ok": True}

    monkeypatch.setattr(ops, "call", fake)
    s = monitor.run(confirm_after=0)
    assert len(s["opened"]) == 2  # sonarr on each server
    up["Wheatley"] = False
    s = monitor.run(confirm_after=0)
    assert any("Can't reach Wheatley" in p for p in s["problems"]) and s["cleared"] == []
    dbs.expire_all()
    i = dbs.scalar(select(MonitorIssue).where(MonitorIssue.fingerprint == "Wheatley:container:sonarr"))
    assert i.cleared_at is None
