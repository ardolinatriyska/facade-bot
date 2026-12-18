"""Telegram-sized PNGs. Renderer has no bot, spreadsheet or network dependencies."""
from functools import lru_cache
from io import BytesIO
from math import cos, sin, pi
from pathlib import Path
from decimal import Decimal, ROUND_HALF_UP

from PIL import Image, ImageDraw, ImageFont

from weather_data import ALADIN, ICON, GEM, LICENSE, SOURCE, WORK

W, H = 1440, 1584
INK, PANEL, BAND = "#101C28", "#192C3B", "#183D44"
WHITE, MUTE, LINE = "#F6FAFF", "#BED1E0", "#37505F"
MINT, CORAL, SKY, GOLD = "#65F0C6", "#FFAA78", "#7DCCFF", "#FFCF5F"
DOW = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд")


@lru_cache(maxsize=96)
def font(size, weight):
    f = ImageFont.truetype(str(Path(__file__).with_name("weather_assets") / "Manrope.ttf"), size)
    f.set_variation_by_axes([weight])
    return f


def label(d, x, y, s, size, color=WHITE, align="l", weight=700, limit=None):
    f = font(size, weight)
    if limit and f.getlength(s) > limit:
        f = font(int(size * limit / f.getlength(s)), weight)
    d.text((x, y), s, font=f, fill=color, anchor=align + "m")


