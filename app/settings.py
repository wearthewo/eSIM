"""Application settings, read from environment variables.

In development, variables missing from the real environment are filled from a
``.env`` file (python-dotenv); real environment variables always win. In
production no ``.env`` is read, and weak secrets stop the app from starting.

Secret values and database URLs are wrapped in ``Secret``: they never appear in
``repr``/``str``, error messages or logs. Read them with ``.reveal()`` only where
they are used (the engine, the HMAC key).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from sqlalchemy.engine import make_url

DOTENV_PATH: Path = Path(__file__).resolve().parents[1] / ".env"  # project root

Env = Literal["development", "production"]
ENVS: tuple[Env, ...] = ("development", "production")

MIN_SECRET_CHARS = 32
DEV_SECRET_PREFIX = "dev-"  # noqa: S105  (a prefix to reject, not a secret)
DRIVER_SCHEME = "postgresql+psycopg://"
_REWRITE_SCHEMES = ("postgresql://", "postgres://")
DEFAULT_PUBLIC_BASE_URL = "http://127.0.0.1:8000"
_MASK = "**********"

# Email (app/mail.py). "none": no email at all, links are only shown on the page.
EmailBackend = Literal["none", "resend"]
EMAIL_BACKENDS: tuple[EmailBackend, ...] = ("none", "resend")
_ADDRESS = r"[^\s@<>\"(),;:]+@[^\s@<>\"(),;:]+\.[^\s@<>\"(),;:.]+"
_ADDRESS_RE = re.compile(_ADDRESS)
# "addr@domain" or "Display Name <addr@domain>" (no quotes, angle brackets or newlines in
# the name).
_SENDER_RE = re.compile(rf"(?:[^<>\"\r\n]+ )?<{_ADDRESS}>|{_ADDRESS}")

# Sign-up (app/auth/signup.py, app/web/signup.py). "approval": accounts only by invitation
# and the "Request access" form (the default). "open": anyone can sign up with an email
# address they confirm through a link; needs email (create_app refuses EMAIL_BACKEND=none).
SignupMode = Literal["approval", "open"]
SIGNUP_MODES: tuple[SignupMode, ...] = ("approval", "open")
DEFAULT_SIGNUP_LINK_HOURS = 24
DEFAULT_SIGNUP_DAILY_CAP = 30  # verification emails per UTC day, in total (Resend: 100/day)
DEFAULT_SIGNUP_ORG_DAILY_ROWS = 1_000  # daily row quota of an organization made by sign-up
MAX_SIGNUP_ORG_DAILY_ROWS = 10_000_000  # = app.auth.management.MAX_DAILY_ROW_QUOTA (tested)

# Performance and limits (see README, "Size and speed"). Defaults are the product values;
# the limits are raised only for local benchmarks (scripts/bench.py).
DEFAULT_GENERATE_SLOTS = 1  # /generate jobs at once per process; 0.5 CPU gains nothing from 2
# How long a /generate request waits for a free slot (queued behind running parts) before
# it gets 503 + Retry-After.
DEFAULT_GENERATE_WAIT_SECONDS = 60
# /validate (parse and check a file) at once per process, and how long a request waits for
# a free slot before it gets 503 + Retry-After. Separate from the /generate slots.
DEFAULT_VALIDATE_SLOTS = 1
DEFAULT_VALIDATE_WAIT_SECONDS = 15
# Owner invites (/team/invite) per UTC day: per organization, and across all of them (each
# sends an email; with SIGNUP_DAILY_CAP=30 this leaves room in Resend's 100 a day for
# password resets). Superadmin invites are never limited.
DEFAULT_INVITE_DAILY_LIMIT = 10
DEFAULT_INVITE_DAILY_CAP_TOTAL = 30
DEFAULT_UPLOAD_CACHE_MB = 100  # checked rows kept between /validate and /generate (0 = off)
DEFAULT_UPLOAD_CACHE_TTL_MINUTES = 30  # after last use
DEFAULT_MAX_ROWS = 10_000  # data rows per upload (app.core.parser.MAX_ROWS)
DEFAULT_MAX_UPLOAD_MB = 5  # data file size (app.web.routes.MAX_UPLOAD_BYTES)
# (name, minimum, maximum) of each integer setting
_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "GENERATE_SLOTS": (1, 16),
    "GENERATE_WAIT_SECONDS": (1, 600),
    "VALIDATE_SLOTS": (1, 16),
    "VALIDATE_WAIT_SECONDS": (1, 600),
    "INVITE_DAILY_LIMIT": (1, 1_000),
    "INVITE_DAILY_CAP_TOTAL": (1, 10_000),
    "UPLOAD_CACHE_MB": (0, 4096),
    "UPLOAD_CACHE_TTL_MINUTES": (1, 24 * 60),
    "MAX_ROWS": (1, 1_000_000),
    "MAX_UPLOAD_MB": (1, 1024),
    "SIGNUP_LINK_HOURS": (1, 7 * 24),
    "SIGNUP_DAILY_CAP": (0, 10_000),
    "SIGNUP_ORG_DAILY_ROWS": (0, MAX_SIGNUP_ORG_DAILY_ROWS),
}


class SettingsError(RuntimeError):
    """Settings are missing or invalid. Messages name variables, never their values."""


class Secret:
    """A string that never shows itself in ``repr``/``str``. Use ``reveal()``."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __len__(self) -> int:
        return len(self._value)

    def __repr__(self) -> str:
        return f"Secret('{_MASK}')"

    def __str__(self) -> str:
        return _MASK

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self) -> int:
        return hash(self._value)

    def __reduce__(self) -> object:
        raise TypeError("Secret values cannot be pickled")


