"""What the app's emails say: plain text plus simple HTML.

Rules: no images, no remote resources, no tracking; never activation codes,
confirmation codes or customer data (customer names or emails from uploads). Every
value put into the HTML is escaped. Every email ends with the footer line
``eSIM Sheet · <PUBLIC_BASE_URL>``.

No text a user typed goes into any email, neither the subject nor the body: no
organization or company name, no person's name, no note. An email holds fixed text, our
own labels (a role, a volume band), the link, how long it is valid and the footer, so no
form can be used to send someone an email with chosen words in it. There is deliberately
no parameter for such text (tests/web/test_email.py sends every kind of email with an
organization named "Visit evil.example" and checks that it never appears).
"""

from __future__ import annotations

from html import escape

from app.core.numbers import thousands
from app.mail import Message

SITE_NAME = "eSIM Sheet"

_HTML = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>{title}</title></head>
<body style="margin:0;padding:24px;font-family:Arial,Helvetica,sans-serif;font-size:15px;\
line-height:1.5;color:#1a1a1a;background:#ffffff">
<div style="max-width:560px">
{body}
<hr style="border:none;border-top:1px solid #dddddd;margin:24px 0 12px">
<p style="font-size:13px;color:#666666">{footer}</p>
</div>
</body>
</html>
"""


def _footer(base_url: str) -> str:
    return f"{SITE_NAME} · {base_url}"


def _message(
    to: str, subject: str, base_url: str, paragraphs: list[str | tuple[str, str]]
) -> Message:
    """``paragraphs``: plain strings, or ``(label, url)`` for a link (shown as a button-ish
    link in HTML and as the bare URL on its own line in the text part)."""
    text_parts: list[str] = []
    html_parts: list[str] = []
    for p in paragraphs:
        if isinstance(p, tuple):
            label, url = p
            text_parts.append(url)
            html_parts.append(
                f'<p><a href="{escape(url)}" style="color:#1a4d8f;font-weight:bold">'
                f"{escape(label)}</a></p>\n"
                f'<p style="font-size:13px;color:#666666;word-break:break-all">{escape(url)}</p>'
            )
        else:
            text_parts.append(p)
            html_parts.append(f"<p>{escape(p)}</p>")
    footer = _footer(base_url)
    text = "\n\n".join(text_parts) + f"\n\n-- \n{footer}\n"
    html = _HTML.format(title=escape(subject), body="\n".join(html_parts), footer=escape(footer))
    return Message(to=to, subject=subject, text=text, html=html)


def invite(to: str, *, link: str, role: str, base_url: str) -> Message:
    """An invitation to an organization (approve request, admin invite, team invite).
    It does not name the organization: that name was typed by a user."""
    return _message(
        to,
        f"Your invitation to {SITE_NAME}",
        base_url,
        [
            "Hello,",
            f"You have been invited to join an organization on {SITE_NAME} as "
            f"{'an owner' if role == 'owner' else 'a member'}. "
            "Open the link below to choose your password.",
            ("Set your password", link),
            "The link works once and expires in 48 hours. "
            "If you did not expect this invitation, you can ignore this email.",
        ],
    )


def reset(to: str, *, link: str, hours: int, base_url: str, requested: bool) -> Message:
    """A set-password link: ``requested`` (the person used "Forgot password?") or made by
    an administrator or the organization's owner."""
    why = (
        "Someone (hopefully you) asked to reset the password for this address."
        if requested
        else "An administrator created a link for you to set a new password."
    )
    unit = "hour" if hours == 1 else "hours"
    return _message(
        to,
        f"Reset your {SITE_NAME} password",
        base_url,
        [
            "Hello,",
            f"{why} Open the link below to choose a new password.",
            ("Set a new password", link),
            f"The link works once and expires in {thousands(hours)} {unit}. "
            "Two-factor authentication stays on if you use it. "
            "If you did not ask for this, you can ignore this email: your password stays "
            "the same.",
        ],
    )


def signup(to: str, *, link: str, hours: int, base_url: str) -> Message:
    """The confirmation link of a self sign-up.

    Fixed text, the link and the validity only: nothing the visitor typed on the form
    (not the organization name), so the form cannot be used to send someone else an
    email with chosen words in it. There is deliberately no parameter for such text."""
    unit = "hour" if hours == 1 else "hours"
    return _message(
        to,
        f"Confirm your {SITE_NAME} sign-up",
        base_url,
        [
            "Hello,",
            f"Someone (hopefully you) used this address to sign up for {SITE_NAME}. "
            "Open the link below to confirm it and choose your password.",
            ("Confirm and set your password", link),
            f"The link works once and expires in {thousands(hours)} {unit}. "
            "If you did not sign up, you can ignore this email: no account is created "
            "without the link.",
        ],
    )


def access_request(to: str, *, volume_label: str, review_url: str, base_url: str) -> Message:
    """Tells the platform administrator about a new access request: the volume band (our
    label) and the review link only. The company, contact name, email and note were typed
    by the visitor; the administrator sees them on /admin/requests."""
    return _message(
        to,
        f"New access request on {SITE_NAME}",
        base_url,
        [
            "A new access request is waiting for review.",
            f"Expected monthly volume: {volume_label}",
            ("Review access requests", review_url),
        ],
    )


def test_message(to: str, *, base_url: str) -> Message:
    """scripts/send_test_email.py: checks delivery and spam placement."""
    return _message(
        to,
        f"{SITE_NAME} test email",
        base_url,
        [
            "Hello,",
            f"This is a test email from {SITE_NAME}. If it arrived in your inbox (not "
            "spam), email delivery works.",
            "No action is needed.",
        ],
    )
