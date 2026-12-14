"""Link previews, search engines and AI crawlers: head tags, robots.txt, sitemap.xml,
llms.txt.

- Only the public pages in ``public_pages(settings)`` are indexable: /login, /privacy,
  /terms, and /signup when ``SIGNUP_MODE=open``. ``page_seo`` gives base.html their
  title, description, canonical URL, Open Graph and Twitter tags and JSON-LD; every
  other page gets ``<meta name="robots" content="noindex, nofollow">`` and none of those.
- The match is on the exact path, so token pages (/invite/<token>,
  /signup/confirm/<token>) never get a canonical or og:url. Those URLs are built from
  ``PUBLIC_BASE_URL`` and the constant path, never from the request, so they never
  carry a query string or a token.
- The JSON-LD is a ``<script type="application/ld+json">`` data block: browsers never
  run it, so ``script-src 'self'`` does not apply and the CSP stays as it is. Search
  engines only read JSON-LD inline, not from a ``src`` URL. It holds constants and
  settings only, rendered with ``|tojson`` (which escapes ``<``, ``>``, ``&``, ``'``).
- /robots.txt, /sitemap.xml and /llms.txt are public and read no database.

The preview image (/static/og.png, 1200x630) is made by scripts/make_og_image.py.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from xml.sax.saxutils import escape

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, Response

from app.batches import DUPLICATE_WINDOW
from app.core.numbers import thousands
from app.emails import SITE_NAME
from app.settings import Settings

LOGIN_PATH = "/login"
SIGNUP_PATH = "/signup"
PRIVACY_PATH = "/privacy"
TERMS_PATH = "/terms"
ROBOTS_PATH = "/robots.txt"
SITEMAP_PATH = "/sitemap.xml"
LLMS_PATH = "/llms.txt"

OG_IMAGE_PATH = "/static/og.png"
OG_IMAGE_SIZE = (1200, 630)
OG_IMAGE_ALT = f"{SITE_NAME}: eSIM activation codes to branded QR PDFs"
GITHUB_PROFILE = "https://github.com/wearthewo"
GITHUB_REPO = "https://github.com/wearthewo/eSIM"

DESCRIPTION = (
    f"{SITE_NAME} turns eSIM activation-code spreadsheets into branded QR PDFs, "
    "in memory, with duplicate checks."
)
NOINDEX = "noindex, nofollow"
# Crawlers named in robots.txt with the same rules as every other one (explicit welcome).
AI_CRAWLERS = ("GPTBot", "ClaudeBot", "PerplexityBot", "Google-Extended")


@dataclass(frozen=True, slots=True)
class PageMeta:
    path: str
    title: str
    description: str


PUBLIC_PAGES: tuple[PageMeta, ...] = (
    PageMeta(LOGIN_PATH, f"Log in · {SITE_NAME}", DESCRIPTION),
    PageMeta(
        SIGNUP_PATH, f"Sign up · {SITE_NAME}", f"Create an {SITE_NAME} account. {DESCRIPTION}"
    ),
    PageMeta(
        PRIVACY_PATH,
        f"Privacy Policy · {SITE_NAME}",
        f"How {SITE_NAME} handles data: activation codes are processed in memory and never "
        "written to disk or a database; the database keeps metadata only.",
    ),
    PageMeta(
        TERMS_PATH,
        f"Terms of Use · {SITE_NAME}",
        f"The terms of use of {SITE_NAME}, which turns eSIM activation-code spreadsheets "
        "into branded QR PDFs.",
    ),
)


def public_pages(settings: Settings) -> tuple[PageMeta, ...]:
    """The indexable pages: /signup only when self sign-up is on (else it is a 404)."""
    return tuple(p for p in PUBLIC_PAGES if p.path != SIGNUP_PATH or settings.signup_open)


@dataclass(frozen=True, slots=True)
class PageSeo:
    """What base.html puts in the head of a public page."""

    site_name: str
    title: str
    description: str
    url: str  # canonical and og:url: PUBLIC_BASE_URL + the constant path
    image_url: str
    image_width: int
    image_height: int
    image_alt: str
    json_ld: dict[str, Any]


def json_ld(settings: Settings) -> dict[str, Any]:
    """schema.org SoftwareApplication, the same on every public page."""
    return {
        "@context": "https://schema.org",
        "@type": "SoftwareApplication",
        "name": SITE_NAME,
        "description": DESCRIPTION,
        "applicationCategory": "BusinessApplication",
        "operatingSystem": "Web",
        "url": settings.public_base_url,
        "offers": {"@type": "Offer", "price": "0", "priceCurrency": "EUR"},
        "author": {"@type": "Person", "name": "wearthewo", "url": GITHUB_PROFILE},
    }


def page_seo(request: Request) -> dict[str, PageSeo | None]:
    """Jinja context processor: ``seo`` for a public page, else ``None`` (noindex)."""
    settings: Settings = request.app.state.settings
    path = request.url.path
    for page in public_pages(settings):
        if page.path == path:
            base = settings.public_base_url
            return {
                "seo": PageSeo(
                    site_name=SITE_NAME,
                    title=page.title,
                    description=page.description,
                    url=base + page.path,
                    image_url=base + OG_IMAGE_PATH,
                    image_width=OG_IMAGE_SIZE[0],
                    image_height=OG_IMAGE_SIZE[1],
                    image_alt=OG_IMAGE_ALT,
                    json_ld=json_ld(settings),
                )
            }
    return {"seo": None}


# --- robots.txt, sitemap.xml, llms.txt -------------------------------------------------


def robots_txt(settings: Settings) -> str:
    """RFC 9309. ``$`` ends a path, so /login does not also allow /login/2fa and /signup
    not /signup/confirm/<token>. "/" is allowed so a shared bare domain gets a preview
    (logged out, it redirects to /login); /static/ so pages render with their CSS."""
    rules = [
        "Allow: /$",
        *(f"Allow: {page.path}$" for page in public_pages(settings)),
        "Allow: /static/",
        f"Allow: {LLMS_PATH}$",
        "Disallow: /",
    ]
    lines = [
        f"# {SITE_NAME}: only the public pages may be crawled.",
        "User-agent: *",
        *rules,
        "",
        *(f"User-agent: {name}" for name in AI_CRAWLERS),
        *rules,
        "",
        f"Sitemap: {settings.public_base_url}{SITEMAP_PATH}",
    ]
    return "".join(f"{line}\n" for line in lines)


def sitemap_xml(settings: Settings) -> str:
    """The public pages; /privacy and /terms with the date they last changed."""
    from app.web.legal import LAST_UPDATED  # legal imports templating, which imports us

    lastmod = {PRIVACY_PATH: LAST_UPDATED.isoformat(), TERMS_PATH: LAST_UPDATED.isoformat()}
    urls = []
    for page in public_pages(settings):
        loc = f"<loc>{escape(settings.public_base_url + page.path)}</loc>"
        if page.path in lastmod:
            loc += f"<lastmod>{lastmod[page.path]}</lastmod>"
        urls.append(f"  <url>{loc}</url>\n")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{''.join(urls)}"
        "</urlset>\n"
    )


def llms_txt(settings: Settings) -> str:
    """https://llmstxt.org: a short, factual description for AI assistants."""
    from app.web.legal import duration  # see sitemap_xml

    base = settings.public_base_url
    start = (
        f"- [Sign up]({base}{SIGNUP_PATH}): create an account"
        if settings.signup_open
        else f"- [Log in]({base}{LOGIN_PATH}): accounts are by invitation or request"
    )
    lines = [
        f"# {SITE_NAME}",
        "",
        f"> {DESCRIPTION}",
        "",
        f"{SITE_NAME} is a web app for eSIM resellers, MVNOs and businesses that hand out "
        "eSIMs. It turns a spreadsheet of activation codes into one customer-ready PDF per "
        "eSIM, after checking every row.",
        "",
        "## Features",
        "",
        f"- Upload a CSV or XLSX file: up to {thousands(settings.max_rows)} rows and "
        f"{thousands(settings.max_upload_mb)} MB per upload.",
        "- Every row is checked before anything is generated: ICCID (digits, length, Luhn), "
        "LPA activation code format, IMSI, MSISDN and email.",
        "- Duplicate checks within the file and against the organization's codes of the "
        f"last {duration(DUPLICATE_WINDOW)} (HMAC fingerprints, never the codes).",
        "- One branded PDF per row (company name, colour, logo, footer) with a QR code of "
        "the activation code, delivered as ZIP files.",
        "- Activation codes are processed in memory and never written to disk or a database.",
        "- Organizations with owners and members, two-factor authentication, batch history.",
        "",
        "## Links",
        "",
        start,
        f"- [Privacy Policy]({base}{PRIVACY_PATH})",
        f"- [Terms of Use]({base}{TERMS_PATH})",
        f"- [Source code]({GITHUB_REPO})",
    ]
    return "".join(f"{line}\n" for line in lines)


router = APIRouter()


@router.get(ROBOTS_PATH, response_class=PlainTextResponse)
async def robots(request: Request) -> PlainTextResponse:
    return PlainTextResponse(robots_txt(request.app.state.settings))


@router.get(SITEMAP_PATH, response_model=None)
async def sitemap(request: Request) -> Response:
    return Response(sitemap_xml(request.app.state.settings), media_type="application/xml")


@router.get(LLMS_PATH, response_class=PlainTextResponse)
async def llms(request: Request) -> PlainTextResponse:
    return PlainTextResponse(llms_txt(request.app.state.settings))
