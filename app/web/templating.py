"""The shared Jinja2 environment.

Every template gets ``current_user`` and ``csrf_token`` (both ``None`` when not
logged in) and ``pending_requests`` (superadmins only, else 0), set on
``request.state`` by ``app.web.auth.require_user``, and ``page_notice``: the text of
``PAGE_NOTICES[?notice=]`` for a logged-in user, else ``None``; and ``seo``: the head
tags of a public page, else ``None`` (the page is noindex; app/web/seo.py).

Autoescaping is on for every template (Starlette's ``Jinja2Templates`` default,
checked by the tests). Templates never use ``|safe`` and never put user input in
``href``, ``src`` or ``action`` attributes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.core.numbers import thousands
from app.localtime import format_athens
from app.web.assets import static_url
from app.web.seo import page_seo

TEMPLATES_DIR: Path = Path(__file__).parent / "templates"


NOTICE_PARAM = "notice"
STILL_LOGGED_IN = "still-logged-in"
# Notices a redirect can ask for with ``?notice=<key>``, shown at the top of any
# logged-in page. Only these fixed texts: nothing from the URL itself reaches the page.
PAGE_NOTICES: dict[str, str] = {
    STILL_LOGGED_IN: (
        "This page was out of date. You are still logged in — click Log out again to sign out."
    ),
}


def _auth_context(request: Request) -> dict[str, Any]:
    user = getattr(request.state, "user", None)
    key = request.query_params.get(NOTICE_PARAM, "")
    return {
        "current_user": user,
        "csrf_token": getattr(request.state, "csrf_token", None),
        "pending_requests": getattr(request.state, "pending_requests", 0),
        "page_notice": PAGE_NOTICES.get(key) if user is not None else None,
    }


def _utc(value: datetime | None) -> str:
    """``2026-11-16 09:30 UTC``; a dash for none."""
    if value is None:
        return "—"
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


templates = Jinja2Templates(directory=TEMPLATES_DIR, context_processors=[_auth_context, page_seo])
templates.env.filters["utc"] = _utc
templates.env.filters["athens"] = format_athens  # dd/mm/yyyy HH:mm, Greek time
# Every number shown in a page: 10,000 (app/core/numbers.py). Not in attributes.
templates.env.filters["thousands"] = thousands
# Versioned asset URLs (/static/app.css?v=<hash>): changes reach browsers at once.
templates.env.globals["static_url"] = static_url
