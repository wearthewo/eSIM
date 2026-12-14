"""Versioned static URLs and their Cache-Control (app/web/assets.py).

No database needed: DATABASE_URL points at a closed port and only /privacy and /static
are fetched.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.settings import load_settings
from app.web.assets import (
    CACHE_IMMUTABLE,
    CACHE_REVALIDATE,
    STATIC_DIR,
    asset_version,
    static_url,
)
from app.web.main import CONTENT_SECURITY_POLICY, create_app

UNREACHABLE_DB = "postgresql://esim:synthetic-password@127.0.0.1:1/esim?connect_timeout=2"
DEV_ENV = {
    "DATABASE_URL": UNREACHABLE_DB,
    "SECRET_KEY": "s" * 44,
    "FINGERPRINT_KEY": "f" * 44,
    "MFA_KEY": "m" * 44,
}
VERSIONED = ("app.css", "app.js", "htmx.min.js", "favicon.svg")


@pytest.fixture(scope="module")
def c() -> Iterator[TestClient]:
    app = create_app(load_settings(DEV_ENV), run_retention=False, mailer=None)
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("name", VERSIONED)
def test_version_is_the_start_of_the_sha256(name: str) -> None:
    digest = hashlib.sha256((STATIC_DIR / name).read_bytes()).hexdigest()
    assert asset_version(name) == digest[:12]
    assert static_url(name) == f"/static/{name}?v={digest[:12]}"


def test_missing_file_has_no_url() -> None:
    with pytest.raises(FileNotFoundError):
        static_url("no-such-file.css")


def test_pages_link_the_current_versions(c: TestClient) -> None:
    html = c.get("/privacy").text
    assert f'<link rel="stylesheet" href="{static_url("app.css")}">' in html
    assert f'<script src="{static_url("htmx.min.js")}" defer></script>' in html
    assert f'<script src="{static_url("app.js")}" defer></script>' in html
    assert f'<link rel="icon" href="{static_url("favicon.svg")}"' in html
    # The font keeps the plain URL that app.css's url() uses (one download, not two).
    assert 'href="/static/fonts/InterVariable.woff2"' in html
    assert not re.search(r'"/static/(app\.css|app\.js|htmx\.min\.js)"', html)


@pytest.mark.parametrize("name", VERSIONED)
def test_current_version_is_cached_for_good(c: TestClient, name: str) -> None:
    response = c.get(static_url(name))
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == CACHE_IMMUTABLE
    assert response.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
    assert response.content == (STATIC_DIR / name).read_bytes()


@pytest.mark.parametrize(
    "url",
    [
        "/static/app.css",  # no version
        "/static/app.css?v=000000000000",  # an old version (a page from before a deploy)
        "/static/app.css?v=",
        "/static/fonts/InterVariable.woff2",
        "/static/og.png",
    ],
)
def test_other_urls_are_revalidated(c: TestClient, url: str) -> None:
    response = c.get(url)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == CACHE_REVALIDATE


def test_unchanged_file_answers_304_with_the_same_policy(c: TestClient) -> None:
    first = c.get("/static/app.css")
    again = c.get("/static/app.css", headers={"If-None-Match": first.headers["ETag"]})
    assert again.status_code == 304
    assert again.headers["Cache-Control"] == CACHE_REVALIDATE
    versioned = c.get(static_url("app.css"), headers={"If-None-Match": first.headers["ETag"]})
    assert versioned.status_code == 304
    assert versioned.headers["Cache-Control"] == CACHE_IMMUTABLE


@pytest.mark.parametrize(
    "url", ["/static/nope.css?v=abc", "/static/../main.py", "/static/%2e%2e/main.py"]
)
def test_missing_or_outside_files_are_404(c: TestClient, url: str) -> None:
    response = c.get(url)
    assert response.status_code == 404
    assert (
        "Cache-Control" not in response.headers
        or "immutable" not in response.headers["Cache-Control"]
    )
