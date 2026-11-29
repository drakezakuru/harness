"""Pure local icon geometry adapted from vibecode-channel/scripts/make_emoji_pack.py.
No source bootstrap or filesystem output is executed. Rendering returns bytes.
"""

import io
import math

from PIL import Image, ImageDraw, ImageFilter, ImageFont

S = 400

FINAL = 100

FONT_MONO = "/usr/share/fonts/TTF/DejaVuSansMono-Bold.ttf"

FONT_BOLD = "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf"

CYAN = (34, 211, 238)

LIME = (163, 230, 53)

VIOLET = (167, 139, 250)

PINK = (244, 114, 182)

AMBER = (251, 191, 36)

RED = (248, 113, 113)

GREEN = (74, 222, 128)

BLUE = (96, 165, 250)

WHITE = (229, 231, 235)


def canvas():
    return Image.new("RGBA", (S, S), (0, 0, 0, 0))


def text_glyph(d, txt, color, size=190, font=FONT_MONO, dy=0):
    try:
        f = ImageFont.truetype(font, size)
    except OSError:
        f = ImageFont.load_default(size=size)
    box = d.textbbox((0, 0), txt, font=f)
    x = (S - (box[2] - box[0])) / 2 - box[0]
    y = (S - (box[3] - box[1])) / 2 - box[1] + dy
    d.text((x, y), txt, font=f, fill=color + (255,))


def rounded(d, box, r, fill=None, outline=None, width=0):
    d.rounded_rectangle(box, radius=r, fill=fill, outline=outline, width=width)


def icon_terminal(d):
    rounded(d, (60, 90, 340, 310), 40, outline=CYAN + (255,), width=14)
    d.line([(110, 160), (160, 200), (110, 240)], fill=CYAN + (255,), width=16, joint="curve")
    d.line([(190, 250), (280, 250)], fill=LIME + (255,), width=16)


def icon_braces(d):
    text_glyph(d, "{}", VIOLET, 200, FONT_MONO)


def icon_slash(d):
    text_glyph(d, "</>", CYAN, 165, FONT_MONO)


def icon_bug(d):
    d.ellipse((140, 150, 260, 280), fill=GREEN + (255,))
    d.line([(170, 140), (150, 90)], fill=GREEN + (255,), width=14)
    d.line([(230, 140), (250, 90)], fill=GREEN + (255,), width=14)
    for y in (180, 215, 250):
        d.line([(120, y), (155, y)], fill=GREEN + (255,), width=12)
        d.line([(245, y), (280, y)], fill=GREEN + (255,), width=12)
    d.ellipse((172, 178, 200, 206), fill=(0, 0, 0, 255))
    d.ellipse((200, 178, 228, 206), fill=(0, 0, 0, 255))


def icon_rocket(d):
    d.polygon([(200, 70), (250, 180), (150, 180)], fill=WHITE + (255,))
    d.polygon([(150, 180), (250, 180), (200, 290)], fill=RED + (255,))
    d.ellipse((176, 130, 224, 178), fill=CYAN + (255,))
    d.polygon([(140, 185), (150, 240), (175, 200)], fill=AMBER + (255,))
    d.polygon([(260, 185), (250, 240), (225, 200)], fill=AMBER + (255,))


def icon_bolt(d):
    d.polygon(
        [(230, 70), (140, 220), (195, 220), (170, 330), (265, 175), (207, 175)], fill=AMBER + (255,)
    )


def icon_sparkle(d):
    def star(cx, cy, r, color, k=0.32):
        pts = []
        for i in range(8):
            ang = math.pi / 4 * i
            rad = r if i % 2 == 0 else r * k
            pts.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
        d.polygon(pts, fill=color + (255,))

    star(200, 200, 120, CYAN)
    star(300, 110, 55, PINK)


