"""Link previews, search engines and AI crawlers (app/web/seo.py).

- /robots.txt, /sitemap.xml and /llms.txt: public, exact bodies, security headers, no
  database (DATABASE_URL points at a closed port, as in tests/web/test_legal.py).
- Public pages carry title, description, canonical, Open Graph, Twitter and JSON-LD
  tags with absolute URLs built from PUBLIC_BASE_URL, never with a query or a token.
- Every other page (logged in, token links, other logged-out forms) is noindex and has
  none of those tags (these tests use the test database and skip without it).
- The preview image is a 1200x630 PNG under 300 KB; the CSP is unchanged.

All values are synthetic.
"""

from __future__ import annotations

import json
import re
import struct
from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import accounts
from app.db.models import Role
from app.settings import load_settings
from app.web.main import CONTENT_SECURITY_POLICY, HSTS_HEADERS, SECURITY_HEADERS, STATIC_DIR
from app.web.seo import OG_IMAGE_SIZE
from tests.web.conftest import Accounts, LoggedIn, now
from tests.web.test_legal import OPEN_ENV, PROD_ENV, _client
from tests.web.test_templates import JSON_LD_BLOCK

BASE = "https://esim.example.invalid"
META = re.compile(r'<meta (property|name)="([^"]+)" content="([^"]*)">')
CANONICAL = re.compile(r'<link rel="canonical" href="([^"]*)">')
DESCRIPTION = (
    "eSIM Sheet turns eSIM activation-code spreadsheets into branded QR PDFs, "
    "in memory, with duplicate checks."
)
PAGES = {
    "/login": ("Log in · eSIM Sheet", DESCRIPTION),
    "/signup": ("Sign up · eSIM Sheet", f"Create an eSIM Sheet account. {DESCRIPTION}"),
    "/privacy": (
        "Privacy Policy · eSIM Sheet",
        "How eSIM Sheet handles data: activation codes are processed in memory and never "
        "written to disk or a database; the database keeps metadata only.",
    ),
    "/terms": (
        "Terms of Use · eSIM Sheet",
        "The terms of use of eSIM Sheet, which turns eSIM activation-code spreadsheets "
        "into branded QR PDFs.",
    ),
}
APPROVAL_PAGES = ["/login", "/privacy", "/terms"]
OPEN_PAGES = ["/login", "/signup", "/privacy", "/terms"]
SEO_TAGS = (
    "description",
    "og:type",
    "og:site_name",
    "og:title",
    "og:description",
    "og:url",
    "og:image",
    "og:image:type",
    "og:image:width",
    "og:image:height",
    "og:image:alt",
    "twitter:card",
    "twitter:title",
    "twitter:description",
    "twitter:image",
    "twitter:image:alt",
)
JSON_LD = {
    "@context": "https://schema.org",
    "@type": "SoftwareApplication",
    "name": "eSIM Sheet",
    "description": DESCRIPTION,
    "applicationCategory": "BusinessApplication",
    "operatingSystem": "Web",
    "url": BASE,
    "offers": {"@type": "Offer", "price": "0", "priceCurrency": "EUR"},
    "author": {"@type": "Person", "name": "wearthewo", "url": "https://github.com/wearthewo"},
}
# The CSP as it was before link previews: the SEO head must not need anything looser.
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "font-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; "
    "frame-ancestors 'none'"
)


def _rules(signup: bool) -> str:
    return (
        "Allow: /$\n"
        "Allow: /login$\n" + ("Allow: /signup$\n" if signup else "") + "Allow: /privacy$\n"
        "Allow: /terms$\n"
        "Allow: /static/\n"
        "Allow: /llms.txt$\n"
        "Disallow: /\n"
    )


def _robots(signup: bool) -> str:
    return (
        "# eSIM Sheet: only the public pages may be crawled.\n"
        "User-agent: *\n"
        f"{_rules(signup)}"
        "\n"
        "User-agent: GPTBot\n"
        "User-agent: ClaudeBot\n"
        "User-agent: PerplexityBot\n"
        "User-agent: Google-Extended\n"
        f"{_rules(signup)}"
        "\n"
        f"Sitemap: {BASE}/sitemap.xml\n"
    )


def _sitemap(signup: bool) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <url><loc>{BASE}/login</loc></url>\n"
        + (f"  <url><loc>{BASE}/signup</loc></url>\n" if signup else "")
        + f"  <url><loc>{BASE}/privacy</loc><lastmod>2026-12-14</lastmod></url>\n"
        f"  <url><loc>{BASE}/terms</loc><lastmod>2026-12-14</lastmod></url>\n"
        "</urlset>\n"
    )


