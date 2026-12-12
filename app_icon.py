"""v1.62: the app's icon (tray, window, exe), drawn with Pillow so no image file has to ship.

    python app_icon.py preview.png     # every design side by side, at tray and window sizes
    python app_icon.py icon.ico        # the chosen design as a Windows .ico (used by build_exe.py)
"""
import sys

from PIL import Image, ImageDraw

CHOSEN = "ladder"        # which design the app uses (see DESIGNS); picked Dec 12


def _rounded(d, s, fill, r=0.22):
    d.rounded_rectangle([0, 0, s - 1, s - 1], radius=int(s * r), fill=fill)


def coin(s):
    """Green tile, a white coin with three rising bars: rewards that add up."""
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    _rounded(d, s, (22, 163, 74))
    m = s * 0.14
    d.ellipse([m, m, s - m, s - m], fill=(255, 255, 255))
    w, gap, base = s * 0.11, s * 0.045, s * 0.70
    x = s / 2 - 1.5 * w - gap
    for h in (0.16, 0.27, 0.38):
        d.rectangle([x, base - s * h, x + w, base], fill=(22, 163, 74))
        x += w + gap
    return im


def ladder(s):
    """Navy tile, a ladder of resting bids in teal and a gold reward dot on the best one."""
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    _rounded(d, s, (15, 23, 42))
    h, x0 = s * 0.13, s * 0.18
    for i, w in enumerate((0.40, 0.52, 0.64)):
        y = s * (0.24 + i * 0.21)
        d.rounded_rectangle([x0, y, x0 + s * w, y + h], radius=int(h / 2), fill=(45, 212, 191))
    r = s * 0.11
    cx, cy = s * 0.76, s * 0.30
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(250, 204, 21))
    return im


def shield(s):
    """Blue shield with a white rising arrow: careful, guarded quoting."""
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    pts = [(s * 0.5, s * 0.04), (s * 0.92, s * 0.18), (s * 0.86, s * 0.62), (s * 0.5, s * 0.96),
           (s * 0.14, s * 0.62), (s * 0.08, s * 0.18)]
    d.polygon(pts, fill=(37, 99, 235))
    lw = max(2, int(s * 0.09))
    line = [(s * 0.26, s * 0.62), (s * 0.44, s * 0.45), (s * 0.56, s * 0.55), (s * 0.74, s * 0.33)]
    d.line(line, fill=(255, 255, 255), width=lw, joint="curve")
    d.polygon([(s * 0.80, s * 0.26), (s * 0.80, s * 0.44), (s * 0.63, s * 0.30)], fill=(255, 255, 255))
    return im


def pulse(s):
    """Dark round badge with green signal arcs around a dot: the bot is live and listening."""
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.ellipse([0, 0, s - 1, s - 1], fill=(24, 24, 27))
    c, lw = s / 2, max(2, int(s * 0.07))
    for r in (0.22, 0.34):
        R = s * r
        d.arc([c - R, c - R, c + R, c + R], 200, 340, fill=(74, 222, 128), width=lw)
        d.arc([c - R, c - R, c + R, c + R], 20, 160, fill=(74, 222, 128), width=lw)
    R = s * 0.10
    d.ellipse([c - R, c - R, c + R, c + R], fill=(74, 222, 128))
    return im


DESIGNS = {"coin": coin, "ladder": ladder, "shield": shield, "pulse": pulse}


def image(size=64, name=None):
    """The icon at `size` px (drawn 4x bigger, then shrunk, for smooth edges)."""
    big = DESIGNS[name or CHOSEN](size * 4)
    return big.resize((size, size), Image.LANCZOS)


def write_ico(path, name=None):
    image(256, name).save(path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128),
                                       (256, 256)])


def preview(path):
    names = list(DESIGNS)
    cell = 300
    sheet = Image.new("RGB", (cell * len(names), cell), (243, 244, 246))
    d = ImageDraw.Draw(sheet)
    for i, n in enumerate(names):
        x = i * cell
        sheet.paste(image(160, n), (x + 70, 30), image(160, n))
        for j, sz in enumerate((16, 24, 32, 48)):
            sheet.paste(image(sz, n), (x + 40 + j * 60, 220 - sz // 2), image(sz, n))
        d.text((x + 12, 270), f"{i + 1}. {n}", fill=(17, 24, 39))
    sheet.save(path)


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "icon_preview.png"
    (write_ico if out.lower().endswith(".ico") else preview)(out)
    print("wrote", out)
