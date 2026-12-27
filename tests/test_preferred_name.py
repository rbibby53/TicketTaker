"""Sign-in: a person's preferred name (the OIDC `nickname` claim) is what the desk calls them."""

from app.auth import upsert_from_claims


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
