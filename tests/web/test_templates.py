"""The page templates keep the strict CSP: no inline code, assets only from /static.

The only exceptions are the two head elements base.html adds on the public pages
(app/web/seo.py), checked and allowed by ``strip_seo_head`` and nowhere else: one
``<link rel="canonical">`` with an absolute URL without query or fragment, and one
``<script type="application/ld+json">`` data block (JSON, never executed, so the CSP's
``script-src 'self'`` does not apply to it).

- Static checks read every template and app.css (no database needed).
- Rendered checks fetch every page as the user who can see it (need TEST_DATABASE_URL).
- The colour tokens in app.css meet WCAG AA in the light and the dark scheme.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.models import AccessRequest, Role, VolumeBand
from app.web.main import CONTENT_SECURITY_POLICY, STATIC_DIR
from app.web.templating import TEMPLATES_DIR
from tests.web.conftest import Accounts, LoggedIn

TEMPLATES = sorted(TEMPLATES_DIR.glob("*.html"))
JINJA_COMMENT = re.compile(r"\{#.*?#\}", re.S)
INLINE_SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)", re.I)
STYLE_ATTR = re.compile(r"\sstyle\s*=", re.I)
EVENT_HANDLER = re.compile(r"\son[a-z]+\s*=", re.I)
# src/href of the tags that load something: stylesheets, icons, preloads, scripts, images.
ASSET_REF = re.compile(
    r"<(?:link|script|img|source|iframe|embed|object)\b"
    r'[^>]*?\b(?:src|href|data)="([^"]*)"',
    re.I,
)
ANY_URL_ATTR = re.compile(r'\b(?:src|href|action|formaction|poster|srcset)="([^"]*)"', re.I)
STATIC_URL_CALL = re.compile(r"\{\{ static_url\('([^']+)'\) \}\}")
CSS_URL = re.compile(r"url\(\s*['\"]?([^'\")]+)")
# The only off-site URL a page may contain: the footer credit, a plain link (never loaded).
EXTERNAL_LINKS = frozenset({"https://github.com/wearthewo"})
EXTERNAL_ANCHOR = '<a href="{url}" rel="noopener noreferrer">'
# The SEO head elements of base.html (app/web/seo.py); only base.html may contain them.
JSON_LD_OPEN = '<script type="application/ld+json">'
JSON_LD_BLOCK = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)
CANONICAL = re.compile(r'<link rel="canonical" href="([^"]*)">')
CANONICAL_SOURCE = "{{ seo.url }}"  # the href in the template source
JSON_LD_SOURCE = "{{ seo.json_ld | tojson }}"


def strip_seo_head(html: str, where: str) -> str:
    """``html`` without the canonical link and the JSON-LD block, after checking them:
    at most one of each; the canonical URL is absolute without query or fragment, the
    JSON-LD body is JSON with no ``<`` (so it cannot close its tag)."""
    links = CANONICAL.findall(html)
    assert len(links) <= 1, f"{where}: {len(links)} canonical links"
    assert html.count('rel="canonical"') == len(links), f"{where}: unexpected canonical link"
    for url in links:
        if url != CANONICAL_SOURCE:
            parts = urlsplit(url)
            assert parts.scheme in ("http", "https") and parts.netloc, f"{where}: {url!r}"
            assert "?" not in url and "#" not in url, f"{where}: {url!r}"
    blocks = JSON_LD_BLOCK.findall(html)
    assert len(blocks) <= 1, f"{where}: {len(blocks)} JSON-LD blocks"
    assert html.count(JSON_LD_OPEN) == len(blocks), f"{where}: unclosed JSON-LD block"
    for body in blocks:
        assert "<" not in body, f"{where}: '<' in JSON-LD"
        if body != JSON_LD_SOURCE:
            assert isinstance(json.loads(body), dict), where
    return JSON_LD_BLOCK.sub("", CANONICAL.sub("", html))


def _source(path: Path) -> str:
    """The template without Jinja comments (they may mention <style> or <img>)."""
    return JINJA_COMMENT.sub("", path.read_text(encoding="utf-8"))


def _assert_no_inline_code(html: str, where: str) -> None:
    html = strip_seo_head(html, where)
    assert "<style" not in html.lower(), f"<style> element in {where}"
    assert not STYLE_ATTR.search(html), f"style= attribute in {where}"
    assert not INLINE_SCRIPT.search(html), f"inline <script> in {where}"
    assert not EVENT_HANDLER.search(html), f"inline event handler in {where}"
    assert "hx-on" not in html, f"hx-on in {where}"


def _assert_local_urls(html: str, where: str) -> None:
    html = strip_seo_head(html, where)
    for ref in ASSET_REF.findall(html):
        assert ref.startswith("/static/"), f"{where} loads {ref!r} from outside /static"
    for url in EXTERNAL_LINKS:
        assert html.count(url) == html.count(EXTERNAL_ANCHOR.format(url=url)), (
            f"{where}: {url} must only appear as {EXTERNAL_ANCHOR.format(url=url)}"
        )
    for url in ANY_URL_ATTR.findall(html):
        if url in EXTERNAL_LINKS:
            continue
        lowered = url.strip().lower()
        assert not lowered.startswith(("http:", "https:", "//", "javascript:", "data:")), (
            f"{where} links to {url!r}"
        )


# --- Static: the template sources ---------------------------------------------------------


def test_templates_found() -> None:
    assert len(TEMPLATES) >= 10


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_template_has_no_inline_code(path: Path) -> None:
    _assert_no_inline_code(_source(path), path.name)


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_template_links_only_to_static_assets(path: Path) -> None:
    source = strip_seo_head(_source(path), path.name)
    source = STATIC_URL_CALL.sub(r"/static/\1", source)  # {{ static_url('x') }} -> /static/x
    _assert_local_urls(source, path.name)
    for url in EXTERNAL_LINKS:
        source = source.replace(EXTERNAL_ANCHOR.format(url=url), "")
    assert "http://" not in source and "https://" not in source, path.name


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_template_static_references_exist(path: Path) -> None:
    source = _source(path)
    for ref in re.findall(r'"/static/([^"{]+)"', source):
        assert (STATIC_DIR / ref).is_file(), f"{path.name}: /static/{ref} does not exist"
    for ref in re.findall(r"static_url\('([^']+)'\)", source):
        assert (STATIC_DIR / ref).is_file(), f"{path.name}: static_url({ref!r}) does not exist"


def test_base_template_links_versioned_assets() -> None:
    """The stylesheet and scripts carry ?v=<hash> (app/web/assets.py), so a change
    reaches browsers without a hard refresh."""
    base = _source(TEMPLATES_DIR / "base.html")
    for name in ("app.css", "htmx.min.js", "app.js", "favicon.svg"):
        assert f"{{{{ static_url('{name}') }}}}" in base, name
        assert f'"/static/{name}"' not in base, name


AUTH_PAGES = ["login.html", "signup.html", "forgot_password.html", "login_2fa.html"]
AUTH_PAGES += ["request_access.html"]


@pytest.mark.parametrize("name", AUTH_PAGES)
def test_auth_secondary_links_are_inside_the_card(name: str) -> None:
    """The secondary links are the card's last block, behind its divider."""
    source = _source(TEMPLATES_DIR / name)
    card = source.index('<div class="card auth-card')
    links = source.index('<div class="auth-links">')
    assert card < links
    tail = source[links:]
    # Only the foot's own </div> and the card's </div> follow it: it is the card's last block.
    assert tail.count("<div") == 1 and tail.count("</div>") == 2, name
    assert re.search(r"</div>\s*</div>\s*\{% endblock %\}\s*$", tail), name


