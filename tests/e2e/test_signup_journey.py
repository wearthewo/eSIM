"""Self sign-up in a real browser (SIGNUP_MODE=open), then the sample file.

A visitor signs up, confirms through the emailed link (read from the ``FakeMailer``
outbox: open mode never shows the link on a page), lands on the upload page, checks
the sample file, generates it, and sees the duplicate check flag it on a second upload.
Run with ``pytest -m e2e``; see tests/e2e/conftest.py. All data is synthetic.
"""

from __future__ import annotations

import pytest

from app.core import sheets
from tests.e2e.conftest import Journey, Server, link_in
from tests.e2e.test_journey import assert_consent, assert_zip, generate, set_password

pytestmark = pytest.mark.e2e

# Read by the ``server`` fixture: this module's server has sign-up open. Email is the
# FakeMailer the fixture always uses.
SERVER_ENV = {"SIGNUP_MODE": "open"}

FOUNDER_EMAIL = "founder@e2e-signup.test"
FOUNDER_ORG = "E2E Signup Travel (synthetic)"
FOUNDER_PASSWORD = "e2e founder passphrase one"  # synthetic
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def upload_xlsx(p, name: str, data: bytes) -> str:
    """Choose an XLSX (in memory), wait for the new check result; its status text."""
    p.page.evaluate(
        "document.querySelector('#results > .results')?.setAttribute('data-e2e-old', '')"
    )
    p.page.set_input_files("#file", files=[{"name": name, "mimeType": XLSX, "buffer": data}])
    p.page.wait_for_selector("#results > .results:not([data-e2e-old])", timeout=60_000)
    return p.page.locator("#results .results-status, #results p.error").first.inner_text().strip()


def test_signup_journey(journey: Journey, server: Server) -> None:
    assert server.settings.signup_open

    with journey.step("01 visitor: sign up, confirm by email, land on the upload page"):
        founder = journey.person("founder")
        founder.goto("/request-access")  # open mode: people sign up themselves
        founder.page.wait_for_url(f"{founder.base}/signup")
        founder.goto("/login")
        founder.page.click("a:has-text('Sign up')")
        founder.page.wait_for_url(f"{founder.base}/signup")
        assert_consent(founder)
        founder.page.fill("#email", FOUNDER_EMAIL)
        founder.page.fill("#organization_name", FOUNDER_ORG)
        journey.shot(founder, "signup")
        founder.page.click("form.auth-form button[type=submit]")
        founder.page.wait_for_selector("text=Check your email to finish signing up.")
        assert "/signup/confirm/" not in founder.page.content()  # never on the page
        journey.shot(founder, "signup-sent")

        message = server.mail(FOUNDER_EMAIL, "Confirm your eSIM Sheet sign-up")
        assert FOUNDER_ORG not in message.subject + message.text + message.html
        founder.goto(link_in(message, "/signup/confirm/"))
        assert FOUNDER_ORG in founder.page.content()  # the confirm page may show it
        assert_consent(founder)
        journey.shot(founder, "confirm")
        set_password(founder, FOUNDER_PASSWORD)
        founder.page.wait_for_url(f"{founder.base}/")
        assert founder.page.locator("#file").count() == 1
        usage = founder.page.inner_text(".today-usage")
        assert f"/ {server.settings.signup_org_daily_rows:,} rows" in usage
        journey.shot(founder, "upload-page")

    with journey.step("02 founder: sample file, generate, duplicate check"):
        link = founder.page.locator("a[href='/sample.xlsx']")
        assert link.inner_text().strip() == "Download a sample file (30 fake eSIMs)"
        sample = founder.page.request.get(f"{founder.base}/sample.xlsx").body()  # in memory
        assert sample == sheets.build_sample()

        founder.page.fill("#company_name", "E2E Signup Travel")
        assert upload_xlsx(founder, "esim_sample_30.xlsx", sample) == "All rows passed the check"
        assert "30 rows read: 0 errors, 0 warnings." in founder.page.inner_text("#results")
        names = generate(founder, lambda: founder.page.click("#download"))
        assert_zip(names, 30, mailmerge=True)
        founder.page.wait_for_selector("#generating:has-text('Done')")
        journey.shot(founder, "sample-generated")

        assert upload_xlsx(founder, "esim_sample_30.xlsx", sample) == "Some rows have errors"
        journey.shot(founder, "sample-duplicates")