def normalize_database_url(url: str) -> str:
    """Point plain PostgreSQL URLs (as Render gives them) at the psycopg 3 driver.

    ``postgres://`` and ``postgresql://`` become ``postgresql+psycopg://``; any other
    URL (one that already names a driver, or not PostgreSQL) is returned unchanged.
    """
    for scheme in _REWRITE_SCHEMES:
        if url.startswith(scheme):
            return DRIVER_SCHEME + url[len(scheme) :]
    return url


def safe_url(url: Secret | None) -> str | None:
    """The URL with its password replaced by ``***``, for display. ``None`` stays ``None``."""
    if url is None:
        return None
    try:
        return make_url(url.reveal()).render_as_string(hide_password=True)
    except Exception:
        return "<unparseable database URL>"


@dataclass(frozen=True, slots=True)
class Settings:
    env: Env = "development"
    database_url: Secret | None = None
    test_database_url: Secret | None = None
    secret_key: Secret | None = None
    fingerprint_key: Secret | None = None
    # Encrypts TOTP secrets and keys the recovery-code HMACs (app/auth/mfa.py).
    mfa_key: Secret | None = None
    # Where users reach the app; the admin CLI builds invite and reset links from it.
    public_base_url: str = DEFAULT_PUBLIC_BASE_URL
    # ``python -m app.admin bootstrap`` creates this superadmin if none exists (deploys).
    bootstrap_superadmin_email: str | None = None
    generate_slots: int = DEFAULT_GENERATE_SLOTS
    # Whole seconds from the environment; a float so tests can use fractions.
    generate_wait_seconds: float = DEFAULT_GENERATE_WAIT_SECONDS
    validate_slots: int = DEFAULT_VALIDATE_SLOTS
    validate_wait_seconds: float = DEFAULT_VALIDATE_WAIT_SECONDS  # a float, as above
    invite_daily_limit: int = DEFAULT_INVITE_DAILY_LIMIT
    invite_daily_cap_total: int = DEFAULT_INVITE_DAILY_CAP_TOTAL
    upload_cache_mb: int = DEFAULT_UPLOAD_CACHE_MB
    upload_cache_ttl_minutes: int = DEFAULT_UPLOAD_CACHE_TTL_MINUTES
    max_rows: int = DEFAULT_MAX_ROWS
    max_upload_mb: int = DEFAULT_MAX_UPLOAD_MB
    # Email (app/mail.py): with "resend", the API key and the sender are required.
    email_backend: EmailBackend = "none"
    resend_api_key: Secret | None = None
    email_from: str | None = None  # "eSIM Sheet <no-reply@mail.esimsheet.com>"
    email_reply_to: str | None = None  # optional "support@esimsheet.com": replies go there
    admin_notify_email: str | None = None  # new access requests; optional
    # Shown on /privacy and /terms (app/web/legal.py); required in production.
    operator_name: str | None = None  # who runs the service, e.g. a company name
    contact_email: str | None = None  # e.g. "support@esimsheet.com"
    # Self sign-up (app/web/signup.py); "approval" keeps accounts invitation-only.
    signup_mode: SignupMode = "approval"
    signup_link_hours: int = DEFAULT_SIGNUP_LINK_HOURS
    signup_daily_cap: int = DEFAULT_SIGNUP_DAILY_CAP
    signup_org_daily_rows: int = DEFAULT_SIGNUP_ORG_DAILY_ROWS

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @property
    def email_enabled(self) -> bool:
        return self.email_backend != "none"

    @property
    def signup_open(self) -> bool:
        return self.signup_mode == "open"

    @property
    def cookie_secure(self) -> bool:
        """``Secure`` + ``__Host-`` cookies. Off in development, which runs on plain http."""
        return self.is_production

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def safe_database_url(self) -> str | None:
        return safe_url(self.database_url)

    @property
    def safe_test_database_url(self) -> str | None:
        return safe_url(self.test_database_url)


