"""Self sign-up (``SIGNUP_MODE=open``): ``/signup`` and ``/signup/confirm/<token>``.

- With ``SIGNUP_MODE=approval`` (the default) every route here answers 404 and nothing
  changes elsewhere. With ``open``, /request-access redirects here and the login page
  links here. ``create_app`` refuses to start in open mode without email: the link is
  only ever sent by email, never shown on a page.
- Same pre-auth CSRF protection as /login: a signed form token tied to the
  SameSite=Strict pre-auth cookie (``form_page`` / ``check_form``); a timed-out form is
  shown again with only the typed email. Honeypot ``website`` as on /request-access.
- Every valid submission gets the same page, whatever happened (link made, address
  that already has an account, IP limit, per-address limit, daily cap, honeypot), and
  sets no cookie. The email is sent in a background task after the response, so the
  response time does not show what happened either. Only plain input mistakes are
  shown. ``app.auth.signup.request_signup`` decides.
- If sending fails, the failure is logged (reason only) and audited ``email_failed``.
  The link is never shown anywhere; the person can try again later.
- The email holds fixed text, the link and its validity only, never what was typed
  (``app.emails.signup``).
- The link shows the set-password page (with the organization name); setting the
  password creates the organization and its owner in one transaction and logs them in.
  A used, expired or unknown link, or an address that has an account by now, gets the
  "Link not valid" page with a way back to /signup.
- Nothing about the submission (address, organization name, link) is logged; the link
  is redacted from the access log (``app.web.auth.RedactInviteTokens``).
"""

from __future__ import annotations

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from starlette.background import BackgroundTask

from app import emails
from app.auth import accounts, signup
from app.auth.accounts import AdminError, IpPrefix
from app.auth.passwords import (
    MAX_PASSWORD_CHARS,
    MIN_PASSWORD_CHARS,
    hash_password,
    password_problem,
)
from app.auth.signup import PendingTarget, SignupGrant
from app.auth.tokens import digest
from app.core.numbers import thousands
from app.db.models import MAX_EMAIL_CHARS, MAX_NAME_CHARS
from app.mail import AuditContext, deliver
from app.settings import Settings
from app.web.auth import (
    MSG_PASSWORDS_DIFFER,
    MSG_TIMED_OUT,
    NO_STORE,
    SESSION_COOKIE,
    FormTimedOut,
    check_form,
    client_ip_prefix,
    cookie_name,
    form_page,
    invalid_link_page,
    logged_in_redirect,
    read_small_form,
    sessions_of,
    typed_email,
    utc_now,
)
from app.web.public import HONEYPOT_FIELD, SIGNUP_PATH, FieldError, single_line
from app.web.templating import templates

SIGNUP_PURPOSE = "signup"
CONFIRM_PREFIX = "/signup/confirm/"
MSG_EMAIL = "Enter a valid work email address."
MSG_ORGANIZATION = f"Enter your organization name (at most {thousands(MAX_NAME_CHARS)} characters)."
MSG_SIGNUP_LINK_INVALID = (
    "This sign-up link is not valid. It may have been used already or have expired."
)

router = APIRouter()


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def _require_open(request: Request) -> None:
    if not _settings(request).signup_open or request.app.state.mailer is None:
        raise HTTPException(status_code=404)


# --- /signup --------------------------------------------------------------------------


def _form(
    request: Request,
    values: dict[str, str],
    *,
    error: str | None = None,
    status_code: int = 200,
    form_token: str | None = None,
) -> HTMLResponse:
    return form_page(
        request,
        "signup.html",
        SIGNUP_PURPOSE,
        {
            "values": values,
            "error": error,
            "max_email_chars": MAX_EMAIL_CHARS,
            "max_name_chars": MAX_NAME_CHARS,
        },
        status_code=status_code,
        form_token=form_token,
    )


def _sent(request: Request) -> HTMLResponse:
    """The one answer to every valid submission (identical bytes whatever happened)."""
    context = {"hours": _settings(request).signup_link_hours}
    return templates.TemplateResponse(request, "signup_sent.html", context, headers=NO_STORE)


def _parse(form: dict[str, str]) -> tuple[str, str]:
    """The normalized email and the organization name. Raises ``FieldError``."""
    try:
        email = accounts.normalize_email(form.get("email", ""))
    except AdminError:
        raise FieldError(MSG_EMAIL) from None
    return email, single_line(form.get("organization_name", ""), MSG_ORGANIZATION)


def _request(
    sessions: sessionmaker[Session],
    settings: Settings,
    email: str,
    organization_name: str,
    ip: IpPrefix | None,
) -> SignupGrant | None:
    with sessions.begin() as db:  # committed before the email is sent
        return signup.request_signup(
            db,
            email,
            organization_name,
            ip=ip,
            now=utc_now(),
            link_hours=settings.signup_link_hours,
            daily_cap=settings.signup_daily_cap,
        )


def _send(app: FastAPI, grant: SignupGrant, ip: IpPrefix | None) -> None:
    """Background task (after the response): email the link. A failure is logged and
    audited by ``deliver``; the link is never shown anywhere else."""
    settings: Settings = app.state.settings
    message = emails.signup(
        grant.email,
        link=f"{settings.public_base_url}{CONFIRM_PREFIX}{grant.token}",
        hours=settings.signup_link_hours,
        base_url=settings.public_base_url,
    )
    deliver(app.state.mailer, message, sessions=app.state.sessionmaker, audit=AuditContext(ip=ip))