def icon_package(d):
    rounded(d, (95, 130, 305, 320), 26, fill=None, outline=AMBER + (255,), width=14)
    d.line([(95, 195), (305, 195)], fill=AMBER + (255,), width=14)
    d.line([(200, 130), (200, 195)], fill=AMBER + (255,), width=14)
    d.line([(170, 240), (230, 240)], fill=LIME + (255,), width=14)


def icon_warning(d):
    d.polygon([(200, 80), (330, 320), (70, 320)], outline=RED + (255,), width=16)
    d.line([(200, 150), (200, 240)], fill=RED + (255,), width=18)
    d.ellipse((192, 265, 208, 281), fill=RED + (255,))


def icon_git_branch(d):
    d.line([(150, 110), (150, 300)], fill=WHITE + (255,), width=14)
    d.line([(150, 180), (250, 180), (250, 300)], fill=CYAN + (255,), width=14)
    for cx, cy, c in ((150, 100, WHITE), (250, 100, CYAN), (150, 310, WHITE), (250, 310, CYAN)):
        d.ellipse((cx - 22, cy - 22, cx + 22, cy + 22), fill=c + (255,))


def icon_merge(d):
    d.line([(120, 120), (190, 200), (280, 200)], fill=LIME + (255,), width=16, joint="curve")
    d.line([(120, 290), (190, 210), (280, 210)], fill=CYAN + (255,), width=16, joint="curve")
    d.ellipse((105, 105, 135, 135), fill=LIME + (255,))
    d.ellipse((105, 275, 135, 305), fill=CYAN + (255,))
    d.polygon([(280, 175), (330, 205), (280, 235)], fill=VIOLET + (255,))


def icon_coffee(d):
    rounded(d, (110, 170, 270, 310), 24, fill=WHITE + (255,))
    d.arc((250, 190, 330, 270), -70, 70, fill=AMBER + (255,), width=14)
    d.line([(95, 320), (300, 320)], fill=AMBER + (255,), width=14)
    d.line([(150, 140), (150, 100)], fill=WHITE + (255,), width=10)
    d.line([(200, 140), (200, 90)], fill=WHITE + (255,), width=10)


def icon_fire(d):
    d.polygon(
        [(200, 70), (270, 190), (240, 200), (285, 330), (115, 330), (160, 200), (130, 190)],
        fill=RED + (255,),
    )
    d.polygon([(200, 180), (240, 250), (160, 250)], fill=AMBER + (255,))


def icon_heart(d):
    d.ellipse((100, 120, 210, 230), fill=PINK + (255,))
    d.ellipse((190, 120, 300, 230), fill=PINK + (255,))
    d.polygon([(95, 190), (305, 190), (200, 330)], fill=PINK + (255,))


def icon_cpu(d):
    rounded(d, (120, 120, 280, 280), 26, fill=None, outline=CYAN + (255,), width=14)
    rounded(d, (170, 170, 230, 230), 12, fill=CYAN + (255,))
    for p in (150, 200, 250):
        d.line([(p, 90), (p, 120)], fill=CYAN + (255,), width=10)
        d.line([(p, 280), (p, 310)], fill=CYAN + (255,), width=10)
        d.line([(90, p), (120, p)], fill=CYAN + (255,), width=10)
        d.line([(280, p), (310, p)], fill=CYAN + (255,), width=10)


def icon_deploy(d):
    d.ellipse((105, 200, 195, 290), fill=BLUE + (255,))
    d.ellipse((165, 160, 285, 280), fill=BLUE + (255,))
    d.ellipse((240, 210, 320, 290), fill=BLUE + (255,))
    d.rectangle((105, 245, 320, 292), fill=BLUE + (255,))
    d.line([(210, 150), (210, 60)], fill=LIME + (255,), width=16)
    d.polygon([(190, 80), (230, 80), (210, 40)], fill=LIME + (255,))


def icon_lock(d):
    rounded(d, (120, 190, 280, 330), 24, fill=AMBER + (255,))
    d.arc((140, 90, 260, 230), 180, 360, fill=AMBER + (255,), width=22)
    d.ellipse((192, 240, 208, 256), fill=(0, 0, 0, 255))
    d.line([(200, 250), (200, 290)], fill=(0, 0, 0, 255), width=10)