def test_forgot_password_link_is_centred_under_the_button() -> None:
    source = _source(TEMPLATES_DIR / "login.html")
    link = '<p class="auth-alt"><a href="/forgot-password">Forgot password?</a></p>'
    assert source.index("</form>") < source.index(link) < source.index('class="auth-links"')


def test_only_base_template_has_the_seo_head() -> None:
    """The canonical link and the JSON-LD block come from base.html (once), nowhere else."""
    for path in TEMPLATES:
        source = _source(path)
        expected = 1 if path.name == "base.html" else 0
        assert source.count(JSON_LD_OPEN) == expected, path.name
        assert source.count('rel="canonical"') == expected, path.name
    base = _source(TEMPLATES_DIR / "base.html")
    assert f"{JSON_LD_OPEN}{JSON_LD_SOURCE}</script>" in base
    assert f'<link rel="canonical" href="{CANONICAL_SOURCE}">' in base


def test_stylesheet_loads_only_static_files() -> None:
    css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")
    assert "@import" not in css
    assert "http://" not in css and "https://" not in css
    urls = CSS_URL.findall(css)
    assert urls, "the bundled font should be referenced"
    for url in urls:
        assert url.startswith("/static/"), url
        assert (STATIC_DIR / url.removeprefix("/static/")).is_file(), url


def test_bundled_font_and_licence() -> None:
    font = STATIC_DIR / "fonts" / "InterVariable.woff2"
    assert font.read_bytes()[:4] == b"wOF2"
    assert "SIL Open Font License" in (STATIC_DIR / "fonts" / "OFL.txt").read_text("utf-8")


def test_csp_allows_only_own_fonts() -> None:
    assert "font-src 'self'" in CONTENT_SECURITY_POLICY
    assert "default-src 'none'" in CONTENT_SECURITY_POLICY
    assert "unsafe-inline" not in CONTENT_SECURITY_POLICY


# --- Contrast: the colour tokens in app.css -------------------------------------------------

