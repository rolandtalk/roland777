"""Render the gold Roland777 app icon set (favicon, PWA, apple-touch). Requires Pillow.

Usage: python scripts/make_icons.py
"""


from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"
FONT = "/System/Library/Fonts/Supplemental/Arial Black.ttf"
SS = 4  # supersampling factor
NAVY = (14, 27, 52, 255)
GOLD_LIGHT = (255, 226, 130)
GOLD_MID = (232, 184, 62)
GOLD_DARK = (168, 116, 18)


def gradient(size):
    """Diagonal metallic gold gradient with a soft highlight band."""
    w = h = size
    img = Image.new("RGBA", (w, h))
    px = img.load()
    for y in range(h):
        for x in range(w):
            t = (x + y) / (2 * (w - 1))
            # light -> mid -> dark, with a subtle sheen around t=0.35
            if t < 0.5:
                k = t / 0.5
                c = [GOLD_LIGHT[i] + (GOLD_MID[i] - GOLD_LIGHT[i]) * k for i in range(3)]
            else:
                k = (t - 0.5) / 0.5
                c = [GOLD_MID[i] + (GOLD_DARK[i] - GOLD_MID[i]) * k for i in range(3)]
            sheen = max(0.0, 1 - abs(t - 0.32) / 0.08) * 22
            px[x, y] = tuple(min(255, int(v + sheen)) for v in c) + (255,)
    return img


def draw_art(draw, s, ox=0.0, oy=0.0, scale=1.0):
    """Draw chart + wordmark on a 512-unit grid."""
    def p(x, y):
        return ((ox + x * scale) * s, (oy + y * scale) * s)

    def w(v):
        return max(1, int(v * scale * s))

    # Volume histogram
    base = 338
    heights = [10, 14, 26, 46, 64, 76, 72, 64, 54, 40, 22, 16, 12, 18, 30, 52, 56, 50, 44, 34, 18,
               14, 12, 20, 30, 44, 60, 72, 68, 60, 52, 44, 36, 26, 18]
    x0, x1 = 122, 432
    step = (x1 - x0) / len(heights)
    for i, hgt in enumerate(heights):
        bx = x0 + i * step
        draw.rectangle([p(bx + 1.2, base - hgt), p(bx + step - 1.2, base)], outline=NAVY, width=w(3.2))
    draw.line([p(x0 - 2, base), p(x1, base)], fill=NAVY, width=w(4))

    # MACD-style wave (Catmull-Rom spline through the original icon's turning points)
    knots = [(122, 296), (150, 220), (180, 176), (205, 222), (216, 240), (232, 205), (242, 186),
             (262, 214), (280, 262), (298, 352), (312, 260), (326, 236), (348, 196), (366, 186),
             (384, 222), (398, 240), (412, 210), (432, 176)]
    pts = []
    ext = [knots[0], *knots, knots[-1]]
    for i in range(1, len(ext) - 2):
        (x0_, y0_), (x1_, y1_), (x2_, y2_), (x3_, y3_) = ext[i - 1], ext[i], ext[i + 1], ext[i + 2]
        for k in range(12):
            t = k / 12
            t2, t3 = t * t, t * t * t
            x = 0.5 * (2 * x1_ + (-x0_ + x2_) * t + (2 * x0_ - 5 * x1_ + 4 * x2_ - x3_) * t2 + (-x0_ + 3 * x1_ - 3 * x2_ + x3_) * t3)
            y = 0.5 * (2 * y1_ + (-y0_ + y2_) * t + (2 * y0_ - 5 * y1_ + 4 * y2_ - y3_) * t2 + (-y0_ + 3 * y1_ - 3 * y2_ + y3_) * t3)
            pts.append(p(x, y))
    pts.append(p(*knots[-1]))
    draw.line(pts, fill=NAVY, width=w(5), joint="curve")

    # Trend arrow (thick zig-zag rising to the upper right)
    trend = [(124, 184), (182, 140), (216, 160), (246, 131), (270, 148), (302, 168),
             (338, 138), (356, 146), (400, 92)]
    draw.line([p(*q) for q in trend], fill=NAVY, width=w(22), joint="curve")
    r = 11 * scale * s
    cx0, cy0 = p(*trend[0])
    draw.ellipse([cx0 - r, cy0 - r, cx0 + r, cy0 + r], fill=NAVY)
    draw.polygon([p(380, 72), p(436, 54), p(424, 112)], fill=NAVY)

    # Wordmark
    font = ImageFont.truetype(FONT, int(64 * scale * s))
    text = "ROLAND 777"
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    max_w = 380 * scale * s
    if tw > max_w:
        font = ImageFont.truetype(FONT, int(64 * scale * s * max_w / tw))
        bbox = draw.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
    cx, top = p(256, 362)
    draw.text((cx - tw / 2 - bbox[0], top - bbox[1]), text, font=font, fill=NAVY)


def render(size, *, maskable=False, rounded=False):
    s = SS * size / 512
    big = gradient(size * SS)
    draw = ImageDraw.Draw(big)
    if maskable:
        draw_art(draw, s, ox=256 * 0.18, oy=256 * 0.18 + 6, scale=0.82)
    else:
        draw_art(draw, s, oy=6)
    img = big.resize((size, size), Image.LANCZOS)
    if rounded:
        mask = Image.new("L", (size * SS, size * SS), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, size * SS - 1, size * SS - 1], radius=int(size * SS * 0.2), fill=255)
        img.putalpha(mask.resize((size, size), Image.LANCZOS))
    return img


def main():
    icons = STATIC / "icons"
    master = render(512)
    master.save(icons / "roland777-512.png", optimize=True)
    render(192).save(icons / "roland777-192.png", optimize=True)
    render(512, maskable=True).save(icons / "roland777-maskable-512.png", optimize=True)
    render(180).save(STATIC / "apple-touch-icon.png", optimize=True)
    # Small favicons: a rounded square keeps the gold tile readable in browser tabs.
    fav = render(256, rounded=True)
    fav.save(STATIC / "favicon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print("icons written")


if __name__ == "__main__":
    main()
