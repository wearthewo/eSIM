"""Organization isolation: users of organization B, owner or member, get the same 404 for
organization A's IDs as for IDs that do not exist, and nothing of A changes.

Every route that takes an ID is listed from the app itself: a new one fails
``test_id_routes_are_the_known_ones`` until it is added here. All data is synthetic.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.db.models import Role
from tests.web.conftest import Accounts, LoggedIn
from tests.web.management_routes import app_routes
from tests.web.test_admin_pages import add_request
from tests.web.test_batches import generate, rows_csv, validate
from tests.web.test_void import CONFIRM, NAME, started

UNKNOWN = 999_999_999
# Token routes are not organization-scoped: the 32-byte random token is the secret.
TOKEN_ROUTES = {"/invite/{token}", "/signup/confirm/{token}"}
ID_ROUTES = {
    ("GET", "/history/batches/{batch_id}/void"),
    ("POST", "/history/batches/{batch_id}/void"),
    ("POST", "/team/users/{user_id}/reset-link"),
    ("POST", "/team/users/{user_id}/disable"),
    ("POST", "/team/users/{user_id}/enable"),
    ("GET", "/admin/orgs/{org_id}"),
    ("POST", "/admin/orgs/{org_id}/disable"),
    ("POST", "/admin/orgs/{org_id}/enable"),
    ("POST", "/admin/orgs/{org_id}/quota"),
    ("POST", "/admin/orgs/{org_id}/invite"),
    ("POST", "/admin/requests/{request_id}/approve"),
    ("POST", "/admin/requests/{request_id}/reject"),
    ("POST", "/admin/users/{user_id}/reset-link"),
    ("POST", "/admin/users/{user_id}/disable"),
    ("POST", "/admin/users/{user_id}/enable"),
}
FORM = {**CONFIRM, "daily_row_quota": "1", "email": "new@alpha.test", "role": "member"}


class TwoOrgs:
    """Org A (owner, member, a generated batch, a checked batch) and org B (owner, member)."""

    def __init__(self, app: FastAPI, accts: Accounts) -> None:
        self.app, self.accts = app, accts
        self.org_a = accts.org("Alpha (test)")
        self.org_b = accts.org("Beta (test)")
        self.owner_a = accts.user("owner@alpha.test", org_id=self.org_a, role=Role.OWNER)
        self.member_a = accts.user("member@alpha.test", org_id=self.org_a, role=Role.MEMBER)
        self.owner_b = accts.user("owner@beta.test", org_id=self.org_b, role=Role.OWNER)
        self.member_b = accts.user("member@beta.test", org_id=self.org_b, role=Role.MEMBER)
        with self.client(self.owner_a) as owner:
            self.generated = started(owner)  # parts generated: fingerprints and usage exist
            self.checked_data = rows_csv(range(100, 104))
            _, checked = validate(owner, "checked.csv", self.checked_data)
        assert checked is not None
        self.checked = checked  # its rows are in the upload cache
        self.request_id = add_request(accts)  # superadmin-only, like every /admin ID

    def client(self, user_id: int) -> TestClient:
        return LoggedIn(self.app, user_id, self.accts.session(user_id)).client(
            follow_redirects=False
        )

    def snapshot(self) -> list:
        """Everything a cross-organization request could change."""
        queries = (
            "SELECT id, status, parts_downloaded, error_count FROM batches ORDER BY id",
            "SELECT count(*) FROM code_fingerprints",
            "SELECT coalesce(sum(rows_generated), 0) FROM usage",
            "SELECT id, disabled, role, organization_id FROM users ORDER BY id",
            "SELECT id, disabled, daily_row_quota FROM organizations ORDER BY id",
            "SELECT id, status FROM access_requests ORDER BY id",
            "SELECT count(*) FROM invites",
            "SELECT count(*) FROM password_tokens",
            "SELECT count(*) FROM audit_log",
        )
        return [[tuple(r) for r in self.accts.sql(q)] for q in queries]


@pytest.fixture
def orgs(web_app: FastAPI, accts: Accounts) -> TwoOrgs:
    return TwoOrgs(web_app, accts)


def test_id_routes_are_the_known_ones(web_app: FastAPI) -> None:
    with_ids = {(m, p) for m, p in app_routes(web_app, "") if "{" in p}
    assert with_ids == ID_ROUTES | {(m, p) for m, p in with_ids if p in TOKEN_ROUTES}


@pytest.mark.parametrize("attacker", ["owner_b", "member_b"])
def test_other_organizations_ids_get_the_unknown_id_404(orgs: TwoOrgs, attacker: str) -> None:
    theirs = {
        "batch_id": orgs.generated,
        "user_id": orgs.member_a,
        "org_id": orgs.org_a,
        "request_id": orgs.request_id,
    }
    unknown = dict.fromkeys(theirs, UNKNOWN)
    before = orgs.snapshot()
    with orgs.client(getattr(orgs, attacker)) as c:
        for method, path in sorted(ID_ROUTES):
            data = FORM if method == "POST" else None
            stolen = c.request(method, path.format(**theirs), data=data)
            missing = c.request(method, path.format(**unknown), data=data)
            assert stolen.status_code == 404, (method, path)
            assert stolen.content == missing.content, (method, path)
    assert orgs.snapshot() == before


@pytest.mark.parametrize("attacker", ["owner_b", "member_b"])
@pytest.mark.parametrize("with_file", [True, False])
def test_generate_with_another_organizations_batch_is_404(
    orgs: TwoOrgs, attacker: str, with_file: bool
) -> None:
    """Form-field IDs too: both A's generated batch and its checked (cached) one."""
    before = orgs.snapshot()
    with orgs.client(getattr(orgs, attacker)) as c:
        targets = ((orgs.generated, rows_csv(range(1, 9))), (orgs.checked, orgs.checked_data))
        for batch_id, data in targets:
            responses = []
            for target in (batch_id, UNKNOWN):
                if with_file:
                    responses.append(generate(c, target, NAME, data))
                else:
                    form = {"company_name": "Beta (test)", "batch_id": str(target)}
                    responses.append(c.post("/generate", data=form, files={"x": ("", b"")}))
            stolen, missing = responses
            assert stolen.status_code == 404
            assert stolen.text == missing.text
    assert orgs.snapshot() == before
    with orgs.client(orgs.owner_a) as owner:  # A's cached rows are still there for A
        form = {"company_name": "Alpha (test)", "batch_id": str(orgs.checked)}
        response = owner.post("/generate", data=form, files={"x": ("", b"")})
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"


@pytest.mark.parametrize("attacker", ["owner_b", "member_b"])
def test_history_shows_only_the_own_organization(orgs: TwoOrgs, attacker: str) -> None:
    with orgs.client(getattr(orgs, attacker)) as c:
        for url in ("/history", f"/history?org={orgs.org_a}"):
            html = c.get(url).text
            assert NAME not in html and "Alpha (test)" not in html
            assert f"/history/batches/{orgs.generated}/void" not in html
