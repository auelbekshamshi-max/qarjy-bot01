"""Пост үшін сурет-карточка жасайды (Pillow). Авторлық құқық мәселесі жоқ: сурет толық бот өзі салады."""
import os

from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
SIZE = 1080
NAVY_TOP = (14, 42, 71)
NAVY_BOTTOM = (7, 22, 40)
GOLD = (242, 183, 5)
WHITE = (255, 255, 255)
MUTED = (160, 178, 198)


def _font(bold, size):
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    for path in (os.path.join(HERE, "fonts", name), f"/usr/share/fonts/truetype/dejavu/{name}"):
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    raise RuntimeError("Қазақ әріптерін қолдайтын шрифт табылмады (fonts/ папкасын тексеріңіз)")


def _wrap(draw, text, font, max_w):
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if draw.textlength(trial, font=font) <= max_w:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def make_card(path, title, kicker="", footer="", source=""):
    img = Image.new("RGB", (SIZE, SIZE), NAVY_TOP)
    d = ImageDraw.Draw(img)
    for y in range(SIZE):  # тік градиент
        k = y / SIZE
        d.line([(0, y), (SIZE, y)], fill=tuple(int(NAVY_TOP[i] + (NAVY_BOTTOM[i] - NAVY_TOP[i]) * k) for i in range(3)))

    m = 90
    d.rectangle([m, 120, m + 120, 130], fill=GOLD)  # алтын сызық
    if kicker:
        d.text((m, 160), kicker.upper(), font=_font(True, 34), fill=GOLD)

    # тақырып: сыйғанша қаріпті кішірейтеміз
    title = " ".join(title.split())
    max_w, max_h = SIZE - 2 * m, 560
    for size in (84, 76, 68, 60, 54, 48, 42):
        font = _font(True, size)
        lines = _wrap(d, title, font, max_w)
        if len(lines) * int(size * 1.25) <= max_h:
            break
    else:  # өте ұзын болса, кесіп тастаймыз
        lines = lines[: max_h // int(size * 1.25)]
        lines[-1] = lines[-1].rstrip(".,;: ") + "…"
    y = 250
    for line in lines:
        d.text((m, y), line, font=font, fill=WHITE)
        y += int(size * 1.25)

    d.line([(m, SIZE - 190), (SIZE - m, SIZE - 190)], fill=(60, 86, 114), width=2)
    if source:
        d.text((m, SIZE - 160), f"Дереккөз: {source}", font=_font(False, 32), fill=MUTED)
    if footer:
        d.text((m, SIZE - 105), footer, font=_font(True, 36), fill=GOLD)

    os.makedirs(os.path.dirname(path), exist_ok=True)
    img.save(path, "JPEG", quality=88, optimize=True)
    return path
