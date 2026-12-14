"""The public pages' preview tags in a real browser, under the real CSP.

Chromium opens /login, /signup, /privacy and /terms (SIGNUP_MODE=open). The JSON-LD
``<script type="application/ld+json">`` is a data block: the CSP watcher of
tests/e2e/conftest.py must report no violation for it. The block parses as JSON, and the
og:image URL loads as a 1200x630 image. A token page (/signup/confirm/<token>, unknown
here) is noindex. Run with ``pytest -m e2e``. All data is synthetic.
"""

from __future__ import annotations

import json

import pytest

from tests.e2e.conftest import Journey, Server

pytestmark = pytest.mark.e2e

SERVER_ENV = {"SIGNUP_MODE": "open"}
PUBLIC = ("/login", "/signup", "/privacy", "/terms")

HEAD = """() => ({
  ldJson: [...document.querySelectorAll('script[type="application/ld+json"]')]
    .map((s) => s.textContent),
  ogUrl: document.querySelector('meta[property="og:url"]')?.content ?? null,
  ogImage: document.querySelector('meta[property="og:image"]')?.content ?? null,
  canonical: document.querySelector('link[rel="canonical"]')?.href ?? null,
  robots: document.querySelector('meta[name="robots"]')?.content ?? null,
})"""

IMAGE_SIZE = """(url) => new Promise((resolve, reject) => {
  const img = new Image();
  img.onload = () => resolve([img.naturalWidth, img.naturalHeight]);
  img.onerror = () => reject(new Error("og:image did not load"));
  img.src = url;
})"""


def test_public_pages_preview_tags_under_csp(journey: Journey, server: Server) -> None:
    with journey.step("seo: public pages carry preview tags, no CSP violation"):
        visitor = journey.person("visitor")
        for path in PUBLIC:
            visitor.goto(path + "?utm_source=e2e")
            head = visitor.page.evaluate(HEAD)
            assert head["robots"] is None, path
            assert head["ogUrl"] == head["canonical"] == server.base + path, path
            [ld] = head["ldJson"]
            assert json.loads(ld)["@type"] == "SoftwareApplication", path
            assert head["ogImage"] == f"{server.base}/static/og.png"
            assert visitor.page.evaluate(IMAGE_SIZE, head["ogImage"]) == [1200, 630]

    with journey.step("seo: token pages are noindex, without preview tags"):
        with visitor.expect_error("Failed to load resource"):  # the 404 page
            visitor.goto("/signup/confirm/" + "a" * 43)
        head = visitor.page.evaluate(HEAD)
        assert head["robots"] == "noindex, nofollow"
        assert head["ogUrl"] is None and head["canonical"] is None and head["ldJson"] == []
