"""The owner's team page (/team). All data is synthetic."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from markupsafe import escape
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.management import (
    MSG_CANT_INVITE,
    MSG_HAS_ACCOUNT,
    MSG_INVITE_LIMIT,
    MSG_OTHER_ACCOUNT,
    MSG_PENDING_OWNER,
)
from app.db.models import Role
from app.settings import DEFAULT_INVITE_DAILY_CAP_TOTAL, DEFAULT_INVITE_DAILY_LIMIT
from app.web.auth import CSRF_HEADER, MSG_FORBIDDEN
from tests.web.conftest import Accounts, LoggedIn
from tests.web.management_routes import (
    TEAM_GETS,
    TEAM_POSTS,
    app_routes,
    audit_actions,
    count,
    fill,
    link_token,
    use_link,
)

Browser = Callable[..., TestClient]
CANT_INVITE = str(escape(MSG_CANT_INVITE))  # as the page shows it (&#39;)


@dataclass
class Team:
    org_id: int
    owner: LoggedIn
    member: int
    co_owner: int
    other_org_user: int
    superadmin: int

    def client(self) -> TestClient:
        return self.owner.client(follow_redirects=False)


@pytest.fixture
def team(web_app: FastAPI, accts: Accounts) -> Team:
    org_id = accts.org("Team Org (test)")
    owner = accts.user("owner@org.test", org_id=org_id, role=Role.OWNER)
    return Team(
        org_id=org_id,
        owner=LoggedIn(web_app, owner, accts.session(owner)),
        member=accts.user("member@org.test", org_id=org_id, role=Role.MEMBER),
        co_owner=accts.user("co-owner@org.test", org_id=org_id, role=Role.OWNER),
        other_org_user=accts.user("stranger@org.test", role=Role.MEMBER),  # another org
        superadmin=accts.user("admin@org.test", superadmin=True, role=Role.MEMBER),
    )


def disabled(accts: Accounts, user_id: int) -> bool:
    return accts.sql("SELECT disabled FROM users WHERE id = :i", i=user_id)[0][0]


def test_team_routes_are_the_known_ones(web_app: FastAPI) -> None:
    expected = [("GET", p) for p in TEAM_GETS] + [("POST", p) for p in TEAM_POSTS]
    assert app_routes(web_app, "/team") == sorted(expected)


def test_team_page_lists_own_organization(team: Team) -> None:
    page = team.client().get("/team")
    assert page.status_code == 200
    for email in ("owner@org.test", "member@org.test", "co-owner@org.test"):
        assert email in page.text
    assert "stranger@org.test" not in page.text
    assert "admin@org.test" not in page.text
    assert "owner@org.test (you)" in page.text
    assert f'action="/team/users/{team.member}/disable"' in page.text
    assert f"/team/users/{team.co_owner}/" not in page.text  # no buttons for owners
    assert 'href="/team">Team</a>' in page.text


def test_owner_invites_member(team: Team, accts: Accounts, browser: Browser) -> None:
    response = team.client().post(
        "/team/invite", data={"email": "New.Person@org.test", "role": "owner"}
    )
    assert response.status_code == 200
    assert 'data-copy-target="one-time-link"' in response.text
    row = accts.sql(
        "SELECT id, role, organization_id FROM users WHERE email = 'new.person@org.test'"
    )[0]
    assert (row[1], row[2]) == ("member", team.org_id)  # the submitted role was ignored
    assert count(accts, "invites", "role = 'member'") == 1
    assert audit_actions(accts) == [
        ("invite_created", "success", team.owner.user_id, row[0], team.org_id)
    ]
    assert use_link(browser(), link_token(response.text)) == 303


def test_owner_cannot_reinvite_pending_owner(team: Team, accts: Accounts) -> None:
    pending = accts.user("pending.owner@org.test", org_id=team.org_id, password_hash=None)
    response = team.client().post("/team/invite", data={"email": "pending.owner@org.test"})
    assert response.status_code == 400
    assert MSG_PENDING_OWNER in response.text
    assert accts.sql("SELECT role FROM users WHERE id = :i", i=pending)[0][0] == "owner"
    assert count(accts, "invites") == 0


def test_owner_cannot_invite_another_organizations_user(team: Team, accts: Accounts) -> None:
    response = team.client().post(
        "/team/invite", data={"email": "stranger@org.test", "role": "member"}
    )
    assert response.status_code == 400
    assert CANT_INVITE in response.text
    assert MSG_OTHER_ACCOUNT not in response.text
    assert count(accts, "invites") == 0


def test_refusals_look_the_same_and_are_audited_without_the_address(
    team: Team, accts: Accounts
) -> None:
    """Another organization's user and a superadmin get the same generic answer; the
    audit row names the actor and organization only."""
    users_before = count(accts, "users")
    other = team.client().post("/team/invite", data={"email": "Stranger@Org.Test"})
    superadmin = team.client().post("/team/invite", data={"email": "admin@org.test"})
    assert other.status_code == superadmin.status_code == 400
    assert other.text == superadmin.text
    assert f'<p class="error" role="alert">{CANT_INVITE}</p>' in other.text
    for page in (other, superadmin):
        assert "stranger" not in page.text.lower()
        assert "admin@org.test" not in page.text
    assert count(accts, "invites") == 0
    assert count(accts, "users") == users_before
    refused = ("invite_refused", "failure", team.owner.user_id, None, team.org_id)
    assert audit_actions(accts) == [refused, refused]
    for row in accts.sql("SELECT * FROM audit_log"):
        assert not any("@" in str(value) for value in row)  # no address in any column


def test_owner_messages_inside_the_organization_are_unchanged(team: Team) -> None:
    response = team.client().post("/team/invite", data={"email": "member@org.test"})
    assert response.status_code == 400
    assert MSG_HAS_ACCOUNT in response.text


# --- Daily invite limits -------------------------------------------------------------------


def shift_to_yesterday(accts: Accounts) -> None:
    """Move every invite and audit row back one day, as if the UTC day had changed."""

    def _shift(db: Session) -> None:
        for table in ("invites", "audit_log"):
            db.execute(text(f"UPDATE {table} SET created_at = created_at - interval '1 day'"))  # noqa: S608

    accts.run(_shift)


def owner_of_new_org(web_app: FastAPI, accts: Accounts, name: str) -> tuple[int, TestClient]:
    org_id = accts.org(f"{name} (test)")
    owner = accts.user(f"owner@{name.lower()}.test", org_id=org_id)
    return org_id, LoggedIn(web_app, owner, accts.session(owner)).client(follow_redirects=False)


def invite_many(owner: TestClient, prefix: str, n: int) -> None:
    for i in range(n):
        response = owner.post("/team/invite", data={"email": f"{prefix}{i}@org.test"})
        assert response.status_code == 200, (prefix, i)


def test_owner_invite_limit_per_organization_and_day(team: Team, accts: Accounts) -> None:
    assert DEFAULT_INVITE_DAILY_LIMIT == 10
    owner = team.client()
    invite_many(owner, "new", DEFAULT_INVITE_DAILY_LIMIT)
    users_before = count(accts, "users")
    response = owner.post("/team/invite", data={"email": "eleventh@org.test"})
    assert response.status_code == 429
    assert f'<p class="error" role="alert">{escape(MSG_INVITE_LIMIT)}</p>' in response.text
    assert count(accts, "invites") == DEFAULT_INVITE_DAILY_LIMIT
    assert count(accts, "users") == users_before  # nothing stored
    assert audit_actions(accts)[-1] == (
        "invite_refused",
        "failure",
        team.owner.user_id,
        None,
        team.org_id,
    )
    # Re-inviting a pending member counts too (it makes a new invite).
    assert owner.post("/team/invite", data={"email": "new0@org.test"}).status_code == 429

    shift_to_yesterday(accts)  # a new UTC day starts the count again
    assert owner.post("/team/invite", data={"email": "eleventh@org.test"}).status_code == 200


def test_refusals_count_toward_the_organization_limit(team: Team, accts: Accounts) -> None:
    owner = team.client()
    for _ in range(DEFAULT_INVITE_DAILY_LIMIT):
        assert owner.post("/team/invite", data={"email": "stranger@org.test"}).status_code == 400
    response = owner.post("/team/invite", data={"email": "new@org.test"})
    assert response.status_code == 429
    assert count(accts, "invites") == 0


def test_owner_invites_have_a_global_daily_cap(web_app: FastAPI, accts: Accounts) -> None:
    """The 31st owner invite of the day across organizations gets 429, from an
    organization under its own limit, with the same page as the organization limit."""
    assert DEFAULT_INVITE_DAILY_CAP_TOTAL == 30
    _, late = owner_of_new_org(web_app, accts, "Late")
    accts.user("stranger@elsewhere.test", role=Role.MEMBER)  # another organization's user
    for _ in range(DEFAULT_INVITE_DAILY_LIMIT):  # refusals: they add no user to the page
        response = late.post("/team/invite", data={"email": "stranger@elsewhere.test"})
        assert response.status_code == 400
    org_limit = late.post("/team/invite", data={"email": "first@org.test"})
    assert org_limit.status_code == 429

    shift_to_yesterday(accts)  # "Late" is back under its own limit
    for name, n in (("Alpha", 10), ("Beta", 10), ("Gamma", 9)):
        invite_many(owner_of_new_org(web_app, accts, name)[1], name.lower(), n)
    _, delta = owner_of_new_org(web_app, accts, "Delta")
    invite_many(delta, "delta", 1)  # the 30th
    assert count(accts, "invites", "created_at > now() - interval '1 hour'") == 30

    global_cap = late.post("/team/invite", data={"email": "first@org.test"})
    assert global_cap.status_code == 429
    assert global_cap.text == org_limit.text  # never says which limit it was
    assert delta.post("/team/invite", data={"email": "delta1@org.test"}).status_code == 429
    assert count(accts, "invites", "created_at > now() - interval '1 hour'") == 30


def test_superadmin_invites_never_count_and_are_never_limited(
    team: Team, web_app: FastAPI, accts: Accounts
) -> None:
    admin = LoggedIn(web_app, team.superadmin, accts.session(team.superadmin)).client(
        follow_redirects=False
    )
    for i in range(DEFAULT_INVITE_DAILY_CAP_TOTAL + 1):
        response = admin.post(
            f"/admin/orgs/{team.org_id}/invite",
            data={"email": f"by.admin{i}@org.test", "role": "member"},
        )
        assert response.status_code == 200, i
    owner = team.client()
    invite_many(owner, "by.owner", DEFAULT_INVITE_DAILY_LIMIT)  # admin invites didn't count
    assert owner.post("/team/invite", data={"email": "over@org.test"}).status_code == 429
    response = admin.post(
        f"/admin/orgs/{team.org_id}/invite", data={"email": "more@org.test", "role": "member"}
    )
    assert response.status_code == 200
    # The superadmin still gets the specific message for another organization's user.
    response = admin.post(
        f"/admin/orgs/{team.org_id}/invite", data={"email": "stranger@org.test", "role": "member"}
    )
    assert response.status_code == 400
    assert MSG_OTHER_ACCOUNT in response.text


def test_owner_invite_rejects_bad_email(team: Team, accts: Accounts) -> None:
    response = team.client().post("/team/invite", data={"email": "nope"})
    assert response.status_code == 400
    assert count(accts, "invites") == 0


def test_owner_reset_link_for_member(team: Team, accts: Accounts, browser: Browser) -> None:
    response = team.client().post(f"/team/users/{team.member}/reset-link")
    assert response.status_code == 200
    assert use_link(browser(), link_token(response.text)) == 303
    assert audit_actions(accts)[0] == (
        "password_link_created",
        "success",
        team.owner.user_id,
        team.member,
        team.org_id,
    )


def test_disabling_member_ends_sessions(web_app: FastAPI, team: Team, accts: Accounts) -> None:
    member = LoggedIn(web_app, team.member, accts.session(team.member)).client(
        follow_redirects=False
    )
    assert member.get("/").status_code == 200
    response = team.client().post(f"/team/users/{team.member}/disable")
    assert response.status_code == 303
    assert response.headers["location"] == "/team"
    assert disabled(accts, team.member)
    assert count(accts, "sessions", "user_id = :u", u=team.member) == 0
    assert member.get("/").status_code == 303

    assert team.client().post(f"/team/users/{team.member}/reset-link").status_code == 400
    assert team.client().post(f"/team/users/{team.member}/enable").status_code == 303
    assert not disabled(accts, team.member)
    assert [(a[0], a[3]) for a in audit_actions(accts)] == [
        ("user_disabled", team.member),
        ("user_enabled", team.member),
    ]


@pytest.mark.parametrize("target", ["co_owner", "self", "other_org_user", "superadmin", "unknown"])
@pytest.mark.parametrize("action", ["disable", "enable", "reset-link"])
def test_owner_gets_404_outside_scope(
    team: Team, accts: Accounts, target: str, action: str
) -> None:
    user_id = {
        "co_owner": team.co_owner,
        "self": team.owner.user_id,
        "other_org_user": team.other_org_user,
        "superadmin": team.superadmin,
        "unknown": 999_999,
    }[target]
    response = team.client().post(f"/team/users/{user_id}/{action}")
    assert response.status_code == 404
    assert count(accts, "users", "disabled") == 0
    assert count(accts, "password_tokens") == 0
    assert count(accts, "audit_log") == 0


def test_member_gets_404_on_team(web_app: FastAPI, team: Team, accts: Accounts) -> None:
    c = LoggedIn(web_app, team.member, accts.session(team.member)).client(follow_redirects=False)
    unknown = c.get("/no-such-page")
    for method, path in app_routes(web_app, "/team"):
        url = fill(path, user_id=team.co_owner)
        response = c.request(
            method, url, data={"email": "x@org.test"} if method == "POST" else None
        )
        assert response.status_code == 404, (method, path)
        assert response.content == unknown.content
    assert 'href="/team"' not in c.get("/").text
    assert count(accts, "invites") == count(accts, "audit_log") == 0


def test_superadmin_without_organization_gets_404_on_team(
    web_app: FastAPI, team: Team, accts: Accounts
) -> None:
    c = LoggedIn(web_app, team.superadmin, accts.session(team.superadmin)).client()
    assert c.get("/team").status_code == 404


@pytest.mark.parametrize("token", [None, "wrong"])
def test_csrf_required_on_every_team_post(team: Team, accts: Accounts, token: str | None) -> None:
    c = team.client()
    del c.headers[CSRF_HEADER]
    for path in TEAM_POSTS:
        data = {"email": "x@org.test"}
        if token is not None:
            data["csrf_token"] = token
        response = c.post(fill(path, user_id=team.member), data=data)
        assert response.status_code == 403, path
        assert response.text == MSG_FORBIDDEN
    assert count(accts, "audit_log") == count(accts, "invites") == 0
    assert not disabled(accts, team.member)
