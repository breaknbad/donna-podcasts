#!/usr/bin/python3
"""Podcast cover art for Donna's feeds. Run: /usr/bin/python3 make_covers.py
Draws at 2x and scales down to 3000x3000 for smooth edges."""
import math
from PIL import Image, ImageDraw, ImageFont

S = 6000  # draw size, saved at 3000
HEAVY = ("/System/Library/Fonts/Avenir Next Condensed.ttc", 8)
DEMI = ("/System/Library/Fonts/Avenir Next.ttc", 2)


def font(spec, size):
    return ImageFont.truetype(spec[0], size, index=spec[1])


def fit(draw, text, spec, max_w, start):
    size = start
    while draw.textlength(text, font=font(spec, size)) > max_w:
        size -= 20
    return font(spec, size)


def neural(d, ink):
    # three layers of nodes wired together, top right
    layers = [(3700, [650, 1150, 1650]), (4500, [400, 900, 1400, 1900]), (5300, [900, 1400])]
    pts = [[(x, y) for y in ys] for x, ys in layers]
    for a, b in zip(pts, pts[1:]):
        for p in a:
            for q in b:
                d.line([p, q], fill=ink, width=34)
    for layer in pts:
        for x, y in layer:
            d.ellipse([x - 150, y - 150, x + 150, y + 150], fill=ink)


def gear(d, ink, bg):
    cx, cy, r = 4450, 1350, 800
    teeth = 10
    for i in range(teeth):
        a = 2 * math.pi * i / teeth
        w = 0.17
        poly = []
        for ang, rad in [(a - w, r - 60), (a - w * 0.7, r + 290), (a + w * 0.7, r + 290), (a + w, r - 60)]:
            poly.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
        d.polygon(poly, fill=ink)
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=ink)
    d.ellipse([cx - 340, cy - 340, cx + 340, cy + 340], fill=bg)


def orbits(d, ink, accent):
    cx, cy = 4450, 1300
    for k in range(3):
        ring = Image.new("L", (S, S), 0)
        rd = ImageDraw.Draw(ring)
        rd.ellipse([cx - 1250, cy - 430, cx + 1250, cy + 430], outline=255, width=64)
        ring = ring.rotate(k * 60, center=(cx, cy))
        d.bitmap((0, 0), ring, fill=ink)
    d.ellipse([cx - 300, cy - 300, cx + 300, cy + 300], fill=accent)
    for ang, rad in [(20, 1250), (140, 1250), (260, 1250)]:
        a = math.radians(ang)
        x = cx + rad * math.cos(a) * 0.98
        y = cy + rad * math.sin(a) * 0.35
        d.ellipse([x - 150, y - 150, x + 150, y + 150], fill=accent)


def bars(d, ink):
    heights = [0.35, 0.6, 0.9, 0.55, 1.0, 0.7, 0.45, 0.8, 0.5, 0.3]
    x0, base, w, gap = 3300, 2300, 170, 80
    for i, h in enumerate(heights):
        x = x0 + i * (w + gap)
        top = base - h * 1900
        d.rounded_rectangle([x, top, x + w, base], radius=w // 2, fill=ink)


COVERS = {
    "youtube-audio": dict(bg="#C8FF3D", ink="#0B0B0B", sub="#0B0B0B", words=["AI", "FEED"],
                          tag="BUILDING WITH AI", art=lambda d: neural(d, "#0B0B0B")),
    "founder": dict(bg="#FF5A1F", ink="#FFF4E6", sub="#2A0E02", words=["FOUNDER", "FEED"],
                    tag="SCALE  /  HARDWARE  /  SELLING", art=lambda d: gear(d, "#FFF4E6", "#FF5A1F")),
    "curious": dict(bg="#1F3CFF", ink="#FFFFFF", sub="#FFD23F", words=["CURIOUS", "FEED"],
                    tag="HOW THE WORLD WORKS", art=lambda d: orbits(d, "#FFFFFF", "#FFD23F")),
    "donnas-picks": dict(bg="#151515", ink="#FFFFFF", sub="#FF4D6D", words=["DONNA'S", "PICKS"],
                         tag="THE BEST EPISODES, PICKED FOR YOU", art=lambda d: bars(d, "#FF4D6D")),
}


def make(name, c):
    img = Image.new("RGB", (S, S), c["bg"])
    d = ImageDraw.Draw(img)
    c["art"](d)
    margin = 420
    # one size on every cover: the largest that fits the widest word of any cover
    widest = max((w for cc in COVERS.values() for w in cc["words"]),
                 key=lambda w: d.textlength(w, font=font(HEAVY, 1000)))
    big = fit(d, widest, HEAVY, S - 2 * margin, 1500)
    cap = d.textbbox((0, 0), "H", font=big)
    cap_h = cap[3] - cap[1]
    gap = int(cap_h * 0.22)
    tag_font = font(DEMI, 220)
    tag_top = S - margin - 220
    y_bottom = tag_top - 260  # baseline area of the last word
    lines = c["words"]
    for i, w in enumerate(reversed(lines)):
        top = y_bottom - cap_h - i * (cap_h + gap)
        d.text((margin - 30, top - cap[1]), w, font=big, fill=c["ink"])
    d.text((margin, tag_top), c["tag"], font=tag_font, fill=c["sub"])
    img.resize((3000, 3000), Image.LANCZOS).save(f"covers/{name}.png", optimize=True)


if __name__ == "__main__":
    for n, c in COVERS.items():
        make(n, c)
        print("covers/%s.png" % n)
