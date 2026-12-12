"""Navigation: every nested screen has one consistent Back button to a real parent page;
main navigation pages have none; unsaved-changes helper is loaded. Presentation only."""
import re

import pytest

from app.services import historical_book as hb
from tests.conftest import login

BACK = re.compile(r'<a class="btn btn-outline-secondary btn-back" href="([^"]+)" data-back')
MAIN = {"main.dashboard", "collections.entry", "contributors.list_contributors", "reports.index", "banking.overview",
        "admin.dashboard", "auth.login", "mukululo_migration.index_never"}
SKIP_PREFIX = ("static", "pwa.", "auth.logout")
SKIP_PARTS = ("pdf", "api_", "template_csv", "contributor_search", "daily_reconciliation_print", "name_detail")


def simple_get_endpoints(app):
    out = []
    for r in app.url_map.iter_rules():
        if "GET" not in r.methods or r.arguments or r.endpoint.startswith(SKIP_PREFIX) or any(p in r.endpoint for p in SKIP_PARTS):
            continue
        out.append((r.endpoint, r.rule))
    return sorted(out)


def test_every_nested_page_has_one_working_back_button_and_main_pages_have_none(app, client, db, admin_user):
    login(client, "admin1")
    missing = []
    for endpoint, rule in simple_get_endpoints(app):
        resp = client.get(rule)
        if resp.status_code != 200:
            continue
        html = resp.data.decode()
        found = BACK.findall(html)
        if endpoint in MAIN:
            assert not found, f"{endpoint} is a main page and should have no Back button"
            continue
        if not found:
            missing.append(endpoint)
            continue
        assert len(found) == 1, endpoint
        assert client.get(found[0]).status_code == 200, f"{endpoint}: Back goes to a broken page {found[0]}"
        assert "bi-arrow-left" in html and "Back</a>" in html
    assert missing == [], f"nested pages without a Back button: {missing}"


def test_dynamic_screens_go_back_to_the_right_parent(client, db, admin_user):
    from app.models import Contributor
    c = Contributor(name="NAV TEST", name_normalized=Contributor.normalize("NAV TEST"), created_by_id=admin_user.id)
    db.session.add(c)
    batch = hb.create_batch("Nav batch", "synthetic", admin_user)
    db.session.commit()
    login(client, "admin1")
    expect = {
        f"/contributors/{c.id}": "/contributors/",
        f"/contributors/{c.id}/edit": f"/contributors/{c.id}",
        f"/reports/mukululo-statement/{c.id}": f"/contributors/{c.id}",
        f"/historical/batches/{batch.id}": "/historical/",
        f"/historical/batches/{batch.id}/import": f"/historical/batches/{batch.id}",
        f"/historical/batches/{batch.id}/finalize": f"/historical/batches/{batch.id}",
        f"/historical/batches/{batch.id}/entries/new": f"/historical/batches/{batch.id}",
        "/migration/mukululo/needs-amount": "/migration/mukululo/",
        "/migration/mukululo/assigned": "/migration/mukululo/",
        "/migration/mukululo/history": "/migration/mukululo/",
        "/migration/mukululo/import": "/migration/mukululo/",
        "/migration/mukululo/finalize": "/migration/mukululo/",
        "/migration/mukululo/": "/admin/",
        "/mukululo-use/new": "/",
        "/mukululo-use/history": "/mukululo-use/new",
        "/mukululo-use/": "/banking/",
        "/banking/reconciliation/new": "/banking/reconciliation",
    }
    for url, parent in expect.items():
        found = BACK.findall(client.get(url).data.decode())
        assert found and found[0].split("?")[0] == parent, (url, found)


def test_navigation_script_is_loaded_and_the_login_form_is_not_guarded(client, db, admin_user):
    assert b'data-no-warn' in client.get("/auth/login").data and b"js/nav.js" in client.get("/auth/login").data
    assert b"btn-back" not in client.get("/auth/login").data