def icon_check(d):
    d.ellipse((80, 80, 320, 320), outline=GREEN + (255,), width=18)
    d.line([(135, 205), (185, 255), (270, 150)], fill=GREEN + (255,), width=22, joint="curve")


def icon_cross(d):
    d.ellipse((80, 80, 320, 320), outline=RED + (255,), width=18)
    d.line([(150, 150), (250, 250)], fill=RED + (255,), width=22)
    d.line([(250, 150), (150, 250)], fill=RED + (255,), width=22)


def icon_chart(d):
    for x, h, c in ((120, 100, BLUE), (175, 160, CYAN), (230, 220, LIME)):
        rounded(d, (x, 330 - h, x + 40, 330), 10, fill=c + (255,))
    d.line([(100, 340), (310, 340)], fill=WHITE + (255,), width=12)


def icon_brain(d):
    d.ellipse((110, 110, 230, 230), fill=PINK + (255,))
    d.ellipse((170, 110, 290, 230), fill=PINK + (255,))
    d.ellipse((110, 170, 230, 290), fill=PINK + (255,))
    d.ellipse((170, 170, 290, 290), fill=PINK + (255,))
    d.line([(200, 130), (200, 280)], fill=(0, 0, 0, 60), width=8)


ICONS = [
    ("01_terminal", icon_terminal),
    ("02_braces", icon_braces),
    ("03_slashcode", icon_slash),
    ("04_bug", icon_bug),
    ("05_rocket", icon_rocket),
    ("06_bolt", icon_bolt),
    ("07_sparkle", icon_sparkle),
    ("08_package", icon_package),
    ("09_warning", icon_warning),
    ("10_gitbranch", icon_git_branch),
    ("11_merge", icon_merge),
    ("12_coffee", icon_coffee),
    ("13_fire", icon_fire),
    ("14_heart", icon_heart),
    ("15_cpu", icon_cpu),
    ("16_deploy", icon_deploy),
    ("17_lock", icon_lock),
    ("18_check", icon_check),
    ("19_cross", icon_cross),
    ("20_chart", icon_chart),
    ("21_brain", icon_brain),
]

ALIAS = {
    "01_terminal": "🖥",
    "02_braces": "🧩",
    "03_slashcode": "👨‍💻",
    "04_bug": "🐞",
    "05_rocket": "🚀",
    "06_bolt": "⚡",
    "07_sparkle": "✨",
    "08_package": "📦",
    "09_warning": "⚠️",
    "10_gitbranch": "🌿",
    "11_merge": "🔀",
    "12_coffee": "☕",
    "13_fire": "🔥",
    "14_heart": "❤️",
    "15_cpu": "🧠",
    "16_deploy": "☁️",
    "17_lock": "🔒",
    "18_check": "✅",
    "19_cross": "❌",
    "20_chart": "📈",
    "21_brain": "🤖",
}


def render(name):
    fn = dict(ICONS)[name]
    base, glow = canvas(), canvas()
    fn(ImageDraw.Draw(glow))
    glow = glow.filter(ImageFilter.GaussianBlur(10))
    glow.putalpha(glow.getchannel("A").point(lambda a: int(a * 0.55)))
    fn(ImageDraw.Draw(base))
    result = Image.alpha_composite(glow, base).resize((FINAL, FINAL), Image.Resampling.LANCZOS)
    output = io.BytesIO()
    result.save(output, format="PNG")
    return output.getvalue()


def preview_sheet():
    sheet = Image.new("RGBA", (840, 360), (13, 17, 27, 255))
    for i, (name, _) in enumerate(ICONS):
        with Image.open(io.BytesIO(render(name))) as image:
            sheet.alpha_composite(image, ((i % 7) * 120 + 10, (i // 7) * 120 + 10))
    output = io.BytesIO()
    sheet.save(output, format="PNG")
    return output.getvalue()
