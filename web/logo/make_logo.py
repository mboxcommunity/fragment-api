"""Fragment API logo — fragmented 'F' from three teal shards.
Icon (1024², dark rounded square) + horizontal wordmark.
"""
from PIL import Image, ImageDraw, ImageFont

TEALS = ["#2ec4b6", "#25a99b", "#57d8c9"]
BG = "#0d1117"
WHITE = "#e8edf2"
FONT = "/home/hatch/workspace/zeya-tech/fonts/Montserrat.ttf"
OUT = "/home/hatch/workspace/fragment-api/web/logo"


def font(size, weight="ExtraBold"):
    f = ImageFont.truetype(FONT, size)
    try:
        f.set_variation_by_name(weight)
    except Exception:
        pass
    return f


def shard_f(scale=1.0):
    """The F mark drawn on a transparent layer, ~460x560 box."""
    w, h = int(560 * scale), int(680 * scale)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))

    def bar(bw, bh, x, y, color, angle):
        lay = Image.new("RGBA", (bw + 40, bh + 40), (0, 0, 0, 0))
        d = ImageDraw.Draw(lay)
        d.rounded_rectangle([20, 20, 20 + bw, 20 + bh], radius=int(18 * scale),
                            fill=color)
        lay = lay.rotate(angle, expand=True, resample=Image.BICUBIC)
        img.alpha_composite(lay, (int(x * scale), int(y * scale)))

    s = scale
    bar(int(150 * s), int(560 * s), 30, 40, TEALS[0], 0)          # stem
    bar(int(320 * s), int(140 * s), 165, 30, TEALS[2], -4)        # top arm
    bar(int(250 * s), int(125 * s), 170, 265, TEALS[1], 3)        # mid arm
    return img


def rounded_bg(size, color, radius):
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, size, size], radius=radius, fill=color)
    return img


def make_icon():
    S = 1024
    img = rounded_bg(S, BG, 200)
    mark = shard_f(1.05)
    img.alpha_composite(mark, ((S - mark.width) // 2, (S - mark.height) // 2))
    img.save(f"{OUT}/logo-icon.png")
    print("logo-icon.png", img.size)


def make_wordmark():
    H = 240
    mark = shard_f(0.30)
    f = font(118)
    t1, t2 = "Fragment ", "API"
    tmp = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    w1 = tmp.textlength(t1, font=f)
    w2 = tmp.textlength(t2, font=f)
    W = int(mark.width + 36 + w1 + w2 + 20)
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    img.alpha_composite(mark, (0, (H - mark.height) // 2))
    d = ImageDraw.Draw(img)
    y = (H - 118) // 2 - 8
    x = mark.width + 36
    d.text((x, y), t1, font=f, fill=WHITE)
    d.text((x + w1, y), t2, font=f, fill=TEALS[0])
    img.save(f"{OUT}/logo-wordmark.png")
    print("logo-wordmark.png", img.size)


def make_preview():
    """Icon + wordmark on the site background, for owner review."""
    img = Image.new("RGB", (1100, 760), BG)
    icon = Image.open(f"{OUT}/logo-icon.png").resize((380, 380))
    img.paste(icon, (60, 60), icon)
    wm = Image.open(f"{OUT}/logo-wordmark.png")
    wm.thumbnail((880, 200))
    bg2 = Image.new("RGBA", (940, 220), (19, 25, 34, 255))
    bg2.alpha_composite(wm, ((940 - wm.width) // 2, (220 - wm.height) // 2))
    img.paste(bg2.convert("RGB"), (60, 480))
    img.save(f"{OUT}/logo-preview.png")
    print("logo-preview.png", img.size)


if __name__ == "__main__":
    make_icon()
    make_wordmark()
    make_preview()