# (foreground, background, minimum ratio): text 4.5:1, UI components and focus 3:1.
CONTRAST_PAIRS = [
    ("text", "bg", 4.5),
    ("text", "surface", 4.5),
    ("text-muted", "surface", 4.5),
    ("text-muted", "surface-2", 4.5),
    ("text-muted", "bg", 4.5),
    ("primary", "surface", 4.5),  # links
    ("primary", "bg", 4.5),
    ("on-primary-soft", "primary-soft", 4.5),  # current nav item, info alert, badge
    ("btn-primary-fg", "btn-primary-bg", 4.5),
    ("btn-primary-fg", "btn-primary-hover", 4.5),
    ("btn-primary-fg", "btn-primary-active", 4.5),
    ("btn-secondary-fg", "btn-secondary-bg", 4.5),
    ("btn-secondary-fg", "btn-secondary-hover", 4.5),
    ("btn-secondary-fg", "bg", 4.5),  # ghost buttons (transparent) on the page
    ("btn-secondary-fg", "surface", 4.5),  # ghost buttons on a card or the top bar
    ("btn-danger-fg", "surface", 4.5),
    ("btn-danger-hover-fg", "btn-danger-hover-bg", 4.5),
    ("btn-disabled-fg", "btn-disabled-bg", 4.5),
    ("success", "success-soft", 4.5),
    ("warning", "warning-soft", 4.5),
    ("error", "error-soft", 4.5),
    ("success", "surface", 4.5),
    ("warning", "surface", 4.5),
    ("error", "surface", 4.5),
    ("focus", "surface", 3.0),
    ("focus", "bg", 3.0),
    ("border-strong", "surface", 3.0),  # input borders
]


def _tokens(block: str) -> dict[str, str]:
    return dict(re.findall(r"--([a-z0-9-]+):\s*(#[0-9A-Fa-f]{6})\s*;", block))


def _schemes() -> dict[str, dict[str, str]]:
    css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")
    light = re.search(r"^:root\s*\{(.*?)^\}", css, re.S | re.M)
    dark = re.search(r"@media \(prefers-color-scheme: dark\)\s*\{\s*:root\s*\{(.*?)\}", css, re.S)
    assert light and dark
    light_tokens = _tokens(light.group(1))
    return {"light": light_tokens, "dark": light_tokens | _tokens(dark.group(1))}


def _luminance(hex_colour: str) -> float:
    def channel(value: int) -> float:
        c = value / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (int(hex_colour[i : i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(a: str, b: str) -> float:
    high, low = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def test_contrast_helper() -> None:
    assert round(contrast("#000000", "#FFFFFF"), 1) == 21.0


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_colour_tokens_meet_wcag_aa(scheme: str) -> None:
    tokens = _schemes()[scheme]
    failures = [
        f"{fg} on {bg}: {contrast(tokens[fg], tokens[bg]):.2f} < {minimum}"
        for fg, bg, minimum in CONTRAST_PAIRS
        if contrast(tokens[fg], tokens[bg]) < minimum
    ]
    assert not failures, failures


# --- Rendered: every page as the user who can open it -----------------------------------------


def _assert_page_is_clean(c: TestClient, url: str, expected_status: int = 200) -> None:
    response = c.get(url)
    assert response.status_code == expected_status, url
    assert "font-src 'self'" in response.headers["content-security-policy"]
    _assert_no_inline_code(response.text, url)
    _assert_local_urls(response.text, url)
    html = strip_seo_head(response.text, url)
    assert html.count("<script") == html.count('<script src="/static/'), url
    for ref in sorted(set(ASSET_REF.findall(html))):
        assert c.get(ref).status_code == 200, f"{url}: {ref}"


@pytest.mark.parametrize(
    ("url", "status"),
    [
        ("/login", 200),
        ("/request-access", 200),
        ("/privacy", 200),
        ("/terms", 200),
        ("/invite/" + "x" * 43, 404),
    ],
)
def test_public_pages_are_clean(anon: TestClient, url: str, status: int) -> None:
    _assert_page_is_clean(anon, url, status)


@pytest.mark.parametrize("url", ["/", "/team"])
def test_owner_pages_are_clean(client: TestClient, url: str) -> None:
    _assert_page_is_clean(client, url)


def test_admin_pages_are_clean(web_app: FastAPI, accts: Accounts) -> None:
    admin_id = accts.user("admin@org.test", superadmin=True, role=Role.MEMBER)
    org_id = accts.org("Clean Pages Org (test)")
    accts.user("member@org.test", org_id=org_id, role=Role.MEMBER, password_hash=None)

    def _add(db: Session) -> None:
        db.add(
            AccessRequest(
                company_name="Pending Co (test)",
                contact_name="Test Applicant",
                email="applicant@org.test",
                volume_band=VolumeBand.UNDER_1K,
                note="Synthetic note.",
            )
        )

    accts.run(_add)
    admin = LoggedIn(web_app, admin_id, accts.session(admin_id))
    with admin.client() as c:
        for url in (
            "/",
            "/admin/orgs",
            f"/admin/orgs/{org_id}",
            "/admin/requests",
            "/admin/requests?show=handled",
        ):
            _assert_page_is_clean(c, url)


def test_font_is_served(anon: TestClient) -> None:
    response = anon.get("/static/fonts/InterVariable.woff2")
    assert response.status_code == 200
    assert response.content[:4] == b"wOF2"
