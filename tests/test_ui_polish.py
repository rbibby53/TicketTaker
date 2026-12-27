"""Small things people see: error pages, page furniture, and forms that explain themselves."""
import re

from .conftest import csrf_of, login


def test_unknown_address_gets_the_error_page_not_json(client):
    r = client.get("/no-such-page")
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("text/html")
    assert "Page not found" in r.text and "Back to home" in r.text
    assert '{"detail"' not in r.text


def test_wrong_method_gets_the_error_page(client):
    r = client.get("/dev-login")  # a form posts here; opening it directly is not a thing
    assert r.status_code == 405
    assert r.headers["content-type"].startswith("text/html")
    assert "only works from a button or form" in r.text


def test_api_errors_stay_json(client):
    r = client.get("/api/no-such-thing")
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/json")
