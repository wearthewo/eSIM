"""Self sign-up (SIGNUP_MODE=open): /signup and /signup/confirm/<token>.

Email goes to a ``FakeMailer``; background tasks run before ``TestClient`` returns, so
the outbox is filled when a POST returns. All data is synthetic.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import signup
from app.mail import FakeMailer, Message
from app.settings import Secret, Settings
from app.web.auth import MSG_FORBIDDEN, MSG_TIMED_OUT, SESSION_COOKIE, RedactInviteTokens
from app.web.signup import MSG_EMAIL, MSG_ORGANIZATION, MSG_SIGNUP_LINK_INVALID, SIGNUP_PURPOSE
from tests.web.conftest import Accounts
from tests.web.management_routes import (
    NEW_PASSWORD,
    STALE_WAYS,
    count,
    form_token,
    stale_form_token,
)

Browser = Callable[..., TestClient]

EMAIL = "founder@signup.test"
ORG = "Signup Travel (test)"
LINK = re.compile(r"http://testserver/signup/confirm/([A-Za-z0-9_-]{43})")
SENT = "Check your email to finish signing up. The link is valid for 24 hours."


@pytest.fixture
def open_settings(web_settings: Settings) -> Settings:
    return dataclasses.replace(
        web_settings,
        email_backend="resend",
        resend_api_key=Secret("re_synthetic_test_key_0123456789abcdef"),
        email_from="eSIM Sheet <no-reply@mail.example.invalid>",
        signup_mode="open",
    )


@pytest.fixture
def outbox() -> FakeMailer:
    return FakeMailer()


@pytest.fixture
def make_open(
    make_app: Callable[..., FastAPI], open_settings: Settings, outbox: FakeMailer
) -> Callable[..., FastAPI]:
    def _make(mailer: FakeMailer | None = None, **changes: object) -> FastAPI:
        settings = dataclasses.replace(open_settings, **changes)
        return make_app(settings, mailer=mailer or outbox)

    return _make


@pytest.fixture
def open_app(make_open: Callable[..., FastAPI]) -> FastAPI:
    return make_open()


def visitor(browser: Browser, app: FastAPI, ip: str = "203.0.113.7") -> TestClient:
    return browser(ip=ip, app=app)


def sign_up(c: TestClient, email: str = EMAIL, org: str = ORG, **fields: str):
    token = form_token(c.get("/signup").text)
    data = {"form_token": token, "email": email, "organization_name": org, "website": ""}
    return c.post("/signup", data={**data, **fields})


def emailed_token(message: Message) -> str:
    [token] = set(LINK.findall(message.text))
    assert set(LINK.findall(message.html)) == {token}
    return token


def confirm(c: TestClient, token: str, password: str = NEW_PASSWORD):
    page = c.get(f"/signup/confirm/{token}")
    if page.status_code != 200:
        return page
    data = {"form_token": form_token(page.text), "password": password, "password_confirm": password}
    return c.post(f"/signup/confirm/{token}", data=data)


def audit(accts: Accounts, action: str) -> list[tuple]:
    return [
        tuple(r)
        for r in accts.sql(
            "SELECT outcome, user_id, target_user_id, organization_id FROM audit_log "
            "WHERE action = :action ORDER BY id",
            action=action,
        )
    ]


# --- Modes ----------------------------------------------------------------------------------


def test_approval_mode_has_no_signup(anon: TestClient, accts: Accounts) -> None:
    assert anon.get("/signup").status_code == 404
    assert anon.post("/signup", data={}).status_code == 404
    assert anon.get(f"/signup/confirm/{'a' * 43}").status_code == 404
    assert anon.get("/request-access").status_code == 200
    login = anon.get("/login").text
    assert 'href="/request-access"' in login and 'href="/signup"' not in login
    assert "Accounts are by invitation only." in login


def test_open_mode_without_email_refuses_to_start(make_app, open_settings: Settings) -> None:
    from app.settings import SettingsError

    with pytest.raises(SettingsError, match="SIGNUP_MODE is open but email is off"):
        make_app(open_settings, mailer=None)


def test_open_mode_redirects_request_access(open_app: FastAPI, browser: Browser) -> None:
    c = visitor(browser, open_app)
    for response in (c.get("/request-access"), c.post("/request-access", data={})):
        assert response.status_code == 303
        assert response.headers["location"] == "/signup"
    login = c.get("/login").text
    assert 'No account yet? <a href="/signup">Sign up</a>.' in login
    assert "/request-access" not in login and "invitation only" not in login


# --- Requesting a link: one answer for everything ---------------------------------------------


def test_new_email_gets_a_link(
    open_app: FastAPI, browser: Browser, accts: Accounts, outbox: FakeMailer
) -> None:
    response = sign_up(visitor(browser, open_app), email="  Founder@Signup.TEST ")
    assert response.status_code == 200
    assert SENT in response.text
    assert "set-cookie" not in response.headers
    assert response.headers["cache-control"] == "no-store"
    [message] = outbox.outbox
    assert message.to == EMAIL  # normalized
    assert message.subject == "Confirm your eSIM Sheet sign-up"
    token = emailed_token(message)
    assert token not in response.text
    assert accts.sql("SELECT email, organization_name, used_at FROM pending_signups") == [
        (EMAIL, ORG, None)
    ]
    assert audit(accts, "signup_requested") == [("success", None, None, None)]


def test_email_holds_no_typed_text(open_app: FastAPI, browser: Browser, outbox: FakeMailer) -> None:
    sign_up(visitor(browser, open_app), org="Visit evil.example")
    [message] = outbox.outbox
    for part in (message.subject, message.text, message.html):
        assert "Visit evil.example" not in part
        assert "evil.example" not in part
        assert "Visit" not in part
    token = emailed_token(message)
    assert f"http://testserver/signup/confirm/{token}" in message.text
    assert "expires in 24 hours" in message.text


def test_same_answer_whatever_happens(
    make_open: Callable[..., FastAPI], browser: Browser, accts: Accounts, outbox: FakeMailer
) -> None:
    app = make_open(signup_daily_cap=4)
    accts.user("existing@signup.test")
    accts.user("invited@signup.test", password_hash=None)  # invited, no password yet

    new = sign_up(visitor(browser, app, "198.51.100.1"))
    existing = sign_up(visitor(browser, app, "198.51.100.2"), email="existing@signup.test")
    invited = sign_up(visitor(browser, app, "198.51.100.3"), email="INVITED@signup.test")
    honeypot = sign_up(visitor(browser, app, "198.51.100.4"), email="bot@signup.test", website="x")
    for response in (existing, invited, honeypot):
        assert response.status_code == new.status_code == 200
        assert response.content == new.content
        assert response.headers.get("set-cookie") is None
    assert [m.to for m in outbox.outbox] == [EMAIL]  # nothing for existing accounts
    assert count(accts, "pending_signups") == 1
    assert count(accts, "users") == 2  # no second account


def test_ip_prefix_limit(open_app: FastAPI, browser: Browser, outbox: FakeMailer) -> None:
    first = sign_up(visitor(browser, open_app, "203.0.113.10"), email="a1@signup.test")
    for i in range(2, signup.IP_LIMIT + 1):
        sign_up(visitor(browser, open_app, "203.0.113.10"), email=f"a{i}@signup.test")
    assert len(outbox.outbox) == signup.IP_LIMIT

    over = sign_up(visitor(browser, open_app, "203.0.113.99"), email="over@signup.test")  # same /24
    assert over.content == first.content
    assert len(outbox.outbox) == signup.IP_LIMIT

    sign_up(visitor(browser, open_app, "198.51.100.7"), email="other@signup.test")
    assert len(outbox.outbox) == signup.IP_LIMIT + 1


def test_existing_accounts_count_towards_the_ip_limit(
    open_app: FastAPI, browser: Browser, accts: Accounts, outbox: FakeMailer
) -> None:
    accts.user("existing@signup.test")
    for _ in range(signup.IP_LIMIT):  # probing one address over and over
        sign_up(visitor(browser, open_app), email="existing@signup.test")
    sign_up(visitor(browser, open_app), email="fresh@signup.test")
    assert outbox.outbox == []


def test_per_email_limit(open_app: FastAPI, browser: Browser, outbox: FakeMailer) -> None:
    ips = [f"198.51.{n}.1" for n in range(signup.MAX_PER_EMAIL + 1)]  # no IP limit in the way
    responses = [sign_up(visitor(browser, open_app, ip)) for ip in ips]
    assert len(outbox.outbox) == signup.MAX_PER_EMAIL
    assert responses[-1].content == responses[0].content


def test_confirm_page_is_noindex_without_preview_tags(
    open_app: FastAPI, browser: Browser, outbox: FakeMailer
) -> None:
    """A token page: noindex, and no canonical or og:url that could carry the token
    (app/web/seo.py); the sign-up form itself is a public, indexable page."""
    c = visitor(browser, open_app)
    assert 'property="og:url" content="http://testserver/signup"' in c.get("/signup").text
    sign_up(c)
    token = emailed_token(outbox.outbox[0])
    for response in (c.get(f"/signup/confirm/{token}"), c.get(f"/signup/confirm/{'a' * 43}")):
        html = response.text
        assert '<meta name="robots" content="noindex, nofollow">' in html
        assert 'property="og:' not in html and 'rel="canonical"' not in html
        assert "ld+json" not in html
        assert token not in html.split("<body", 1)[0]


def test_a_new_link_replaces_the_earlier_one(
    open_app: FastAPI, browser: Browser, outbox: FakeMailer
) -> None:
    sign_up(visitor(browser, open_app, "198.51.100.1"))
    sign_up(visitor(browser, open_app, "198.51.101.1"))
    first, second = (emailed_token(m) for m in outbox.outbox)
    c = visitor(browser, open_app, "198.51.102.1")
    assert c.get(f"/signup/confirm/{first}").status_code == 404
    assert c.get(f"/signup/confirm/{second}").status_code == 200


def test_daily_cap(
    make_open: Callable[..., FastAPI], browser: Browser, accts: Accounts, outbox: FakeMailer
) -> None:
    app = make_open(signup_daily_cap=2)
    responses = [
        sign_up(visitor(browser, app, f"198.51.{n}.1"), email=f"user{n}@signup.test")
        for n in range(3)
    ]
    assert len(outbox.outbox) == 2
    assert responses[2].content == responses[0].content
    assert audit(accts, "signup_cap_reached") == [("failure", None, None, None)]
    assert count(accts, "pending_signups") == 2

    # A new UTC day starts the count again.
    accts.sql("UPDATE pending_signups SET created_at = created_at - interval '1 day' RETURNING id")
    sign_up(visitor(browser, app, "198.51.9.1"), email="tomorrow@signup.test")
    assert len(outbox.outbox) == 3


def test_daily_cap_zero_sends_nothing(
    make_open: Callable[..., FastAPI], browser: Browser, outbox: FakeMailer
) -> None:
    assert sign_up(visitor(browser, make_open(signup_daily_cap=0))).status_code == 200
    assert outbox.outbox == []


def test_send_failure_never_shows_the_link(
    make_open: Callable[..., FastAPI], browser: Browser, accts: Accounts, caplog
) -> None:
    caplog.set_level(logging.DEBUG)
    failing = FakeMailer(fail=True)
    app = make_open(mailer=failing)
    response = sign_up(visitor(browser, app))
    assert response.status_code == 200 and SENT in response.text
    assert "/signup/confirm/" not in response.text
    assert audit(accts, "email_failed") == [("failure", None, None, None)]
    records = [r for r in caplog.records if not r.name.startswith(("httpx", "httpcore"))]
    logged = "\n".join(f"{r.getMessage()} {r.args!s}" for r in records)
    assert "email not sent (fake outage)" in logged
    assert EMAIL not in logged and ORG not in logged and "/signup/confirm/" not in logged


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"email": "not-an-email"}, MSG_EMAIL),
        ({"organization_name": "  "}, MSG_ORGANIZATION),
        ({"organization_name": "x" * 201}, MSG_ORGANIZATION),
    ],
)
def test_invalid_input_is_shown_and_nothing_sent(
    open_app: FastAPI, browser: Browser, accts: Accounts, outbox, fields, message
) -> None:
    response = sign_up(visitor(browser, open_app), **fields)
    assert response.status_code == 400
    assert message in response.text
    assert outbox.outbox == [] and count(accts, "pending_signups") == 0


def test_form_token_required(open_app: FastAPI, browser: Browser, outbox) -> None:
    c = visitor(browser, open_app)
    c.get("/signup")
    data = {"email": EMAIL, "organization_name": ORG}
    response = c.post("/signup", data=data)
    assert response.status_code == 403 and response.text == MSG_FORBIDDEN
    assert outbox.outbox == []


@pytest.mark.parametrize("how", STALE_WAYS)
def test_timed_out_form_is_shown_again_with_only_the_email(
    open_app: FastAPI, browser: Browser, outbox, how: str
) -> None:
    c = visitor(browser, open_app)
    stale = stale_form_token(c, c.get("/signup").text, SIGNUP_PURPOSE, how)
    data = {"form_token": stale, "email": EMAIL, "organization_name": "Injected Words Ltd"}
    response = c.post("/signup", data=data)
    assert response.status_code == 403
    assert MSG_TIMED_OUT in response.text
    assert f'value="{EMAIL}"' in response.text
    assert "Injected Words" not in response.text
    assert outbox.outbox == []


# --- Confirming --------------------------------------------------------------------------------


def _requested(app: FastAPI, browser: Browser, outbox: FakeMailer, **kw: str) -> str:
    sign_up(visitor(browser, app, "198.51.100.50"), **kw)
    return emailed_token(outbox.outbox[-1])


def test_confirm_creates_org_and_owner_and_logs_in(
    make_open: Callable[..., FastAPI], browser: Browser, accts: Accounts, outbox
) -> None:
    app = make_open(signup_org_daily_rows=777)
    token = _requested(app, browser, outbox)
    c = visitor(browser, app, "198.51.100.60")
    page = c.get(f"/signup/confirm/{token}")
    assert page.status_code == 200
    assert f"<strong>{EMAIL}</strong>" in page.text
    assert f"<strong>{ORG}</strong>" in page.text  # the confirm page may show it
    assert f'action="/signup/confirm/{token}"' in page.text

    response = confirm(c, token)
    assert response.status_code == 303 and response.headers["location"] == "/"
    assert SESSION_COOKIE in response.cookies
    assert c.get("/", follow_redirects=False).status_code == 200  # logged in

    [(org_id, name, quota)] = accts.sql("SELECT id, name, daily_row_quota FROM organizations")
    assert (name, quota) == (ORG, 777)
    [(user_id, email, role, org)] = accts.sql("SELECT id, email, role, organization_id FROM users")
    assert (email, role, org) == (EMAIL, "owner", org_id)
    assert audit(accts, "signup_completed") == [("success", user_id, user_id, org_id)]
    assert count(accts, "pending_signups", "used_at IS NOT NULL") == 1


def test_link_is_single_use(open_app: FastAPI, browser: Browser, accts: Accounts, outbox) -> None:
    token = _requested(open_app, browser, outbox)
    assert confirm(visitor(browser, open_app, "198.51.100.61"), token).status_code == 303
    again = confirm(visitor(browser, open_app, "198.51.100.62"), token)
    assert again.status_code == 404
    assert MSG_SIGNUP_LINK_INVALID in again.text
    assert 'href="/signup">Sign up again</a>' in again.text
    assert count(accts, "users") == 1 and count(accts, "organizations") == 1


@pytest.mark.parametrize("token", ["a" * 43, "short", "x" * 44, "%00" * 3])
def test_wrong_tokens(open_app: FastAPI, browser: Browser, token: str) -> None:
    response = visitor(browser, open_app).get(f"/signup/confirm/{token}")
    assert response.status_code == 404
    assert MSG_SIGNUP_LINK_INVALID in response.text


def test_expired_link(open_app: FastAPI, browser: Browser, accts: Accounts, outbox) -> None:
    token = _requested(open_app, browser, outbox)
    accts.sql("UPDATE pending_signups SET expires_at = now() - interval '1 minute' RETURNING id")
    assert confirm(visitor(browser, open_app), token).status_code == 404
    assert count(accts, "users") == 0


def test_account_made_meanwhile_gets_no_second_one(
    open_app: FastAPI, browser: Browser, accts: Accounts, outbox
) -> None:
    token = _requested(open_app, browser, outbox)
    accts.user(EMAIL)  # invited by someone else before the link was used
    assert confirm(visitor(browser, open_app), token).status_code == 404
    assert count(accts, "users") == 1


def test_race_on_the_email_is_the_invalid_page(
    open_app: FastAPI, browser: Browser, accts: Accounts, outbox, monkeypatch
) -> None:
    token = _requested(open_app, browser, outbox)
    c = visitor(browser, open_app)
    page = c.get(f"/signup/confirm/{token}")
    accts.user(EMAIL)
    # As if the other confirmation committed between our check and our insert.
    monkeypatch.setattr(signup.accounts, "user_by_email", lambda db, email: None)
    data = {
        "form_token": form_token(page.text),
        "password": NEW_PASSWORD,
        "password_confirm": NEW_PASSWORD,
    }
    response = c.post(f"/signup/confirm/{token}", data=data)
    assert response.status_code == 404
    assert count(accts, "users") == 1
    assert count(accts, "organizations") == 1  # only accts.user's own
    assert count(accts, "pending_signups", "used_at IS NULL") == 1


def test_all_or_nothing(
    open_app: FastAPI, browser: Browser, accts: Accounts, outbox, monkeypatch
) -> None:
    token = _requested(open_app, browser, outbox)
    real_audit = signup.accounts.audit

    def failing_audit(db, action, *args, **kwargs):
        if action == signup.SIGNUP_COMPLETED:
            raise RuntimeError("synthetic failure after the inserts")
        return real_audit(db, action, *args, **kwargs)

    monkeypatch.setattr(signup.accounts, "audit", failing_audit)
    c = browser(app=open_app, raise_server_exceptions=False)
    assert confirm(c, token).status_code == 500
    assert count(accts, "organizations") == 0 and count(accts, "users") == 0
    assert count(accts, "pending_signups", "used_at IS NULL") == 1

    monkeypatch.setattr(signup.accounts, "audit", real_audit)
    assert confirm(visitor(browser, open_app), token).status_code == 303


def test_password_rules_apply(open_app: FastAPI, browser: Browser, accts: Accounts, outbox) -> None:
    token = _requested(open_app, browser, outbox)
    response = confirm(visitor(browser, open_app), token, password="short")
    assert response.status_code == 400
    assert count(accts, "users") == 0 and count(accts, "pending_signups", "used_at IS NULL") == 1


def test_confirm_timed_out_keeps_nothing(
    open_app: FastAPI, browser: Browser, accts: Accounts, outbox
) -> None:
    token = _requested(open_app, browser, outbox)
    c = visitor(browser, open_app)
    stale = stale_form_token(
        c, c.get(f"/signup/confirm/{token}").text, f"signup:{_hex(token)}", "token_too_old"
    )
    data = {"form_token": stale, "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD}
    response = c.post(f"/signup/confirm/{token}", data=data)
    assert response.status_code == 403 and MSG_TIMED_OUT in response.text
    assert NEW_PASSWORD not in response.text
    assert count(accts, "users") == 0


@pytest.mark.parametrize("bad", ["missing", "forged", "signup_form", "other_link"])
def test_confirm_needs_its_own_form_token(
    open_app: FastAPI, browser: Browser, accts: Accounts, outbox, bad: str
) -> None:
    """Refused (403, plain text, nothing made) unless the token was signed for this link."""
    token = _requested(open_app, browser, outbox)
    other_link = _requested(open_app, browser, outbox, email="other@example.invalid")
    c = visitor(browser, open_app)
    page = form_token(c.get(f"/signup/confirm/{token}").text)
    submitted = {
        "missing": None,
        "forged": page[:-2] + ("AA" if not page.endswith("AA") else "BB"),
        "signup_form": form_token(c.get("/signup").text),  # another form's genuine token
        "other_link": form_token(c.get(f"/signup/confirm/{other_link}").text),
    }[bad]
    data = {"password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD}
    if submitted is not None:
        data["form_token"] = submitted
    response = c.post(f"/signup/confirm/{token}", data=data)
    assert response.status_code == 403 and response.text == MSG_FORBIDDEN
    assert SESSION_COOKIE not in response.cookies
    assert count(accts, "users") == 0 and count(accts, "organizations") == 0


def _hex(token: str) -> str:
    from app.auth.tokens import digest

    return digest(token).hex()


# --- Logs ---------------------------------------------------------------------------------------


def test_nothing_typed_or_secret_is_logged(
    open_app: FastAPI, browser: Browser, outbox, caplog
) -> None:
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.INFO, logger="sqlalchemy.engine")
    token = _requested(open_app, browser, outbox)
    assert confirm(visitor(browser, open_app), token).status_code == 303
    records = [r for r in caplog.records if not r.name.startswith(("httpx", "httpcore"))]
    logged = "\n".join(f"{r.getMessage()} {r.args!s}" for r in records)
    for secret in (EMAIL, ORG, token, NEW_PASSWORD):
        assert secret not in logged


def test_confirm_links_are_redacted_from_the_access_log() -> None:
    token = "b" * 43
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("-", "GET", f"/signup/confirm/{token}?x=1", "1.1", 200), None,
    )  # fmt: skip
    RedactInviteTokens().filter(record)
    assert token not in record.getMessage()
    assert "/signup/confirm/[redacted]" in record.getMessage()


def test_audit_rows_hold_no_typed_text(
    open_app: FastAPI, browser: Browser, accts: Accounts, outbox
) -> None:
    token = _requested(open_app, browser, outbox)
    confirm(visitor(browser, open_app), token)
    dump = str(accts.sql("SELECT * FROM audit_log"))
    assert EMAIL not in dump and ORG not in dump


def test_ip_prefix_is_audited(open_app: FastAPI, browser: Browser, accts: Accounts) -> None:
    sign_up(visitor(browser, open_app, "203.0.113.45"))
    [(prefix,)] = accts.sql("SELECT ip_prefix FROM audit_log WHERE action = 'signup_requested'")
    assert str(prefix) == "203.0.113.0/24"


def test_ip_limit_window_is_one_hour(
    open_app: FastAPI, browser: Browser, accts: Accounts, outbox: FakeMailer
) -> None:
    for i in range(signup.IP_LIMIT + 1):
        sign_up(visitor(browser, open_app), email=f"w{i}@signup.test")
    assert len(outbox.outbox) == signup.IP_LIMIT
    accts.sql("UPDATE audit_log SET created_at = created_at - interval '61 minutes' RETURNING id")
    sign_up(visitor(browser, open_app), email="later@signup.test")
    assert len(outbox.outbox) == signup.IP_LIMIT + 1