def _optional(environ: Mapping[str, str], name: str) -> str | None:
    value = environ.get(name, "").strip()
    return value or None


def _secret(environ: Mapping[str, str], name: str) -> Secret | None:
    value = _optional(environ, name)
    return Secret(value) if value is not None else None


def _int(environ: Mapping[str, str], name: str, default: int) -> int:
    """An integer setting within ``_INT_BOUNDS``; ``default`` when unset or blank."""
    value = _optional(environ, name)
    if value is None:
        return default
    low, high = _INT_BOUNDS[name]
    if not value.isascii() or not value.isdigit() or not low <= int(value) <= high:
        raise SettingsError(f"{name} must be a whole number from {low} to {high}")
    return int(value)


def _url(environ: Mapping[str, str], name: str) -> Secret | None:
    value = _optional(environ, name)
    return Secret(normalize_database_url(value)) if value is not None else None


def _secret_problem(name: str, value: Secret | None) -> str | None:
    if value is None:
        return f"{name} is missing"
    if len(value) < MIN_SECRET_CHARS:
        return f"{name} is shorter than {MIN_SECRET_CHARS} characters"
    if value.reveal().startswith(DEV_SECRET_PREFIX):
        return f"{name} starts with '{DEV_SECRET_PREFIX}' (a development value)"
    return None


def _base_url_problem(value: str | None, *, production: bool) -> str | None:
    """Production needs an ``https://`` URL; development also accepts ``http://``."""
    if value is None:
        return "PUBLIC_BASE_URL is missing" if production else None
    parts = urlsplit(value)
    schemes = ("https",) if production else ("http", "https")
    if parts.scheme not in schemes or not parts.netloc or parts.query or parts.fragment:
        return f"PUBLIC_BASE_URL must be an {' or '.join(schemes)} URL"
    return None


