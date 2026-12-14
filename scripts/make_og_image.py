"""Make the link-preview image: app/web/static/og.png (1200x630 PNG, under 300 KB).

    .venv\\Scripts\\python.exe scripts\\make_og_image.py

Open Graph / Twitter cards (app/web/seo.py) point at /static/og.png. The image uses the
app's own look: the colours of app.css (light scheme), the SIM-card mark of base.html
(redrawn from its SVG path) and the bundled Inter font, so nothing external is needed.
Pillow comes with ReportLab (already a dependency). No real data: only the product name,
a tagline and feature words. Drawn at twice the size and scaled down for smooth edges,
then stored as a 256-colour PNG. The same Pillow version gives the same bytes.
"""

from __future__ import annotations

import io
import math
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "web" / "static"
FONT = STATIC / "fonts" / "InterVariable.woff2"
OUTPUT = STATIC / "og.png"

WIDTH, HEIGHT = 1200, 630  # app.web.seo.OG_IMAGE_SIZE
MAX_BYTES = 300 * 1024
SCALE = 2  # drawn at 2x, then scaled down (Pillow does not anti-alias shapes)

# app.css, light scheme
BG = "#F4F6FA"
SURFACE = "#FFFFFF"
BORDER = "#DDE3EC"
TEXT = "#0F1B2D"
TEXT_MUTED = "#4A5872"
PRIMARY = "#1F5BD8"
PRIMARY_SOFT = "#E8EFFD"
ON_PRIMARY_SOFT = "#1A4BB5"

NAME = "eSIM Sheet"
TAGLINE = ("eSIM activation codes to", "branded QR PDFs")
FEATURES = ("In memory", "Duplicate checks", "ZIP of PDFs")


def font(size: int, weight: int) -> ImageFont.FreeTypeFont:
    f = ImageFont.truetype(str(FONT), size * SCALE)
    f.set_variation_by_axes([32 if size >= 32 else 14, weight])  # optical size, weight
    return f


def s(value: float) -> int:
    return round(value * SCALE)


def _arc(cx: float, cy: float, r: float, start: float, end: float) -> list[tuple[float, float]]:
    steps = 12
    return [
        (cx + r * math.cos(math.radians(a)), cy + r * math.sin(math.radians(a)))
        for a in (start + (end - start) * i / steps for i in range(steps + 1))
    ]


def brand_mark(draw: ImageDraw.ImageDraw, x: float, y: float, size: float) -> None:
    """The base.html SVG (viewBox 0 0 32 32) at ``size`` px, top-left at (x, y)."""
    k = size / 32

    def p(px: float, py: float) -> tuple[int, int]:
        return s(x + px * k), s(y + py * k)

    # M9 2h11.2L27 8.8V27a3 3 0 0 1-3 3H9a3 3 0 0 1-3-3V5a3 3 0 0 1 3-3z
    outline = [(9, 2), (20.2, 2), (27, 8.8)]
    outline += _arc(24, 27, 3, 0, 90)  # bottom right
    outline += _arc(9, 27, 3, 90, 180)  # bottom left
    outline += _arc(9, 5, 3, 180, 270)  # top left
    draw.polygon([p(px, py) for px, py in outline], fill=PRIMARY)
    # <rect x="10.5" y="13" width="11" height="11" rx="2">
    draw.rounded_rectangle([p(10.5, 13), p(21.5, 24)], radius=s(2 * k), fill=SURFACE)
    # M16 13v11 M10.5 18.5h11 M13.5 13v3.5 M18.5 21v3, stroke 1.2
    line = max(1, s(1.2 * k))
    for (ax, ay), (bx, by) in (
        ((16, 13), (16, 24)),
        ((10.5, 18.5), (21.5, 18.5)),
        ((13.5, 13), (13.5, 16.5)),
        ((18.5, 21), (18.5, 24)),
    ):
        draw.line([p(ax, ay), p(bx, by)], fill=PRIMARY, width=line)


def make() -> bytes:
    image = Image.new("RGB", (s(WIDTH), s(HEIGHT)), BG)
    draw = ImageDraw.Draw(image)

    # A white card, as the logged-out pages show their forms, with a primary bottom edge:
    # the card shape in primary, then the white face over all but its last 14 px.
    card = [s(56), s(56), s(WIDTH - 56), s(HEIGHT - 56)]
    draw.rounded_rectangle(card, radius=s(28), fill=PRIMARY, outline=BORDER, width=s(2))
    draw.rounded_rectangle(
        [s(58), s(58), s(WIDTH - 58), s(HEIGHT - 56 - 14)],
        radius=s(26),
        fill=SURFACE,
        corners=(True, True, False, False),
    )

    # The mark on a soft disc, left.
    cx, cy, r = 300, 290, 150
    draw.ellipse([s(cx - r), s(cy - r), s(cx + r), s(cy + r)], fill=PRIMARY_SOFT)
    brand_mark(draw, cx - 110, cy - 110, 220)

    # Name, tagline and features, right.
    left = 510
    draw.text((s(left), s(128)), NAME, font=font(88, 750), fill=TEXT)
    tagline = font(40, 500)
    for i, line in enumerate(TAGLINE):
        draw.text((s(left), s(252 + i * 54)), line, font=tagline, fill=TEXT_MUTED)
    pill = font(24, 600)
    x = left
    for word in FEATURES:
        w = draw.textlength(word, font=pill) / SCALE
        draw.rounded_rectangle(
            [s(x), s(398), s(x + w + 36), s(398 + 48)], radius=s(24), fill=PRIMARY_SOFT
        )
        draw.text((s(x + 18), s(398 + 24)), word, font=pill, fill=ON_PRIMARY_SOFT, anchor="lm")
        x += w + 36 + 14

    final = image.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS)
    palette = final.quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    buffer = io.BytesIO()
    palette.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def main() -> int:
    data = make()
    with Image.open(io.BytesIO(data)) as check:
        if check.size != (WIDTH, HEIGHT):
            raise SystemExit(f"og.png is {check.size}, not {(WIDTH, HEIGHT)}")
    if len(data) >= MAX_BYTES:
        raise SystemExit(f"og.png is {len(data):,} bytes, not under {MAX_BYTES:,}")
    OUTPUT.write_bytes(data)
    print(f"wrote {OUTPUT.relative_to(ROOT)}: {WIDTH}x{HEIGHT}, {len(data):,} bytes")  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
