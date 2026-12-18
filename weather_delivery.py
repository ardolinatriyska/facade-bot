"""Read-only forecast delivery. No bot startup, sheet access, or shift state here."""
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from io import BytesIO
import logging
from math import isfinite
from threading import Lock

import requests

from weather_data import ALADIN, ICON, KYIV, SITE, WORK, forecast

LOG = logging.getLogger(__name__)
LICENSE = "https://creativecommons.org/licenses/by/4.0/"
SOURCE = "https://registry.opendata.aws/open-meteo/"
NOTICE = "Прогноз не є дозволом на роботи."
MET_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
NO_DATA = "Винники, Проста, 1А. Свіжих погодних даних немає. Спробуйте пізніше. " + NOTICE


class TextBackup:
    """MET Norway's compact point forecast with conditional requests and expiry."""
    def __init__(self):
        self.lock = Lock()
        self.expires = 0
        self.modified = None
        self.data = None

    def read(self, now):
        with self.lock:
            if now.timestamp() >= self.expires:
                headers = {"User-Agent": "RahuyWeather/1.0 github.com/ardolinatriyska/facade-bot"}
                if self.modified:
                    headers["If-Modified-Since"] = self.modified
                r = requests.get(MET_URL, params={"lat": SITE[0], "lon": SITE[1]},
                                 headers=headers, timeout=6)
                r.raise_for_status()
                if r.status_code != 304:
                    self.data = r.json()["properties"]
                    self.modified = r.headers.get("Last-Modified")
                self.expires = (parsedate_to_datetime(r.headers["Expires"]).timestamp()
                                if "Expires" in r.headers else now.timestamp() + 600)
            return self.data

    def text(self, now, manual):
        data = self.read(now)
        updated = datetime.fromisoformat(data["meta"]["updated_at"].replace("Z", "+00:00")).astimezone(KYIV)
        if not timedelta(0) <= now - updated <= timedelta(hours=12):
            raise ValueError("Stale backup")
        rows = []
        for item in data["timeseries"]:
            t = datetime.fromisoformat(item["time"].replace("Z", "+00:00")).astimezone(KYIV)
            if not _include(now, t, manual):
                continue
            details = item["data"]["instant"]["details"]
            mm = item["data"]["next_1_hours"]["details"]["precipitation_amount"]
            temp, wind = details["air_temperature"], details["wind_speed"]
            if not all(map(isfinite, (temp, wind, mm))) or min(wind, mm) < 0:
                raise ValueError("Invalid backup")
            rows.append(f"{t:%H:%M}  {temp:+.1f} °C · вітер {wind:g} м/с · опади {mm:g} мм")
        if not rows:
            raise ValueError("No backup hours")
        return (f"Винники · Проста, 1А · {now:%d.%m}\n" + "\n".join(rows)
                + f"\nПориви та ймовірність опадів недоступні.\n{NOTICE}\n"
                + f"Оновлено {updated:%d.%m о %H:%M} за Києвом. Адаптовано з MET Norway "
                + f"({MET_URL}), CC BY 4.0 · {LICENSE}")


def _include(now, at, manual):
    if at.date() != now.date():
        return False
    if manual:
        return at.timestamp() >= now.replace(minute=0, second=0, microsecond=0).timestamp()
    return WORK[0] <= at.hour <= WORK[1]


def text_forecast(f, now, manual):
    rows = [
        (f"{h.at:%H:%M}  {h.temp:+.1f} °C · вітер {h.wind:g} м/с · пориви {h.gust:g} м/с · "
         f"опади {h.probability:g}% / {h.mm:g} мм")
        for h in f.hours if _include(now, h.at, manual)
    ]
    if not rows:
        raise ValueError("Missing current day")
    return (f"Винники · Проста, 1А · {now:%d.%m}\n" + "\n".join(rows)
            + f"\n{NOTICE}\nОновлено за Києвом: ALADIN {f.updates[ALADIN]:%d.%m %H:%M}, "
            + f"ICON-EU EPS {f.updates[ICON]:%d.%m %H:%M}.\n"
            + f"Обробка: Рахуй · Open-Meteo {SOURCE} · CC BY 4.0 {LICENSE}")


_backup = TextBackup()


def _photos(f):
    from telebot.types import InputMediaPhoto
    from weather_cards import render

    first, second = render(f)
    caption = (f"Винники · Проста, 1А · {f.fetched:%d.%m.%Y}\n{NOTICE}\n"
               f"Обробка: Рахуй · Open-Meteo {SOURCE} · CC BY 4.0 {LICENSE}")
    photos = []
    for name, png in (("today.png", first), ("week.png", second)):
        if not png.startswith(b"\x89PNG\r\n\x1a\n") or len(png) > 10_000_000:
            raise ValueError("Invalid weather PNG")
        stream = BytesIO(png)
        stream.name = name
        photos.append(InputMediaPhoto(stream, caption=caption if not photos else None))
    return photos


def deliver(bot, chat_id, thread_id, *, manual=False, send_text=None):
    options = {}
    if thread_id and str(thread_id) != "1":
        options["message_thread_id"] = int(thread_id)
    data = None
    try:
        data = forecast()
        images = _photos(data)
        bot.send_media_group(chat_id, images, **options)
        return
    except Exception as error:
        # Do not log request URLs or retry a possibly delivered album.
        LOG.warning("Weather album unavailable: %s", type(error).__name__)
    now = datetime.now(KYIV)
    try:
        if data is not None and data.fetched.date() == now.date():
            text = text_forecast(data, now, manual)
        else:
            text = _backup.text(now, manual)
    except Exception as error:
        LOG.warning("Weather text unavailable: %s", type(error).__name__)
        text = NO_DATA
    if send_text is not None:
        send_text(text)
    else:
        bot.send_message(chat_id, text, disable_web_page_preview=True, **options)