def _llms(signup: bool) -> str:
    start = (
        f"- [Sign up]({BASE}/signup): create an account\n"
        if signup
        else f"- [Log in]({BASE}/login): accounts are by invitation or request\n"
    )
    return (
        "# eSIM Sheet\n"
        "\n"
        f"> {DESCRIPTION}\n"
        "\n"
        "eSIM Sheet is a web app for eSIM resellers, MVNOs and businesses that hand out "
        "eSIMs. It turns a spreadsheet of activation codes into one customer-ready PDF per "
        "eSIM, after checking every row.\n"
        "\n"
        "## Features\n"
        "\n"
        "- Upload a CSV or XLSX file: up to 10,000 rows and 5 MB per upload.\n"
        "- Every row is checked before anything is generated: ICCID (digits, length, Luhn), "
        "LPA activation code format, IMSI, MSISDN and email.\n"
        "- Duplicate checks within the file and against the organization's codes of the "
        "last 12 months (HMAC fingerprints, never the codes).\n"
        "- One branded PDF per row (company name, colour, logo, footer) with a QR code of "
        "the activation code, delivered as ZIP files.\n"
        "- Activation codes are processed in memory and never written to disk or a "
        "database.\n"
        "- Organizations with owners and members, two-factor authentication, batch "
        "history.\n"
        "\n"
        "## Links\n"
        "\n"
        f"{start}"
        f"- [Privacy Policy]({BASE}/privacy)\n"
        f"- [Terms of Use]({BASE}/terms)\n"
        "- [Source code](https://github.com/wearthewo/eSIM)\n"
    )


def _tags(html: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for _, key, value in META.findall(html):
        found.setdefault(key, []).append(value)
    return found


# --- robots.txt, sitemap.xml, llms.txt ------------------------------------------------------

TEXT_ROUTES = [
    ("/robots.txt", "text/plain; charset=utf-8", _robots),
    ("/sitemap.xml", "application/xml", _sitemap),
    ("/llms.txt", "text/plain; charset=utf-8", _llms),
]


@pytest.mark.parametrize(("path", "content_type", "expected"), TEXT_ROUTES)
@pytest.mark.parametrize("env", [PROD_ENV, OPEN_ENV], ids=["approval", "signup-open"])
def test_text_routes_are_public_and_exact(
    env: dict[str, str], path: str, content_type: str, expected: Callable[[bool], str]
) -> None:
    with _client(env) as c:  # no login, no cookie, database unreachable
        response = c.get(path, follow_redirects=False)
    assert response.status_code == 200
    assert response.headers["content-type"] == content_type
    assert response.text == expected(load_settings(env).signup_open)
    for name, value in (SECURITY_HEADERS | HSTS_HEADERS).items():
        assert response.headers[name] == value
    assert "set-cookie" not in response.headers


def _robots_rules(body: str) -> dict[str, list[tuple[str, str]]]:
    """User-agent -> [(Allow/Disallow, path)], groups as RFC 9309 reads them."""
    groups: dict[str, list[tuple[str, str]]] = {}
    agents: list[str] = []
    in_rules = False
    for line in body.splitlines():
        if not line or line.startswith(("#", "Sitemap:")):
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        if key == "User-agent":
            if in_rules:
                agents, in_rules = [], False
            agents.append(value)
            groups[value] = []
        else:
            in_rules = True
            for agent in agents:
                groups[agent].append((key, value))
    return groups


def _allowed(rules: list[tuple[str, str]], path: str) -> bool:
    """RFC 9309: the longest matching rule wins, Allow on a tie; ``*`` and ``$``."""
    best: tuple[int, bool] = (-1, True)
    for kind, pattern in rules:
        regex = re.escape(pattern).replace(r"\*", ".*")
        if regex.endswith(r"\$"):
            regex = regex[:-2] + "$"
        if re.match(regex, path):
            candidate = (len(pattern), kind == "Allow")
            best = max(best, candidate)
    return best[1]


@pytest.mark.parametrize("env", [PROD_ENV, OPEN_ENV], ids=["approval", "signup-open"])
def test_robots_allows_only_the_public_paths(env: dict[str, str]) -> None:
    signup = load_settings(env).signup_open
    groups = _robots_rules(_robots(signup))
    assert set(groups) == {"*", "GPTBot", "ClaudeBot", "PerplexityBot", "Google-Extended"}
    allowed = ["/", "/login", "/privacy", "/terms", "/llms.txt", "/static/og.png"]
    allowed += ["/static/app.css", "/static/fonts/InterVariable.woff2"]
    refused = ["/history", "/team", "/admin/orgs", "/validate", "/generate", "/login/2fa"]
    refused += ["/invite/" + "x" * 43, "/signup/confirm/" + "x" * 43, "/request-access"]
    refused += ["/forgot-password", "/account/2fa", "/login?next=/history", "/privacy/x"]
    (allowed if signup else refused).append("/signup")
    for agent, rules in groups.items():
        assert rules == groups["*"], agent
        for path in allowed:
            assert _allowed(rules, path), f"{agent} may not fetch {path}"
        for path in refused:
            assert not _allowed(rules, path), f"{agent} may fetch {path}"


# --- Public pages: head tags ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "path"),
    [(PROD_ENV, p) for p in APPROVAL_PAGES] + [(OPEN_ENV, p) for p in OPEN_PAGES],
)
def test_public_pages_have_preview_tags(env: dict[str, str], path: str) -> None:
    with _client(env) as c:
        response = c.get(path, follow_redirects=False)
    assert response.status_code == 200
    html = response.text
    title, description = PAGES[path]
    tags = _tags(html)
    for name in SEO_TAGS:
        assert len(tags.get(name, [])) == 1, f"{path}: {name} {tags.get(name)}"
    one = {name: values[0] for name, values in tags.items()}
    assert html.count("<title>") == 1 and f"<title>{title}</title>" in html
    assert one["description"] == one["og:description"] == description
    assert one["twitter:description"] == description
    assert one["og:title"] == one["twitter:title"] == title
    assert one["og:type"] == "website" and one["og:site_name"] == "eSIM Sheet"
    assert one["og:url"] == f"{BASE}{path}"
    assert CANONICAL.findall(html) == [f"{BASE}{path}"]
    assert one["og:image"] == one["twitter:image"] == f"{BASE}/static/og.png"
    assert one["og:image:type"] == "image/png"
    assert (one["og:image:width"], one["og:image:height"]) == ("1200", "630")
    assert one["og:image:alt"] == one["twitter:image:alt"]
    assert one["twitter:card"] == "summary_large_image"
    assert "robots" not in tags and "noindex" not in html
    [body] = JSON_LD_BLOCK.findall(html)
    assert json.loads(body) == JSON_LD


