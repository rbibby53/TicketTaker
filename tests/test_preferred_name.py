"""Sign-in: a person's preferred name (the OIDC `nickname` claim) is what the desk calls them."""

from app.auth import upsert_from_claims
from tests.conftest import login


def test_preferred_name_is_used_instead_of_the_full_name(dbs):
    claims = {"sub": "n1", "preferred_username": "robert.b", "name": "Robert Bibby", "email": "rob@example.test"}
    p = upsert_from_claims(dbs, {**claims, "nickname": "  Bobby \n B "})
    assert (p.username, p.name) == ("robert.b", "Bobby B")
    # Authentik's default profile scope sends the username as `nickname`: not a preferred name
    assert upsert_from_claims(dbs, {**claims, "nickname": "Robert.B"}).name == "Robert Bibby"
    # none set: the full name, as before
    assert upsert_from_claims(dbs, claims).name == "Robert Bibby"


def test_nickname_as_the_only_username_is_not_a_display_name(dbs):
    p = upsert_from_claims(dbs, {"sub": "n2", "nickname": "casey", "name": "Casey Wood"})
    assert (p.username, p.name) == ("casey", "Casey Wood")


def test_people_and_their_tickets_are_found_by_nickname_or_full_name(client, dbs):
    from app import tickets
    from app.models import Person

    p = upsert_from_claims(dbs, {"sub": "n3", "preferred_username": "rb_77", "name": "Robert Bibby",
                                 "nickname": "Bobby", "email": "rob@example.test"})
    assert (p.name, p.full_name, p.label_full) == ("Bobby", "Robert Bibby", "Bobby (Robert Bibby)")
    other = upsert_from_claims(dbs, {"sub": "n4", "preferred_username": "casey", "name": "Casey Wood"})
    assert other.label_full == "Casey Wood"  # not repeated when it is what's shown

    find = lambda q: [x.sub for x in dbs.query(Person).filter(Person.matches(q))]
    for q in ("bobby", "Robert", "robert bibby", "Bobby Bibby", "Bibby Robert", "rb_77", "rob@"):
        assert find(q) == ["n3"], q
    assert find("Robert Wood") == [] and find("%") == []

    t = tickets.create(dbs, kind="incident", title="Projector is dark", description="No picture", requester=p,
                       opened_by=None, source="web")
    dbs.commit()
    login(client)
    for q in ("Bobby", "Robert Bibby", "bobby bibby"):
        assert t.number in client.get("/tickets", params={"q": q}).text, q
        page = client.get("/admin/people", params={"q": q}).text
        assert "Robert Bibby · rb_77" in page and "Casey Wood" not in page, q
    assert t.number not in client.get("/tickets", params={"q": "Casey"}).text
    assert "(Robert Bibby)" in client.get(f"/tickets/{t.number}").text


def test_requesters_are_not_shown_an_agents_full_name(client, dbs):
    from app import tickets

    agent = upsert_from_claims(dbs, {"sub": "n5", "preferred_username": "rb", "name": "Robert Bibby", "nickname": "Bobby"})
    asker = upsert_from_claims(dbs, {"sub": "n6", "preferred_username": "casey", "name": "Casey Wood"})
    t = tickets.create(dbs, kind="incident", title="Help", description="x", requester=asker,
                       opened_by=None, source="web")
    t.assignee_id = agent.id
    dbs.commit()
    page = client.get(tickets.requester_link(t).replace("http://testserver", ""))
    assert "Bobby" in page.text and "Robert" not in page.text