def _email_problems(settings: Settings) -> list[str]:
    """What is wrong with the email settings (names only, never values)."""
    problems = []
    if settings.email_from is not None and not _SENDER_RE.fullmatch(settings.email_from):
        problems.append('EMAIL_FROM must be "Name <address>" or an address')
    reply_to = settings.email_reply_to
    if reply_to is not None and not _SENDER_RE.fullmatch(reply_to):
        problems.append('EMAIL_REPLY_TO must be "Name <address>" or an address')
    notify = settings.admin_notify_email
    if notify is not None and not _ADDRESS_RE.fullmatch(notify):
        problems.append("ADMIN_NOTIFY_EMAIL must be an email address")
    if settings.email_backend == "resend":
        if settings.resend_api_key is None:
            problems.append("RESEND_API_KEY is missing (EMAIL_BACKEND is resend)")
        if settings.email_from is None:
            problems.append("EMAIL_FROM is missing (EMAIL_BACKEND is resend)")
    return problems


MAX_OPERATOR_NAME_CHARS = 200


def _legal_problems(settings: Settings, *, production: bool) -> list[str]:
    """What is wrong with OPERATOR_NAME and CONTACT_EMAIL (names only, never values).

    A malformed value is refused everywhere; a missing one only in production
    (development shows a placeholder on /privacy and /terms)."""
    problems = []
    name = settings.operator_name
    if name is None:
        if production:
            problems.append("OPERATOR_NAME is missing")
    elif len(name) > MAX_OPERATOR_NAME_CHARS or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        problems.append(
            f"OPERATOR_NAME must be at most {MAX_OPERATOR_NAME_CHARS} characters, "
            "without control characters"
        )
    contact = settings.contact_email
    if contact is None:
        if production:
            problems.append("CONTACT_EMAIL is missing")
    elif not _ADDRESS_RE.fullmatch(contact):
        problems.append("CONTACT_EMAIL must be an email address")
    return problems