def test_signup_is_not_public_in_approval_mode() -> None:
    with _client(PROD_ENV) as c:
        assert c.get("/signup", follow_redirects=False).status_code == 404
        sitemap = c.get("/sitemap.xml").text
    assert "/signup" not in sitemap


@pytest.mark.parametrize("path", OPEN_PAGES)
def test_query_strings_never_reach_canonical_or_og_url(path: str) -> None:
    secret = "tok3n" + "x" * 38  # synthetic, shaped like a link token
    with _client(OPEN_ENV) as c:
        html = c.get(f"{path}?next=/history&token={secret}&utm_source=x").text
    urls = CANONICAL.findall(html) + _tags(html)["og:url"]
    assert urls == [f"{BASE}{path}", f"{BASE}{path}"]
    assert secret not in html and "utm_source" not in html


# --- Preview image and CSP ----------------------------------------------------------------------


def test_og_image_is_a_1200x630_png_under_300_kb() -> None:
    data = (STATIC_DIR / "og.png").read_bytes()
    assert len(data) < 300 * 1024
    assert data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR"
    assert struct.unpack(">II", data[16:24]) == OG_IMAGE_SIZE == (1200, 630)


def test_og_image_is_served() -> None:
    with _client(PROD_ENV) as c:
        response = c.get("/static/og.png")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content == (STATIC_DIR / "og.png").read_bytes()


def test_csp_is_unchanged() -> None:
    assert CONTENT_SECURITY_POLICY == CSP


# --- Every other page: noindex, no preview tags -------------------------------------------------


def _assert_noindex(html: str, where: str) -> None:
    assert '<meta name="robots" content="noindex, nofollow">' in html, where
    assert 'property="og:' not in html and 'name="twitter:' not in html, where
    assert 'rel="canonical"' not in html and "ld+json" not in html, where
    assert 'name="description"' not in html, where


def test_logged_in_pages_are_noindex(client: TestClient) -> None:
    for url in ("/", "/history", "/team", "/account/2fa"):
        response = client.get(url)
        assert response.status_code == 200, url
        _assert_noindex(response.text, url)


def test_admin_pages_are_noindex(web_app: FastAPI, accts: Accounts) -> None:
    admin_id = accts.user("admin@org.test", superadmin=True, role=Role.MEMBER)
    org_id = accts.org("Noindex Org (test)")
    admin = LoggedIn(web_app, admin_id, accts.session(admin_id))
    with admin.client() as c:
        for url in ("/admin/orgs", f"/admin/orgs/{org_id}", "/admin/requests"):
            response = c.get(url)
            assert response.status_code == 200, url
            _assert_noindex(response.text, url)


def test_token_and_other_logged_out_pages_are_noindex(
    browser: Callable[..., TestClient], accts: Accounts
) -> None:
    org_id = accts.org()
    token = accts.run(
        lambda db: accounts.invite(db, org_id, "new.member@org.test", Role.MEMBER, now=now())
    )
    c = browser()
    for url, status in (
        (f"/invite/{token}", 200),
        ("/invite/" + "x" * 43, 404),
        ("/request-access", 200),
    ):
        response = c.get(url)
        assert response.status_code == status, url
        _assert_noindex(response.text, url)
        assert token not in response.text.split("<body", 1)[0], url  # never in the head
