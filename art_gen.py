"""Fast offline Pillow art generator for H.U.E. (<1s crisp PNG -> opens straight in MS Paint!).

Instead of dragging a 1px mouse cursor pixel-by-pixel, generate rich layered art with
gradients, shading, glowing accents, and clean outlines, save to `hue-ai/notes/`, and open
it in MS Paint so the user can view or keep painting on top of it.
"""
import math
import os
import random
import re
import subprocess
import time

from PIL import Image, ImageDraw, ImageFilter, ImageFont

import rag

W, H = 1024, 768


def _gradient_bg(top_rgb, bot_rgb, w=W, h=H) -> Image.Image:
    base = Image.new("RGB", (w, h), top_rgb)
    px = base.load()
    for y in range(h):
        t = y / max(1, h - 1)
        r = int(top_rgb[0] + (bot_rgb[0] - top_rgb[0]) * t)
        g = int(top_rgb[1] + (bot_rgb[1] - top_rgb[1]) * t)
        b = int(top_rgb[2] + (bot_rgb[2] - top_rgb[2]) * t)
        for x in range(w):
            px[x, y] = (r, g, b)
    return base


def _add_glow(img: Image.Image, draw_fn, radius: int = 18) -> Image.Image:
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw_fn(ImageDraw.Draw(layer))
    blurred = layer.filter(ImageFilter.GaussianBlur(radius=radius))
    out = img.convert("RGBA")
    out = Image.alpha_composite(out, blurred)
    out = Image.alpha_composite(out, layer)
    return out.convert("RGB")


def _draw_stars(d: ImageDraw.ImageDraw, count: int = 90, max_y: int = 440, seed: int = 42):
    rng = random.Random(seed)
    for _ in range(count):
        x = rng.randint(10, W - 10)
        y = rng.randint(10, max_y)
        r = rng.choice((1, 1, 2, 2, 3))
        b = rng.randint(175, 255)
        d.ellipse((x - r, y - r, x + r, y + r), fill=(b, b, min(255, b + 15)))