def load_settings(environ: Mapping[str, str]) -> Settings:
    """Build ``Settings`` from ``environ``. Raises ``SettingsError`` if they are unusable.

    Pure: reads nothing but ``environ`` (no ``.env``), so tests can pass a dict.
    """
    env = (_optional(environ, "ENV") or "development").lower()
    if env not in ENVS:
        raise SettingsError(f"ENV must be one of {', '.join(ENVS)}")
    production = env == "production"

    base_url = _optional(environ, "PUBLIC_BASE_URL")
    if base_url is not None:
        base_url = base_url.rstrip("/")
    base_url_problem = _base_url_problem(base_url, production=production)
    if base_url_problem is not None and not production:
        raise SettingsError(base_url_problem)
    email_backend = (_optional(environ, "EMAIL_BACKEND") or "none").lower()
    if email_backend not in EMAIL_BACKENDS:
        raise SettingsError(f"EMAIL_BACKEND must be one of {', '.join(EMAIL_BACKENDS)}")
    signup_mode = (_optional(environ, "SIGNUP_MODE") or "approval").lower()
    if signup_mode not in SIGNUP_MODES:
        raise SettingsError(f"SIGNUP_MODE must be one of {', '.join(SIGNUP_MODES)}")

    settings = Settings(
        env=env,  # type: ignore[arg-type]  # checked against ENVS above
        database_url=_url(environ, "DATABASE_URL"),
        test_database_url=_url(environ, "TEST_DATABASE_URL"),
        secret_key=_secret(environ, "SECRET_KEY"),
        fingerprint_key=_secret(environ, "FINGERPRINT_KEY"),
        mfa_key=_secret(environ, "MFA_KEY"),
        public_base_url=base_url or DEFAULT_PUBLIC_BASE_URL,
        bootstrap_superadmin_email=_optional(environ, "BOOTSTRAP_SUPERADMIN_EMAIL"),
        generate_slots=_int(environ, "GENERATE_SLOTS", DEFAULT_GENERATE_SLOTS),
        generate_wait_seconds=_int(environ, "GENERATE_WAIT_SECONDS", DEFAULT_GENERATE_WAIT_SECONDS),
        validate_slots=_int(environ, "VALIDATE_SLOTS", DEFAULT_VALIDATE_SLOTS),
        validate_wait_seconds=_int(environ, "VALIDATE_WAIT_SECONDS", DEFAULT_VALIDATE_WAIT_SECONDS),
        invite_daily_limit=_int(environ, "INVITE_DAILY_LIMIT", DEFAULT_INVITE_DAILY_LIMIT),
        invite_daily_cap_total=_int(
            environ, "INVITE_DAILY_CAP_TOTAL", DEFAULT_INVITE_DAILY_CAP_TOTAL
        ),
        upload_cache_mb=_int(environ, "UPLOAD_CACHE_MB", DEFAULT_UPLOAD_CACHE_MB),
        upload_cache_ttl_minutes=_int(
            environ, "UPLOAD_CACHE_TTL_MINUTES", DEFAULT_UPLOAD_CACHE_TTL_MINUTES
        ),
        max_rows=_int(environ, "MAX_ROWS", DEFAULT_MAX_ROWS),
        max_upload_mb=_int(environ, "MAX_UPLOAD_MB", DEFAULT_MAX_UPLOAD_MB),
        email_backend=email_backend,  # type: ignore[arg-type]  # checked above
        resend_api_key=_secret(environ, "RESEND_API_KEY"),
        email_from=_optional(environ, "EMAIL_FROM"),
        email_reply_to=_optional(environ, "EMAIL_REPLY_TO"),
        admin_notify_email=_optional(environ, "ADMIN_NOTIFY_EMAIL"),
        operator_name=_optional(environ, "OPERATOR_NAME"),
        contact_email=_optional(environ, "CONTACT_EMAIL"),
        signup_mode=signup_mode,  # type: ignore[arg-type]  # checked above
        signup_link_hours=_int(environ, "SIGNUP_LINK_HOURS", DEFAULT_SIGNUP_LINK_HOURS),
        signup_daily_cap=_int(environ, "SIGNUP_DAILY_CAP", DEFAULT_SIGNUP_DAILY_CAP),
        signup_org_daily_rows=_int(environ, "SIGNUP_ORG_DAILY_ROWS", DEFAULT_SIGNUP_ORG_DAILY_ROWS),
    )
    email_problems = _email_problems(settings)
    legal_problems = _legal_problems(settings, production=production)
    if (email_problems or legal_problems) and not production:
        raise SettingsError("; ".join(email_problems + legal_problems))

    if production:
        problems = [
            p
            for p in (
                _secret_problem("SECRET_KEY", settings.secret_key),
                _secret_problem("FINGERPRINT_KEY", settings.fingerprint_key),
                _secret_problem("MFA_KEY", settings.mfa_key),
                "DATABASE_URL is missing" if settings.database_url is None else None,
                base_url_problem,
                *email_problems,
                *legal_problems,
            )
            if p is not None
        ]
        if problems:
            raise SettingsError("Refusing to start in production: " + "; ".join(problems))
    return settings


def check_web_settings(settings: Settings) -> None:
    """Raise ``SettingsError`` unless the web app can run: it needs the database, a
    ``SECRET_KEY``, a ``FINGERPRINT_KEY`` (the duplicate check) and an ``MFA_KEY``
    (two-factor authentication, required for superadmins) in every environment
    (production strength is checked by ``load_settings``)."""
    problems = [
        p
        for p in (
            "DATABASE_URL is missing" if settings.database_url is None else None,
            "SECRET_KEY is missing" if settings.secret_key is None else None,
            "FINGERPRINT_KEY is missing" if settings.fingerprint_key is None else None,
            "MFA_KEY is missing" if settings.mfa_key is None else None,
        )
        if p is not None
    ]
    if problems:
        raise SettingsError("Refusing to start: " + "; ".join(problems))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Settings for this process (cached). Reads ``.env`` unless ``ENV=production``."""
    if os.environ.get("ENV", "").strip().lower() != "production":
        from dotenv import load_dotenv

        load_dotenv(DOTENV_PATH, override=False)
    return load_settings(os.environ)