@router.get(SIGNUP_PATH, response_class=HTMLResponse)
async def signup_form(request: Request) -> HTMLResponse:
    _require_open(request)
    return _form(request, {})


@router.post(SIGNUP_PATH, response_model=None)
async def signup_submit(request: Request) -> Response:
    _require_open(request)
    form = await read_small_form(request)
    try:
        form_token = check_form(request, SIGNUP_PURPOSE, form)
    except FormTimedOut:  # refused; the same form again with a fresh token
        # Only the email, as on /login: the post may come from another site (the pre-auth
        # cookie is SameSite=Strict), which must not place its own text on our page.
        return _form(request, {"email": typed_email(form)}, error=MSG_TIMED_OUT, status_code=403)
    if form.get(HONEYPOT_FIELD, ""):
        return _sent(request)
    try:
        email, organization_name = _parse(form)
    except FieldError as exc:
        values = {
            "email": typed_email(form),
            "organization_name": form.get("organization_name", "")[:MAX_NAME_CHARS],
        }
        return _form(request, values, error=str(exc), status_code=400, form_token=form_token)
    ip = client_ip_prefix(request)
    grant = await run_in_threadpool(
        _request, sessions_of(request), _settings(request), email, organization_name, ip
    )
    response = _sent(request)
    if grant is not None:
        response.background = BackgroundTask(_send, request.app, grant, ip)
    return response


# --- /signup/confirm/<token> -------------------------------------------------------------


def _purpose(token: str) -> str:
    return "signup:" + digest(token).hex()


def _invalid(request: Request) -> HTMLResponse:
    return invalid_link_page(
        request, MSG_SIGNUP_LINK_INVALID, action_href=SIGNUP_PATH, action_label="Sign up again"
    )


def _password_page(
    request: Request,
    token: str,
    target: PendingTarget,
    *,
    error: str | None = None,
    status_code: int = 200,
    form_token: str | None = None,
) -> HTMLResponse:
    return form_page(
        request,
        "set_password.html",
        _purpose(token),
        {
            "action": f"{CONFIRM_PREFIX}{token}",
            "email": target.email,
            "organization_name": target.organization_name,
            "is_invite": True,
            "error": error,
            "min_chars": MIN_PASSWORD_CHARS,
            "max_chars": MAX_PASSWORD_CHARS,
        },
        status_code=status_code,
        form_token=form_token,
    )


def _find(sessions: sessionmaker[Session], token: str) -> PendingTarget | None:
    with sessions.begin() as db:
        return signup.find_signup(db, token, now=utc_now())


def _complete(
    sessions: sessionmaker[Session],
    token: str,
    password_hash: str,
    old_token: str | None,
    ip: IpPrefix | None,
    org_daily_rows: int,
) -> str | None:
    """Create the organization and owner, use the link, start a session: the session
    token, or ``None`` if the link is no longer usable (all or nothing)."""
    try:
        with sessions.begin() as db:
            now = utc_now()
            user_id = signup.complete_signup(
                db, token, password_hash, ip=ip, now=now, org_daily_rows=org_daily_rows
            )
            if user_id is None:
                return None
            accounts.delete_session(db, old_token)
            return accounts.create_session(db, user_id, now=now)
    except IntegrityError:  # another confirmation made the account first
        return None


@router.get(CONFIRM_PREFIX + "{token}", response_class=HTMLResponse)
async def confirm_form(request: Request, token: str) -> HTMLResponse:
    _require_open(request)
    target = await run_in_threadpool(_find, sessions_of(request), token)
    if target is None:
        return _invalid(request)
    return _password_page(request, token, target)


@router.post(CONFIRM_PREFIX + "{token}", response_model=None)
async def confirm(request: Request, token: str) -> Response:
    _require_open(request)
    form = await read_small_form(request)
    form_token: str | None = None
    try:
        form_token = check_form(request, _purpose(token), form)
    except FormTimedOut:  # refused; shown again below if the link is still usable
        pass
    target = await run_in_threadpool(_find, sessions_of(request), token)
    if target is None:
        return _invalid(request)
    if form_token is None:  # the account's email is on the page; the passwords are not kept
        return _password_page(request, token, target, error=MSG_TIMED_OUT, status_code=403)

    password = form.get("password", "")
    error = (
        MSG_PASSWORDS_DIFFER
        if password != form.get("password_confirm", "")
        else password_problem(password, target.email)
    )
    if error is not None:
        return _password_page(
            request, token, target, error=error, status_code=400, form_token=form_token
        )

    password_hash = await run_in_threadpool(hash_password, password)
    settings = _settings(request)
    session_token = await run_in_threadpool(
        _complete,
        sessions_of(request),
        token,
        password_hash,
        request.cookies.get(cookie_name(settings, SESSION_COOKIE)),
        client_ip_prefix(request),
        settings.signup_org_daily_rows,
    )
    if session_token is None:
        return _invalid(request)
    return logged_in_redirect(request, session_token)