def _scene_robot(seed: int) -> Image.Image:
    img = _gradient_bg((12, 18, 36), (26, 40, 68))
    d = ImageDraw.Draw(img)
    _draw_stars(d, 70, 560, seed)
    # Soft studio floor
    d.rectangle((0, 610, W, H), fill=(18, 25, 42))
    d.ellipse((320, 615, 704, 675), fill=(8, 12, 22))
    # Subtle grid lines
    for gx in range(0, W + 1, 64):
        d.line((gx, 610, gx + (gx - W // 2) // 3, H), fill=(30, 56, 86), width=2)
    for gy in (635, 668, 708, 754):
        d.line((0, gy, W, gy), fill=(30, 56, 86), width=2)

    cx = W // 2
    # Shadowed legs
    for side in (-1, 1):
        lx = cx + side * 66
        d.rounded_rectangle((lx - 28, 495, lx + 28, 618), radius=14, fill=(72, 86, 110), outline=(140, 175, 215), width=4)
        d.rounded_rectangle((lx - 38, 600, lx + 38, 640), radius=16, fill=(45, 58, 78), outline=(34, 211, 238), width=3)
    # Arms
    for side in (-1, 1):
        ax = cx + side * 165
        d.rounded_rectangle((ax - 26, 330, ax + 26, 470), radius=18, fill=(76, 92, 118), outline=(160, 195, 230), width=4)
        d.ellipse((ax - 28, 308, ax + 28, 358), fill=(52, 66, 88), outline=(34, 211, 238), width=4)
        # Claw hand
        d.arc((ax - 28, 456, ax + 28, 514), start=130, end=410, fill=(34, 211, 238), width=8)
    # Torso
    d.rounded_rectangle((cx - 128, 290, cx + 128, 510), radius=34, fill=(64, 80, 108), outline=(170, 205, 235), width=5)
    d.rounded_rectangle((cx - 90, 326, cx + 90, 446), radius=22, fill=(22, 32, 52), outline=(34, 211, 238), width=3)
    # Antenna
    d.line((cx, 128, cx, 66), fill=(180, 205, 230), width=7)
    # Head
    d.rounded_rectangle((cx - 112, 122, cx + 112, 278), radius=40, fill=(84, 102, 134), outline=(190, 220, 245), width=5)
    d.rounded_rectangle((cx - 88, 150, cx + 88, 242), radius=26, fill=(14, 22, 38), outline=(34, 211, 238), width=3)
    # Neck
    d.rectangle((cx - 30, 274, cx + 30, 296), fill=(48, 60, 82))

    # Glowing eyes, chest core, antenna orb, equalizer bars
    def glow(g):
        g.ellipse((cx - 18, 46, cx + 18, 82), fill=(34, 211, 238, 255))
        g.ellipse((cx - 56, 174, cx - 22, 208), fill=(34, 211, 238, 255))
        g.ellipse((cx + 22, 174, cx + 56, 208), fill=(34, 211, 238, 255))
        g.rounded_rectangle((cx - 36, 220, cx + 36, 230), radius=5, fill=(63, 185, 80, 255))
        g.ellipse((cx - 40, 346, cx + 40, 426), fill=(34, 211, 238, 220))
        g.ellipse((cx - 20, 366, cx + 20, 406), fill=(224, 252, 255, 255))
        for i, h_bar in enumerate((18, 34, 26, 42, 20)):
            bx = cx - 44 + i * 22
            g.rounded_rectangle((bx - 6, 492 - h_bar, bx + 6, 492), radius=3, fill=(245, 158, 11, 255))

    return _add_glow(img, glow, radius=14)


def _scene_synthwave(seed: int) -> Image.Image:
    img = _gradient_bg((18, 8, 44), (168, 44, 112))
    d = ImageDraw.Draw(img)
    _draw_stars(d, 110, 360, seed)
    cx = W // 2
    # Sun glow
    def sun_glow(g):
        g.ellipse((cx - 155, 150, cx + 155, 460), fill=(255, 140, 45, 255))
    img = _add_glow(img, sun_glow, radius=26)
    d = ImageDraw.Draw(img)
    # Stripes across lower half of sun
    for y_s in (300, 326, 352, 376, 400, 424):
        d.rectangle((cx - 170, y_s, cx + 170, y_s + int((y_s - 280) / 14) + 5), fill=(76, 20, 74))
    # Mountains silhouette
    pts_left = [(0, 450), (140, 315), (275, 390), (410, 295), (560, 450)]
    pts_right = [(460, 450), (630, 300), (775, 375), (900, 285), (1024, 450)]
    d.polygon(pts_left, fill=(20, 12, 46), outline=(236, 72, 153))
    d.polygon(pts_right, fill=(26, 14, 54), outline=(34, 211, 238))
    # Perspective neon grid floor
    d.rectangle((0, 450, W, H), fill=(12, 8, 30))
    def grid_glow(g):
        g.line((0, 450, W, 450), fill=(244, 114, 182, 255), width=4)
        for i in range(-12, 13):
            g.line((cx + i * 26, 450, cx + i * 160, H), fill=(34, 211, 238, 220), width=2)
        y = 468
        step = 18
        while y < H:
            g.line((0, y, W, y), fill=(236, 72, 153, 210), width=2)
            y += step
            step = int(step * 1.24) + 2
    return _add_glow(img, grid_glow, radius=8)


def _scene_castle(seed: int) -> Image.Image:
    img = _gradient_bg((18, 26, 58), (82, 62, 108))
    d = ImageDraw.Draw(img)
    _draw_stars(d, 95, 420, seed)
    # Moon
    def moon_glow(g):
        g.ellipse((745, 78, 865, 198), fill=(248, 240, 198, 255))
    img = _add_glow(img, moon_glow, radius=24)
    d = ImageDraw.Draw(img)
    # Hills
    d.ellipse((-120, 490, 620, 860), fill=(24, 34, 48))
    d.ellipse((380, 470, 1180, 860), fill=(18, 28, 42))
    # Keep & towers
    stone = (46, 52, 72)
    outline = (110, 125, 160)
    for tx, ty, tw in ((270, 320, 90), (664, 320, 90), (430, 220, 164)):
        d.rectangle((tx, ty, tx + tw, 600), fill=stone, outline=outline, width=3)
        # Roof spire
        d.polygon([(tx - 16, ty), (tx + tw // 2, ty - 110), (tx + tw + 16, ty)], fill=(38, 30, 64), outline=(145, 120, 190))
    # Main wall
    d.rectangle((350, 385, 674, 600), fill=(38, 44, 62), outline=outline, width=3)
    for bx in range(350, 674, 32):
        d.rectangle((bx, 366, bx + 18, 388), fill=(38, 44, 62))
    # Arch gate
    d.rounded_rectangle((468, 495, 556, 600), radius=42, fill=(14, 16, 26), outline=(130, 145, 175), width=3)
    # Glowing warm windows
    def win_glow(g):
        for wx, wy in ((306, 380), (700, 380), (470, 295), (534, 295), (502, 420)):
            g.rounded_rectangle((wx - 10, wy, wx + 10, wy + 28), radius=8, fill=(255, 200, 92, 255))
    return _add_glow(img, win_glow, radius=10)


def _scene_cat(seed: int) -> Image.Image:
    img = _gradient_bg((28, 22, 48), (64, 42, 82))
    d = ImageDraw.Draw(img)
    _draw_stars(d, 55, 420, seed)
    cx, cy = W // 2, 420
    fur = (30, 32, 44)
    # Ears
    d.polygon([(cx - 148, cy - 110), (cx - 195, cy - 265), (cx - 48, cy - 178)], fill=fur, outline=(180, 160, 220))
    d.polygon([(cx - 132, cy - 130), (cx - 168, cy - 230), (cx - 72, cy - 170)], fill=(214, 118, 152))
    d.polygon([(cx + 148, cy - 110), (cx + 195, cy - 265), (cx + 48, cy - 178)], fill=fur, outline=(180, 160, 220))
    d.polygon([(cx + 132, cy - 130), (cx + 168, cy - 230), (cx + 72, cy - 170)], fill=(214, 118, 152))
    # Tail
    d.arc((cx + 95, cy + 40, cx + 320, cy + 280), start=220, end=70, fill=fur, width=38)
    # Body + Head
    d.ellipse((cx - 150, cy + 60, cx + 150, cy + 320), fill=fur, outline=(140, 130, 175), width=4)
    d.ellipse((cx - 175, cy - 185, cx + 175, cy + 125), fill=fur, outline=(180, 160, 220), width=4)
    # Whiskers & nose
    d.polygon([(cx - 16, cy + 10), (cx + 16, cy + 10), (cx, cy + 28)], fill=(244, 148, 178))
    d.arc((cx - 42, cy + 18, cx, cy + 56), start=0, end=170, fill=(230, 220, 240), width=4)
    d.arc((cx, cy + 18, cx + 42, cy + 56), start=10, end=180, fill=(230, 220, 240), width=4)
    for dy in (-6, 12, 30):
        d.line((cx - 75, cy + dy + 16, cx - 220, cy + dy + 2), fill=(210, 210, 230), width=3)
        d.line((cx + 75, cy + dy + 16, cx + 220, cy + dy + 2), fill=(210, 210, 230), width=3)
    # Glowing eyes
    def eye_glow(g):
        g.ellipse((cx - 108, cy - 72, cx - 34, cy - 8), fill=(163, 230, 53, 255))
        g.ellipse((cx + 34, cy - 72, cx + 108, cy - 8), fill=(163, 230, 53, 255))
    img = _add_glow(img, eye_glow, radius=14)
    d = ImageDraw.Draw(img)
    d.ellipse((cx - 78, cy - 66, cx - 60, cy - 14), fill=(12, 16, 20))
    d.ellipse((cx + 60, cy - 66, cx + 78, cy - 14), fill=(12, 16, 20))
    return img


def _scene_space(seed: int) -> Image.Image:
    img = _gradient_bg((6, 10, 26), (18, 22, 56))
    d = ImageDraw.Draw(img)
    _draw_stars(d, 150, H - 20, seed)
    # Ringed planet
    d.ellipse((110, 120, 320, 330), fill=(96, 72, 168), outline=(170, 145, 245), width=3)
    d.arc((55, 195, 375, 285), start=340, end=205, fill=(34, 211, 238), width=10)
    # Rocket body
    cx, cy = 620, 370
    def flame(g):
        g.polygon([(cx - 32, cy + 125), (cx + 32, cy + 125), (cx, cy + 265)], fill=(255, 130, 30, 255))
        g.polygon([(cx - 16, cy + 125), (cx + 16, cy + 125), (cx, cy + 215)], fill=(255, 235, 120, 255))
    img = _add_glow(img, flame, radius=20)
    d = ImageDraw.Draw(img)
    d.polygon([(cx - 58, cy + 60), (cx - 118, cy + 145), (cx - 40, cy + 125)], fill=(220, 62, 86))
    d.polygon([(cx + 58, cy + 60), (cx + 118, cy + 145), (cx + 40, cy + 125)], fill=(220, 62, 86))
    d.ellipse((cx - 58, cy - 170, cx + 58, cy + 140), fill=(226, 232, 240), outline=(100, 116, 139), width=4)
    d.polygon([(cx - 40, cy - 105), (cx, cy - 195), (cx + 40, cy - 105)], fill=(220, 62, 86))
    d.ellipse((cx - 28, cy - 60, cx + 28, cy - 4), fill=(34, 211, 238), outline=(51, 65, 85), width=5)
    return img


def _scene_abstract(prompt: str, seed: int) -> Image.Image:
    rng = random.Random(seed)
    img = _gradient_bg((10, 14, 30), (34, 16, 56))
    palette = [(34, 211, 238, 220), (236, 72, 153, 210), (167, 139, 250, 210), (245, 158, 11, 220), (63, 185, 80, 210)]

    def shapes(g):
        for _ in range(18):
            col = rng.choice(palette)
            cx = rng.randint(120, W - 120)
            cy = rng.randint(100, H - 100)
            r = rng.randint(36, 135)
            kind = rng.choice(("ring", "poly", "tri"))
            if kind == "ring":
                g.ellipse((cx - r, cy - r, cx + r, cy + r), outline=col, width=rng.randint(3, 8))
            elif kind == "tri":
                pts = [(cx + int(r * math.cos(a)), cy + int(r * math.sin(a))) for a in (0.2, 2.3, 4.4)]
                g.polygon(pts, outline=col, width=5)
            else:
                pts = [(cx + int(r * math.cos(2 * math.pi * k / 6 + 0.5)), cy + int(r * math.sin(2 * math.pi * k / 6 + 0.5))) for k in range(6)]
                g.polygon(pts, outline=col, width=4)

    img = _add_glow(img, shapes, radius=14)
    if prompt:
        d = ImageDraw.Draw(img)
        try:
            font = ImageFont.truetype("segoeui.ttf", 28)
        except Exception:
            font = ImageFont.load_default()
        label = prompt.strip()[:42]
        d.text((34, H - 54), label, fill=(220, 235, 255), font=font)
    return img


SUPPORTED_SCENES = ("robot", "synthwave/sunset", "castle", "cat", "space/rocket", "abstract/geometric")


def generate(prompt: str, open_in_paint: bool = True) -> dict:
    """Generate a crisp 1024x768 PNG from `prompt`, save to notes/, and open in MS Paint.

    Only generates built-in vector scenes instead of silently dumping random shapes
    for unrelated subjects (e.g. 'monkey') and letting the LLM pretend it drew them.
    """
    low = (prompt or "").strip().lower()
    seed = int(time.time() * 1000) & 0xFFFF
    if any(k in low for k in ("robot", "bot", "mech", "cyborg")):
        img, theme = _scene_robot(seed), "robot"
    elif any(k in low for k in ("sunset", "synthwave", "retrowave", "horizon", "mountain")):
        img, theme = _scene_synthwave(seed), "synthwave"
    elif any(k in low for k in ("castle", "tower", "fort", "medieval", "moon")):
        img, theme = _scene_castle(seed), "castle"
    elif any(k in low for k in ("cat", "kitten", "kitty", "neko")):
        img, theme = _scene_cat(seed), "cat"
    elif any(k in low for k in ("space", "rocket", "planet", "galaxy", "star", "cosmos")):
        img, theme = _scene_space(seed), "space"
    elif any(k in low for k in ("abstract", "geometric", "neon", "pattern", "shapes", "wallpaper", "cool")):
        img, theme = _scene_abstract(prompt, seed), "abstract"
    else:
        return {
            "ok": False,
            "path": "",
            "file": "",
            "theme": "unsupported",
            "supported": list(SUPPORTED_SCENES),
            "size": (0, 0),
            "opened": False,
        }

    os.makedirs(rag.NOTES_DIR, exist_ok=True)
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", low).strip("_")[:28] or theme
    fn = f"art_{slug}.png"
    path = os.path.join(rag.NOTES_DIR, fn)
    img.save(path, format="PNG")

    opened = False
    if open_in_paint:
        paint_exe = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WindowsApps\mspaint.exe")
        if os.path.exists(paint_exe):
            try:
                subprocess.Popen([paint_exe, path], creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
                opened = True
            except OSError:
                try:
                    os.startfile(path)
                    opened = True
                except Exception:
                    pass
        else:
            try:
                os.startfile(path)
                opened = True
            except Exception:
                pass

    return {"ok": True, "path": path, "file": fn, "theme": theme, "size": img.size, "opened": opened}