def number(v, temp=False):
    rounded = Decimal(str(v)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    s = str(rounded or 0).removesuffix(".0").replace(".", ",").replace("-", "−")
    return s + ("°" if temp else "")


def symbol(d, x, y, kind, size):
    # Original line pictograms, rendered at twice their final resolution.
    a = Image.new("RGBA", (200, 200))
    p = ImageDraw.Draw(a)
    def stroke(points, fill, width=10):
        p.line(points, fill=fill, width=width, joint="curve")
        for i, j in (points[0], points[-1]):
            p.ellipse((i-width/2, j-width/2, i+width/2, j+width/2), fill=fill)
    if kind == "wind":
        for left, end, base, r, sign in [(26, 103, 75, 24, -1), (13, 151, 109, 26, -1),
                                        (41, 114, 143, 19, 1)]:
            pts = [(left, base)]
            for k in range(31):
                t = pi * 1.45 * k / 30
                pts.append((end+r*sin(t), base+sign*r*(1-cos(t))))
            stroke(pts, CORAL, 12)
    elif kind == "dry" or kind == "drop":
        p.polygon([(100, 16), (46, 98), (154, 98)], SKY)
        p.ellipse((42, 75, 158, 188), fill=SKY)
        p.arc((66, 90, 147, 164), 105, 172, WHITE, 10)
        if kind == "dry":
            stroke([(26, 38), (176, 185)], INK, 25)
            stroke([(26, 38), (176, 185)], WHITE, 11)
    else:
        if kind in ("sun", "part"):
            cx, cy, r = (100, 100, 46) if kind == "sun" else (70, 76, 35)
            p.ellipse((cx-r, cy-r, cx+r, cy+r), fill=GOLD)
            for i in range(8):
                t = i*pi/4
                stroke([(cx+k*cos(t), cy+k*sin(t)) for k in (r+17, r+33)], GOLD)
        if kind in ("part", "cloud", "rain"):
            b = 140 if kind == "rain" else 165
            for cx, r in ((50, 33), (103, 50), (155, 32)):
                p.ellipse((cx-r, b-2*r, cx+r, b), fill=WHITE)
            p.rectangle((50, b-48, 155, b), fill=WHITE)
            p.rounded_rectangle((34, b-22, 170, b-9), radius=7, fill="#BEDBEC")
            if kind == "rain":
                for cx in (63, 105, 147):
                    stroke([(cx, 156), (cx-10, 182)], SKY, 12)
    pic = a.resize((size, size), Image.Resampling.LANCZOS)
    d._image.paste(pic, (int(x-size/2), int(y-size/2)), pic)


def frame(title, dates, stamp):
    image = Image.new("RGB", (W, H), INK)
    d = ImageDraw.Draw(image)
    for i in range(3):
        x = 44 + i * 15
        d.polygon([(x, 65), (x+10, 65), (x+10, 42-i*6), (x, 48-i*6)], fill=MINT)
    label(d, 102, 49, "РАХУЙ", 32, MINT, weight=800)
    label(d, 256, 49, "Винники  /  Львівська область  /  Проста, 1А", 30, MUTE)
    label(d, 1396, 49, f"Київ  ·  {stamp:%H:%M}", 30, WHITE, "r")
    label(d, 42, 136, title, 72, WHITE, weight=800)
    label(d, 1396, 141, dates, 36, MINT, "r")
    d.line((44, 204, 1396, 204), fill=LINE, width=2)
    d.line((44, 1404, 1396, 1404), fill=LINE, width=2)
    label(d, 44, 1476, f"Open-Meteo Weather API Database  ·  {SOURCE}", 24, MUTE, limit=955)
    label(d, 1396, 1476, f"Отримано {stamp:%d.%m.%Y о %H:%M}", 24, MUTE, "r")
    label(d, 44, 1510, f"CC BY 4.0  ·  {LICENSE}", 24, MUTE)
    label(d, 1396, 1510, "Обробка: Рахуй", 24, MUTE, "r")
    label(d, 720, 1550, "Прогноз не є дозволом на роботи.", 31, WHITE, "m", 800)
    return image, d


def windows(hours):
    spans = []
    for h in hours:
        if spans and spans[-1][1] == h.at.hour:
            spans[-1][1] += 1
        else:
            spans.append([h.at.hour, h.at.hour + 1])
    return ", ".join(f"{a:02}:00–{b:02}:00" for a, b in spans)


def highlights(d, left, right, wet):
    for x, icon, pair, color in [
        (44, "drop" if wet else "dry", left, SKY), (748, "wind", right, CORAL)
    ]:
        symbol(d, x+43, 294, icon, 88)
        label(d, x+107, 259, pair[0], 31, color, limit=538)
        label(d, x+107, 315, pair[1], 48, WHITE, weight=800, limit=545)
    d.line((709, 243, 709, 343), LINE, 2)


def block(d, top, rows, low, high):
    left, right = 235, 1400
    step = (right-left)/len(rows)
    d.rounded_rectangle((34, top, 1406, top+439), 21, PANEL)
    active = [i for i, h in enumerate(rows) if WORK[0] <= h.at.hour < WORK[1]]
    if active:
        x0, x1 = left+active[0]*step, left+(active[-1]+1)*step
        d.rectangle((x0, top, x1, top+439), fill=BAND)
        d.line((x0, top+2, x1, top+2), fill=MINT, width=6)
        for x in (x0, x1):
            d.line((x, top, x, top+19), MINT, 4)
    for n, (title, color) in enumerate([("Опади, %", SKY), ("Сума, мм", SKY),
                                         ("Вітер, м/с", WHITE), ("Пориви, м/с", CORAL)]):
        y = top + 251 + 53*n
        d.line((51, y-26, 1389, y-26), LINE, 1)
        label(d, 56, y, title, 27, color, limit=173)
    label(d, 56, top+35, "Година", 28, MUTE)
    label(d, 56, top+135, "Темп., °C", 30, GOLD)
    pts = []
    for i, h in enumerate(rows):
        x = round(left + (i+.5)*step)
        active_hour = i in active
        repeated = sum(t.at.hour == h.at.hour for t in rows) > 1
        slot = f"{h.at:%H}" + (("б" if h.at.fold else "а") if repeated else "")
        label(d, x, top+35, slot, 33, MINT if active_hour else MUTE, "m", 800)
        y = round(top + 191 - 77 * (h.temp-low)/(high-low))
        pts.append((x, y))
        label(d, x, y-36, number(h.temp, True), 31, WHITE, "m", 800, step-4)
        for j, (value, color) in enumerate([(h.probability, SKY), (h.mm, SKY),
                                            (h.wind, WHITE), (h.gust, CORAL)]):
            label(d, x, top+251+j*53, number(value), 32,
                  color if value or j > 1 else MUTE, "m", 750, step-6)
    d.line(pts, fill=GOLD, width=6, joint="curve")
    for x, y in pts:
        d.ellipse((x-9, y-9, x+9, y+9), fill=GOLD, outline=INK, width=3)


def today(f):
    image, d = frame("Сьогодні по годинах", f"{DOW[f.fetched.weekday()]}, {f.fetched:%d.%m.%Y}", f.fetched)
    rows = f.hours
    wet = [h for h in rows if h.mm > 0]
    if wet:
        intervals = windows(wet)
        if len(intervals) > 26:
            peak = max(wet, key=lambda h: h.mm)
            rain = (f"Найбільше опадів · {number(peak.mm)} мм", windows([peak]))
        else:
            rain = (f"Опади за добу · {number(sum(h.mm for h in wet))} мм", intervals)
    else:
        rain = ("Опади за добу · 0 мм", "Без опадів" if not any(h.probability for h in rows)
                else f"Шанс до {number(max(h.probability for h in rows))}%")
    peak = max(rows, key=lambda h: h.gust)
    gusts = [h for h in rows if h.gust == peak.gust]
    interval = windows(gusts)
    suffix = " за добу" if all(h.at.timestamp()+3600 <= f.fetched.timestamp() for h in gusts) else ""
    if len(interval) > 26:
        interval = windows([peak]) + " та ін."
    highlights(d, rain, (f"Пік поривів{suffix} · {number(peak.gust)} м/с", interval), wet)
    label(d, 45, 402, f"Робочий проміжок   {WORK[0]:02}:00–{WORK[1]:02}:00", 32, MINT, weight=800)
    note = "Години до поточної — прогноз, не заміри" if len(rows) == 24 else "Час за Києвом  ·  перехід годинника"
    label(d, 1396, 402, note, 26, MUTE, "r")
    low, high = min(h.temp for h in rows), max(h.temp for h in rows)
    for top, half in [(449, 0), (919, 1)]:
        block(d, top, [h for h in rows if h.at.hour//12 == half], low, max(high, low+1))
    label(d, 44, 1440, f"Оновлено за Києвом: ALADIN 2,3 км · {f.updates[ALADIN]:%d.%m %H:%M}    /    Імовірність: ICON-EU EPS · {f.updates[ICON]:%d.%m %H:%M}",
          27, WHITE, limit=1352)
    return image


def week(f):
    days = f.days
    image, d = frame("Наступні 7 днів", f"{days[0].date:%d.%m} – {days[-1].date:%d.%m.%Y}", f.fetched)
    rain, gust = max(days, key=lambda t: t.mm), max(days, key=lambda t: t.gust)
    def day_name(t):
        return f"{DOW[t.date.weekday()]}, {t.date:%d.%m}"
    highlights(d, (f"Найбільше опадів · {number(rain.mm)} мм", day_name(rain)) if rain.mm else
               ("Опади за тиждень · 0 мм", "Без опадів"),
               (f"Пік поривів · {number(gust.gust)} м/с", day_name(gust)), rain.mm)
    d.rounded_rectangle((34, 394, 1406, 1370), 22, PANEL)
    left, step = 231, 166
    low, high = min(t.low for t in days), max(t.high for t in days)
    def level(v):
        return int(875 - 178 * (v-low) / max(1, high-low))
    for y in (608, 968, 1159):
        d.line((55, y, 1386, y), LINE, 2)
    label(d, 56, 472, "День", 32, MUTE)
    label(d, 56, 662, "Макс., °C", 32, GOLD)
    label(d, 56, 921, "Мін., °C", 32, SKY)
    for y, name, unit, color in ((1038, "Опади", "мм / добу", SKY), (1238, "Пориви", "макс., м/с", CORAL)):
        label(d, 56, y, name, 34, color, weight=800)
        label(d, 56, y+49, unit, 28, MUTE)
    for i, t in enumerate(days):
        x = left + step*i + step//2
        d.line((x-step//2, 418, x-step//2, 1346), LINE, 2)
        label(d, x, 449, DOW[t.date.weekday()], 44, WHITE, "m", 800)
        label(d, x, 503, f"{t.date:%d.%m}", 34, MUTE, "m")
        icon = "rain" if t.mm else ("sun" if t.cloud < 25 else "part" if t.cloud < 75 else "cloud")
        symbol(d, x, 559, icon, 81)
        hi, lo = level(t.high), level(t.low)
        d.rounded_rectangle((x-14, hi-9, x+14, lo+9), 13, fill="#629498")
        for y, v, off, color in [(hi, t.high, -45, GOLD), (lo, t.low, 45, SKY)]:
            d.ellipse((x-15, y-15, x+15, y+15), fill=color, outline=PANEL, width=3)
            label(d, x, y+off, number(v, True), 42, color, "m", 800, step-10)
        for y, value, maximum, color in [(1045, t.mm, rain.mm, SKY), (1244, t.gust, gust.gust, CORAL)]:
            label(d, x, y, number(value), 51, WHITE, "m", 800, step-10)
            d.rounded_rectangle((x-56, y+49, x+56, y+62), 6, LINE)
            if value:
                d.rounded_rectangle((x-56, y+49, x-56+max(5, round(112*value/maximum)), y+62), 6, color)
    label(d, 44, 1440, f"Оновлено за Києвом: GEM · {f.updates[GEM]:%d.%m.%Y о %H:%M}    /    Сітка 15 км · прогноз для району об’єкта", 27, WHITE, limit=1352)
    return image


def render(f):
    images = []
    for draw in (today, week):
        stream = BytesIO()
        with draw(f) as img:
            img.save(stream, "PNG")
        images.append(stream.getvalue())
    return tuple(images)


if __name__ == "__main__":
    import sys
    from weather_data import forecast
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for name, data in zip(("vynnyky-today.png", "vynnyky-week.png"), render(forecast())):
        (out / name).write_bytes(data)
