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


def test_pages_have_a_skip_link_and_mark_the_current_page(client):
    r = client.get("/report")
    assert '<a class="skip" href="#main">' in r.text and 'id="main"' in r.text
    assert re.search(r'<a href="/report" class="on" aria-current="page">', r.text)
    assert r.text.count('aria-current="page"') == 1


def test_admin_row_forms_line_up_with_their_headings(client):
    """Categories and SLAs: every control sits in its own cell and names its row's form."""
    login(client)
    for url, n in (("/admin/groups", 5), ("/admin/slas", 8)):
        html = client.get(url).text
        table = html[html.index('<table class="list form-rows'):]
        head = table[:table.index("</thead>")]
        row = table[table.index("<tbody>"):table.index("</tr>", table.index("<tbody>"))]
        assert len(re.findall(r"<th[ >]", head)) == n == len(re.findall(r"<td[ >]", row)), url
        assert 'form="' in row and "colspan" not in row


def test_saving_a_category_and_an_sla_from_the_row_forms(client):
    login(client)
    token = csrf_of(client.get("/admin/groups").text)
    r = client.post("/admin/categories", data={"csrf": token, "id": "", "name": "Printers", "group_id": "",
                                               "sort": "7", "active": "on"}, follow_redirects=False)
    assert r.status_code == 303
    assert 'value="Printers"' in client.get("/admin/groups").text
    r = client.post("/admin/slas", data={"csrf": token, "id": "", "name": "P4 same week", "target": "resolution",
                                         "kind": "any", "priority": "4", "hours": "40", "schedule": "business"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert 'value="P4 same week"' in client.get("/admin/slas").text
