#!/usr/bin/env python3
"""Title posters for the home-screen collections (see CLAUDE.md "Home-screen collections").

Each poster is the language's name in its own script + the English name, over a film poster of that
language, darkened and tinted with the language's colour (a plain colour gradient when there is no
background image). Not run by the stack: run by hand on a machine with Pillow (with raqm, for the
Indic scripts) and the Noto fonts (HP: fonts-noto-core), then upload each JPEG as the collection's
Primary image (Jellyfin: the collection -> Edit images, or POST Items/{id}/Images/Primary with the
base64 body). The uploaded images live in jellyfin/config/data/data/collections/<name> [boxset]/.

    python3 make_posters.py <out dir> [<background dir>]

<background dir>/<collection name>.jpg is used as the background when it exists. Backgrounds used on
2026-12-02 (Primary images from Jellyfin): see BACKGROUNDS.
"""
import os
import sys

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

F = "/usr/share/fonts/truetype/noto/"
OUT = sys.argv[1] if len(sys.argv) > 1 else "."
BG_DIR = sys.argv[2] if len(sys.argv) > 2 else None
W, H = 600, 900

BACKGROUNDS = {"Telugu": "Seethamma Vakitlo Sirimalle Chettu", "Hollywood": "Avengers: Endgame",
               "Tamil": "Petta", "Hindi": "Lagaan", "Malayalam": "Manjummel Boys",
               "Kannada": "Premada Oorali", "Marathi": "Tula Pahta", "Shows": "Loki"}

TILES = [  # name, big text, its font, small label, top colour, bottom colour
    ("Telugu", "తెలుగు", "NotoSansTelugu-Bold.ttf", "TELUGU", (196, 72, 38), (58, 16, 10)),
    ("Hollywood", "Hollywood", "NotoSans-Bold.ttf", "ENGLISH", (40, 72, 140), (10, 16, 40)),
    ("Tamil", "தமிழ்", "NotoSansTamil-Bold.ttf", "TAMIL", (150, 30, 70), (40, 8, 22)),
    ("Hindi", "हिन्दी", "NotoSansDevanagari-Bold.ttf", "HINDI", (205, 120, 20), (60, 30, 6)),
    ("Malayalam", "മലയാളം", "NotoSansMalayalam-Bold.ttf", "MALAYALAM", (30, 120, 80), (6, 36, 24)),
    ("Kannada", "ಕನ್ನಡ", "NotoSansKannada-Bold.ttf", "KANNADA", (170, 40, 40), (90, 70, 10)),
    ("Marathi", "मराठी", "NotoSansDevanagari-Bold.ttf", "MARATHI", (210, 95, 30), (70, 20, 30)),
    ("Shows", "SHOWS", "NotoSans-Bold.ttf", None, (40, 110, 120), (8, 28, 32)),
    ("Languages", "LANGUAGES", "NotoSans-Bold.ttf", None, (70, 70, 80), (18, 18, 24)),
    ("Latest Regional", "LATEST\nREGIONAL", "NotoSans-Bold.ttf", None, (120, 50, 140), (30, 10, 40)),
    ("Latest Hollywood", "LATEST\nHOLLYWOOD", "NotoSans-Bold.ttf", None, (30, 100, 150), (8, 24, 40)),
]


def fit(text, path, maxw, start):
    size = start
    while size > 20:
        f = ImageFont.truetype(path, size)
        if max(f.getbbox(line)[2] - f.getbbox(line)[0] for line in text.split("\n")) <= maxw:
            return f
        size -= 4
    return ImageFont.truetype(path, size)


def gradient(top, bot):
    im = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(im)
    for y in range(H):
        t = y / (H - 1)
        d.line([(0, y), (W, y)], fill=tuple(round(a + (b - a) * t) for a, b in zip(top, bot)))
    return im


def cover(path):
    """Scale to fill W x H, centre crop."""
    im = Image.open(path).convert("RGB")
    s = max(W / im.width, H / im.height)
    im = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
    x, y = (im.width - W) // 2, (im.height - H) // 2
    return im.crop((x, y, x + W, y + H))


def background(name, top, bot):
    tint = gradient(top, bot)
    path = BG_DIR and os.path.join(BG_DIR, f"{name}.jpg")
    if not path or not os.path.exists(path):
        return tint
    im = ImageEnhance.Color(cover(path)).enhance(0.6)
    im = ImageEnhance.Brightness(im).enhance(0.5)
    im = Image.blend(im, tint, 0.35)
    # darker toward the middle-bottom, where the text sits
    shade = Image.new("L", (W, H))
    d = ImageDraw.Draw(shade)
    for y in range(H):
        t = y / (H - 1)
        d.line([(0, y), (W, y)], fill=round(255 * min(1.0, 0.2 + 0.9 * t ** 1.3)))
    return Image.composite(Image.new("RGB", (W, H), (0, 0, 0)), im, shade.point(lambda v: v * 0.92))


def text(im, xy, s, font, fill, spacing=0):
    """Text with a soft drop shadow."""
    sh = Image.new("RGBA", im.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).multiline_text((xy[0] + 3, xy[1] + 4), s, font=font, fill=(0, 0, 0, 200),
                                      anchor="mm", align="center", spacing=spacing)
    im.paste(sh.filter(ImageFilter.GaussianBlur(6)), (0, 0), sh.filter(ImageFilter.GaussianBlur(6)))
    ImageDraw.Draw(im).multiline_text(xy, s, font=font, fill=fill, anchor="mm", align="center", spacing=spacing)


def poster(name, big, bfont, label, top, bot):
    im = background(name, top, bot)
    cx = W // 2
    if label:
        f = fit(big, F + bfont, W - 100, 170)
        text(im, (cx, H * 0.62), big, f, (255, 255, 255))
        ImageDraw.Draw(im).line([(cx - 60, H * 0.73), (cx + 60, H * 0.73)], fill=(255, 255, 255), width=3)
        lf = fit(label, F + "NotoSans-Bold.ttf", W - 140, 56)
        text(im, (cx, H * 0.80), label, lf, (235, 235, 235))
    else:
        f = fit(big, F + bfont, W - 100, 110)
        text(im, (cx, H * (0.68 if BG_DIR and os.path.exists(os.path.join(BG_DIR, f"{name}.jpg")) else 0.5)),
             big, f, (255, 255, 255), spacing=12)
    return im


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    for t in TILES:
        poster(*t).save(os.path.join(OUT, f"{t[0]}.jpg"), quality=90)
    print(f"{len(TILES)} posters in {OUT}")
