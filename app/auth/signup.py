"""Self sign-up (``SIGNUP_MODE=open``): pending sign-ups and their confirmation.

Every function takes an open SQLAlchemy ``Session`` and leaves committing to the
caller; ``now`` is timezone-aware UTC.

Rules:

- ``request_signup`` never tells the caller why no link was made, so the web page can
  answer every submission the same way (no account enumeration). Checks, in order:
  at most ``IP_LIMIT`` requests per IP prefix per ``IP_WINDOW`` (every valid request
  counts, from the ``signup_requested`` audit rows), no account with the email yet
  (invited users without a password included), at most ``MAX_PER_EMAIL`` links per
  address and at most ``daily_cap`` links in total per UTC day (counted from the
  ``pending_signups`` rows). All of it runs under one transaction-scoped advisory lock,
  so the counts are exact.
- A new link for an address makes its earlier unused links stop working.
- Only the SHA-256 of the random link token is stored (like invites); no password, no
  account, no IP address.
- ``complete_signup`` creates the organization (always a new one, even if another has
  the same name) and its owner, and uses the link, in the caller's transaction.
- Audit rows hold IDs and the IP prefix only, never the email or the organization name.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.auth import accounts
from app.auth.accounts import IpPrefix
from app.auth.tokens import digest, is_token_shaped, new_token
from app.db.models import AuditLog, AuditOutcome, Organization, PendingSignup, Role, User

IP_LIMIT = 3  # sign-up requests per IP prefix per IP_WINDOW (as "Request access")
IP_WINDOW = dt.timedelta(hours=1)
MAX_PER_EMAIL = 3  # verification emails per address per UTC day

# pg_advisory_xact_lock(class, key) class (app/auth/access.py uses 0x65530001,
# app/batches.py 0x65530003, app/auth/accounts.py 0x65530004 and 0x65530005).
_LOCK_CLASS = 0x6553_0006

# audit_log.action values
SIGNUP_REQUESTED = "signup_requested"
SIGNUP_CAP_REACHED = "signup_cap_reached"
SIGNUP_COMPLETED = "signup_completed"


@dataclass(frozen=True, slots=True)
class SignupGrant:
    """A confirmation link to email. ``email`` is the normalized address."""

    token: str = field(repr=False)
    email: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class PendingTarget:
    """What a usable link would create."""

    email: str
    organization_name: str


def utc_midnight(now: dt.datetime) -> dt.datetime:
    return dt.datetime.combine(now.astimezone(dt.UTC).date(), dt.time(), tzinfo=dt.UTC)


def _ip_requests(db: Session, ip: IpPrefix | None, now: dt.datetime) -> int:
    same_prefix = AuditLog.ip_prefix == ip if ip is not None else AuditLog.ip_prefix.is_(None)
    query = select(func.count(AuditLog.id)).where(
        AuditLog.action == SIGNUP_REQUESTED, AuditLog.created_at > now - IP_WINDOW, same_prefix
    )
    return db.scalar(query) or 0


def _links_today(db: Session, now: dt.datetime, *conditions) -> int:
    query = select(func.count(PendingSignup.id)).where(
        PendingSignup.created_at >= utc_midnight(now), *conditions
    )
    return db.scalar(query) or 0


def request_signup(
    db: Session,
    email: str,
    organization_name: str,
    *,
    ip: IpPrefix | None,
    now: dt.datetime,
    link_hours: int,
    daily_cap: int,
) -> SignupGrant | None:
    """A confirmation link for ``email`` (already normalized), or ``None``.

    The caller answers every request the same way and emails the link only after the
    commit. See the module docstring for the checks."""
    db.execute(select(func.pg_advisory_xact_lock(_LOCK_CLASS, 0)))
    audit = {"now": now, "ip": ip}
    refused = (
        _ip_requests(db, ip, now) >= IP_LIMIT
        or accounts.user_by_email(db, email) is not None
        or _links_today(db, now, func.lower(PendingSignup.email) == email) >= MAX_PER_EMAIL
    )
    if not refused and _links_today(db, now) >= daily_cap:
        accounts.audit(db, SIGNUP_CAP_REACHED, AuditOutcome.FAILURE, **audit)
        refused = True
    if refused:
        accounts.audit(db, SIGNUP_REQUESTED, AuditOutcome.FAILURE, **audit)
        return None
    db.execute(
        update(PendingSignup)
        .where(func.lower(PendingSignup.email) == email, PendingSignup.used_at.is_(None))
        .values(used_at=now)
    )
    token = new_token()
    db.add(
        PendingSignup(
            token_hash=digest(token),
            email=email,
            organization_name=organization_name,
            expires_at=now + dt.timedelta(hours=link_hours),
            created_at=now,
        )
    )
    accounts.audit(db, SIGNUP_REQUESTED, AuditOutcome.SUCCESS, **audit)
    return SignupGrant(token, email)


def _usable(db: Session, token: str, now: dt.datetime, *, lock: bool) -> PendingSignup | None:
    if not is_token_shaped(token):
        return None
    query = select(PendingSignup).where(
        PendingSignup.token_hash == digest(token),
        PendingSignup.used_at.is_(None),
        PendingSignup.expires_at > now,
    )
    row = db.scalars(query.with_for_update() if lock else query).first()
    if row is None or accounts.user_by_email(db, row.email) is not None:
        return None
    return row


def find_signup(db: Session, token: str, *, now: dt.datetime) -> PendingTarget | None:
    """What an unused, unexpired link would create, if no account has its email yet."""
    row = _usable(db, token, now, lock=False)
    return None if row is None else PendingTarget(row.email, row.organization_name)


def complete_signup(
    db: Session,
    token: str,
    password_hash: str,
    *,
    ip: IpPrefix | None,
    now: dt.datetime,
    org_daily_rows: int,
) -> int | None:
    """Use the link once: a new organization (daily quota ``org_daily_rows``), its owner
    with this password, the link marked used, audit rows. Returns the new user's id, or
    ``None`` if the link is invalid, used, expired or its email has an account already.

    Two confirmations racing for one email: the second fails on the unique email index
    (``IntegrityError``); the caller rolls back and answers as for an invalid link."""
    row = _usable(db, token, now, lock=True)
    if row is None:
        return None
    org = Organization(name=row.organization_name, daily_row_quota=org_daily_rows)
    db.add(org)
    db.flush()
    user = User(
        email=row.email,
        organization_id=org.id,
        role=Role.OWNER,
        password_hash=password_hash,
        last_login_at=now,
    )
    db.add(user)
    db.flush()
    row.used_at = now
    who = {"now": now, "user_id": user.id, "organization_id": org.id, "ip": ip}
    accounts.audit(db, SIGNUP_COMPLETED, AuditOutcome.SUCCESS, target_user_id=user.id, **who)
    accounts.audit(db, accounts.PASSWORD_SET, AuditOutcome.SUCCESS, **who)
    return user.id
