"""Read the Vynnyky site cells directly from Open-Meteo's CC BY 4.0 AWS dataset."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from functools import lru_cache
from math import isfinite
from threading import Lock
from time import monotonic
from zoneinfo import ZoneInfo

import requests

KYIV = ZoneInfo("Europe/Kyiv")
SITE = (49.8246, 24.1554)  # Well Place, Prosta 1A
ROOT = "https://openmeteo.s3.us-west-2.amazonaws.com/data"
SOURCE = "https://registry.opendata.aws/open-meteo/"
LICENSE = "https://creativecommons.org/licenses/by/4.0/"
# Model, grid shape, nearest (row, column) to SITE. See WEATHER.md for grid definitions.
ALADIN = "chmi_aladin_central_europe_2km"
ICON = "dwd_icon_eu_eps_native"
GEM = "cmc_gem_gdps_15km"
CELLS = {
    ALADIN: ((837, 1053), (490, 808)),
    ICON: ((1, 342428), (0, 242190)),
    GEM: ((1201, 2400), (932, 1361)),
}
WORK = (6, 21)  # Display only, never a shift or safety rule.
TEMP, WIND, GUST = "temperature_2m", "wind_speed_10m", "wind_gusts_10m"
MM, POP, CLOUD = "precipitation", "precipitation_probability", "cloud_cover"
END_FIELDS = (GUST, MM, POP)
_fetch_lock = Lock()


@dataclass(frozen=True)
class Hour:
    at: datetime
    temp: float
    wind: float
    gust: float
    mm: float
    probability: float


@dataclass(frozen=True)
class Day:
    date: datetime
    low: float
    high: float
    mm: float
    gust: float
    cloud: float


@dataclass(frozen=True)
class Forecast:
    fetched: datetime
    updates: dict
    hours: tuple
    days: tuple


def midnight(day):
    return datetime.combine(day, time.min, tzinfo=KYIV)


def ticks(start, stop):
    # Read in UTC so both occurrences of an autumn hour stay distinct.
    return range(int(start.timestamp()) // 3600, int(stop.timestamp()) // 3600)


class _Ranges:
    """omfiles reader: pin each small HTTP range to the same version of the object."""
    def __init__(self, session, deadline):
        self.session = session
        self.deadline = deadline

    def timeout(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Weather download expired")
        return min(remaining, 5)

    def size(self, path):
        response = self.session.head(path, timeout=self.timeout())
        response.raise_for_status()
        self.etag = response.headers["ETag"]
        return int(response.headers["Content-Length"])

    def cat_file(self, path, start, end):
        if not 0 < end - start <= 1024 * 1024:
            raise ValueError("Unexpected range")
        headers = {"Range": f"bytes={start}-{end-1}", "If-Match": self.etag}
        with self.session.get(path, headers=headers, stream=True, timeout=self.timeout()) as resp:
            if resp.status_code != 206 or len(resp.content) != end - start:
                raise ValueError("Incomplete weather data")
            return resp.content


def _metadata(model, now):
    response = requests.get(f"{ROOT}/{model}/static/meta.json", timeout=5)
    response.raise_for_status()
    meta = response.json()
    age = now.timestamp() - meta["last_run_availability_time"]
    if (not 0 <= age <= min(86400, 2 * meta["update_interval_seconds"])
            or meta["temporal_resolution_seconds"] != 3600
            or not 24 <= meta["chunk_time_length"] <= 744):
        raise ValueError("Stale or incompatible weather model")
    return meta


def _read(job):
    from omfiles import OmFileReader
    model, field, n, chunk, deadline = job
    shape, cell = CELLS[model]
    path = f"{ROOT}/{model}/{field}/chunk_{chunk}.om"
    with requests.Session() as session:
        with OmFileReader.from_fsspec(_Ranges(session, deadline), path) as f:
            if f.shape != (*shape, n):
                raise ValueError("Forecast grid changed")
            return (model, field, chunk), f[cell[0], cell[1], :].tolist()


@lru_cache(maxsize=2)
def _load(day, quarter):
    now = datetime.now(KYIV)
    if now.date() != day:
        raise ValueError("Day changed")
    dates = [midnight(day + timedelta(days=i)) for i in range(9)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        meta = dict(zip(CELLS, pool.map(lambda m: _metadata(m, now), CELLS)))
        # Intervals such as precipitation and gusts are indexed by their END.
        jobs = set()
        deadline = monotonic() + 25
        for model, fields, start, stop in [
            (ALADIN, [TEMP, WIND, GUST, MM], 0, 1),
            (ICON, [POP], 0, 1),
            (GEM, [TEMP, GUST, MM, CLOUD], 1, 8),
        ]:
            n = meta[model]["chunk_time_length"]
            hours = ticks(dates[start], dates[stop])
            for field in fields:
                for h in hours:
                    index = h + int(field in END_FIELDS)
                    if index * 3600 > meta[model]["data_end_time"]:
                        raise ValueError("Forecast does not cover requested day")
                    jobs.add((model, field, n, index // n, deadline))
        series = dict(pool.map(_read, sorted(jobs)))

    def value(model, field, h):
        chunk, i = divmod(h + int(field in END_FIELDS), meta[model]["chunk_time_length"])
        v = series[model, field, chunk][i]
        if not isfinite(v) or (field != TEMP and v < 0) or (field in (POP, CLOUD) and v > 100):
            raise ValueError("Missing or invalid hourly data")
        return round(v, 3)

    today = tuple(
        Hour(datetime.fromtimestamp(h * 3600, KYIV), value(ALADIN, TEMP, h),
             value(ALADIN, WIND, h), value(ALADIN, GUST, h), value(ALADIN, MM, h),
             value(ICON, POP, h))
        for h in ticks(dates[0], dates[1])
    )
    days = []
    for start, end in zip(dates[1:], dates[2:]):
        hours = ticks(start, end)
        temps = [value(GEM, TEMP, h) for h in hours]
        days.append(Day(start, min(temps), max(temps), sum(value(GEM, MM, h) for h in hours),
                        max(value(GEM, GUST, h) for h in hours),
                        sum(value(GEM, CLOUD, h) for h in hours) / len(hours)))
    updates = {m: datetime.fromtimestamp(v["last_run_availability_time"], KYIV)
               for m, v in meta.items()}
    fetched = datetime.now(KYIV)
    if fetched.date() != day:
        raise ValueError("Day changed")
    return Forecast(fetched, updates, today, tuple(days))


def forecast():
    # A morning request and a button press can arrive at the same time.
    with _fetch_lock:
        now = datetime.now(KYIV)
        return _load(now.date(), int(now.timestamp()) // 900)
