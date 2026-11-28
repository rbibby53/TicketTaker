from sqlalchemy import select

from app.models import Activity, Project, Task, Ticket

from .conftest import csrf_of, login, submit_public


def test_requester_cannot_reach_desk(client):
    login(client, "Rita Requester", role="requester")
    assert client.get("/desk").status_code == 403
    assert client.get("/admin").status_code == 403
    assert client.get("/my").status_code == 200


def test_signed_out_redirects_to_login(anon):
    r = anon.get("/desk", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_agent_dashboard_and_list(client, anon):
    submit_public(anon)
    login(client)
    assert "Printer is offline" in client.get("/desk").text
    r = client.get("/tickets?q=printer")
    assert "Printer is offline" in r.text
    r = client.get("/tickets?q=INC0001001&state=all", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/tickets/INC0001001"


def test_agent_creates_and_updates_ticket(client, dbs):
    login(client)
    page = client.get("/tickets/new").text
    r = client.post("/tickets/new", data={"csrf": csrf_of(page), "kind": "request", "title": "New laptop for Sam",
                                          "description": "Budget 1200", "requester_email": "sam@example.com",
                                          "requester_name": "Sam", "impact": "2", "urgency": "2",
                                          "notify_requester": "on"}, follow_redirects=False)
    assert r.status_code == 303
    t = dbs.scalar(select(Ticket))
    assert t.number.startswith("REQ") and t.priority == 3 and t.requester.email == "sam@example.com"
    assert t.assignee is not None and t.state == "in_progress"

    c = csrf_of(client.get(f"/tickets/{t.number}").text)
    client.post(f"/tickets/{t.number}/update", data={"csrf": c, "impact": "1", "urgency": "1", "state": "on_hold",
                                                      "hold_reason": "awaiting_vendor"})
    dbs.expire_all()
    t = dbs.get(Ticket, t.id)
    assert t.priority == 1 and t.state == "on_hold" and t.hold_reason == "awaiting_vendor"
    # a quick-action form with only some fields must not clear the rest
    group = t.group_id
    client.post(f"/tickets/{t.number}/update", data={"csrf": c, "action": "assign_me"})
    dbs.expire_all()
    assert dbs.get(Ticket, t.id).group_id == group
    texts = [a.text for a in dbs.scalars(select(Activity).where(Activity.ticket_id == t.id))]
    assert any("Priority" in x for x in texts)


def test_projects_and_tasks(client, dbs):
    login(client)
    page = client.get("/projects/new").text
    r = client.post("/projects/new", data={"csrf": csrf_of(page), "name": "Network refresh", "state": "active",
                                           "due_date": "2027-01-15"}, follow_redirects=False)
    p = dbs.scalar(select(Project))
    assert r.headers["location"] == f"/projects/{p.number}"
    c = csrf_of(client.get(f"/projects/{p.number}").text)
    for title in ("Buy switch", "Run cable"):
        client.post("/tasks/new", data={"csrf": c, "title": title, "project_id": str(p.id),
                                        "back": f"/projects/{p.number}"})
    tasks = dbs.scalars(select(Task).order_by(Task.id)).all()
    assert [t.title for t in tasks] == ["Buy switch", "Run cable"]
    client.post(f"/tasks/{tasks[0].number}/state", data={"csrf": c, "state": "done", "back": f"/projects/{p.number}"})
    page = client.get(f"/projects/{p.number}").text
    assert "1 of 2 done" in page
    assert "Run cable" in client.get("/tasks?who=").text
    # personal task with a ticket link
    client.post("/tasks/new", data={"csrf": c, "title": "Renew domain", "ticket_number": ""})
    assert dbs.scalar(select(Task).where(Task.title == "Renew domain")).project_id is None


def test_admin_pages_render(client):
    login(client)
    for url in ("/admin", "/admin/settings", "/admin/groups", "/admin/catalog", "/admin/catalog/new",
                "/admin/catalog/1", "/admin/slas", "/admin/people", "/admin/outbox", "/admin/backups"):
        assert client.get(url).status_code == 200, url


def test_admin_catalog_builder_validates(client, dbs):
    from app.models import CatalogItem

    login(client)
    c = csrf_of(client.get("/admin/catalog/new").text)
    bad = '[{"label": "Pick", "type": "select", "options": []}]'
    client.post("/admin/catalog/save", data={"csrf": c, "name": "Bad", "fields_json": bad, "active": "on"})
    assert dbs.scalar(select(CatalogItem).where(CatalogItem.name == "Bad")) is None
    good = '[{"label": "Which room?", "type": "select", "options": ["Office", "Den"], "required": true}]'
    client.post("/admin/catalog/save", data={"csrf": c, "name": "Move a printer", "fields_json": good,
                                             "active": "on", "public": "on"})
    item = dbs.scalar(select(CatalogItem).where(CatalogItem.name == "Move a printer"))
    assert item.slug == "move-a-printer" and item.fields[0]["name"] == "which_room"
