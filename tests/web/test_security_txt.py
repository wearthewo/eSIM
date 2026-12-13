"""GET /.well-known/security.txt (RFC 9116): public, plain text, no database, and a
reminder to renew Expires before it passes.

Like tests/web/test_production.py, DATABASE_URL points at a closed port, so a request
that touched the database would fail. All values are synthetic.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from app.settings import load_settings
from app.web.main import (
    HSTS_HEADERS,
    SECURITY_HEADERS,
    SECURITY_TXT_EXPIRES,
    SECURITY_TXT_PATH,
    create_app,
)

RENEW_BEFORE = timedelta(days=60)
BASE_URL = "https://esim.example.invalid"
PROD_ENV = {
    "ENV": "production",
    "DATABASE_URL": "postgresql://esim:synthetic-password@127.0.0.1:1/esim?connect_timeout=2",
    "SECRET_KEY": "s" * 44,
    "FINGERPRINT_KEY": "f" * 44,
    "MFA_KEY": "m" * 44,
    "PUBLIC_BASE_URL": BASE_URL,
    "OPERATOR_NAME": "Synthetic Operator Ltd (test)",
    "CONTACT_EMAIL": "support@example.invalid",
}
EXPECTED = (
    "Contact: mailto:support@esimsheet.com\n"
    "Expires: 2027-12-01T00:00:00Z\n"
    "Preferred-Languages: en, el\n"
    "Canonical: https://app.esimsheet.com/.well-known/security.txt\n"
    "Policy: https://github.com/wearthewo/eSIM/blob/main/SECURITY.md\n"
)


def _get():
    app = create_app(load_settings(PROD_ENV), run_retention=False)
    with TestClient(app, base_url=BASE_URL, follow_redirects=False) as client:
        return client.get(SECURITY_TXT_PATH)


def test_security_txt_is_public_plain_text() -> None:
    response = _get()  # no login, no session cookie, database unreachable
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.text == EXPECTED
    for name, value in (SECURITY_HEADERS | HSTS_HEADERS).items():
        assert response.headers[name] == value


def test_expires_line_matches_the_constant() -> None:
    fields = dict(line.split(": ", 1) for line in _get().text.splitlines())
    expires = datetime.strptime(fields["Expires"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert expires == SECURITY_TXT_EXPIRES


def test_security_txt_expires_in_at_least_60_days() -> None:
    """Fails on purpose when renewal is due: move SECURITY_TXT_EXPIRES in
    app/web/main.py (and EXPECTED above) about a year ahead, at most one year."""
    remaining = SECURITY_TXT_EXPIRES - datetime.now(UTC)
    assert remaining >= RENEW_BEFORE, (
        f"security.txt expires in {remaining.days} days: renew SECURITY_TXT_EXPIRES "
        "in app/web/main.py"
    )
