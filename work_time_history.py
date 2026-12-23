"""Copy the official shift figures without writing to the spreadsheet."""

import json
import os
import re
from datetime import datetime
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from work_time_feed import valid_capture_spans, valid_work_windows, work_time_role
from team_roster import valid_assists


KYIV = ZoneInfo("Europe/Kyiv")


def parse_datetime(value):
    for pattern in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M"):
        try:
            return datetime.strptime(str(value).strip(), pattern).replace(tzinfo=KYIV).timestamp()
        except ValueError:
            continue
    return None


def parse_duration(value):
    match = re.fullmatch(r"(\d+):(\d{2}):(\d{2})", str(value).strip())
    if match:
        hours, minutes, seconds = map(int, match.groups())
        if minutes < 60 and seconds < 60:
            return hours * 3600 + minutes * 60 + seconds
    return None


def sheet_rows(values, chat_id="", *, roster=()):
    by_id, by_name, roster_names = {}, {}, {}
    for row in roster:
        worker_id, name, role = (row + [""] * 3)[:3]
        worker_id = str(worker_id).strip()
        name = str(name).strip().casefold()
        if worker_id:
            by_id[worker_id] = work_time_role(role)
            roster_names[worker_id] = str(row[1]).strip() if len(row) > 1 else ""
        if name:
            by_name[name] = "" if name in by_name else work_time_role(role)

    for row in values:
        date_text, name, role, duration, capture, _, _, start, end, _, breaks, _, worker_id, row_chat = (row + [""] * 14)[:14]
        if chat_id and str(row_chat).strip() and str(row_chat).strip() != chat_id:
            continue
        try:
            day = datetime.strptime(str(date_text).strip(), "%d.%m.%Y").date()
        except ValueError:
            continue
        work = parse_duration(duration)
        worker_id = str(worker_id).strip()
        name = str(name).strip()
        if not name or work is None:
            continue
        item = {
            "name": name, "day": day.isoformat(), "worker_id": worker_id,
            "role": work_time_role(role) or (by_id.get(worker_id, "") if worker_id else by_name.get(name.casefold(), "")),
            "capture": str(capture).strip()[:240], "start": parse_datetime(start),
            "end": parse_datetime(end), "worked": work, "break_seconds": parse_duration(breaks),
            "breaks": [], "open_break": None, "state": "closed", "detailed": False,
        }
        if roster_names.get(worker_id):
            item["roster_name"] = roster_names[worker_id]
        if len(row) > 19 and str(row[19]).strip().upper() == "ВИКЛЮЧИТИ":
            item["team_excluded"] = True
        if len(row) > 22 and row[22] and item["start"] is not None and item["end"] is not None:
            try:
                timeline = json.loads(row[22])
            except (ValueError, TypeError):
                timeline = None
            if (isinstance(timeline, dict) and valid_work_windows(timeline.get("general"))
                    and valid_work_windows(timeline.get("breaks"))):
                item.update(general_work=timeline["general"], breaks=timeline["breaks"], detailed=True)
                seconds = timeline.get("general_seconds")
                if type(seconds) is int and 0 <= seconds <= work:
                    item["general_work_seconds"] = seconds
                    if valid_capture_spans(timeline.get("captures"), work, seconds):
                        item["capture_spans"] = timeline["captures"]
                    duty = timeline.get("foreman_seconds")
                    if (type(duty) is int and 0 <= duty <= seconds
                            and valid_work_windows(timeline.get("foreman"))):
                        item.update(foreman_work=timeline["foreman"], foreman_seconds=duty)
            if isinstance(timeline, dict) and "assists" in timeline:
                if valid_assists(timeline["assists"], item.get("capture_spans")):
                    item["assists"] = timeline["assists"]
                else:
                    item["assist_issue"] = True
        yield item


def read_history():
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.service_account import Credentials

    scope = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
    keyfile = os.getenv("GOOGLE_CREDENTIALS_FILE")
    if keyfile:
        credentials = Credentials.from_service_account_file(keyfile, scopes=scope)
    else:
        credentials = Credentials.from_service_account_info(json.loads(os.environ["GOOGLE_CREDENTIALS"]), scopes=scope)
    spreadsheet = quote(os.environ["SHEET_ID"], safe="")
    ranges = urlencode([("ranges", "'Зміни'!A1:W"), ("ranges", "'Працівники'!A1:C")])
    with AuthorizedSession(credentials) as session:
        response = session.get(
            f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet}/values:batchGet?{ranges}",
            timeout=6,
        )
        response.raise_for_status()
        shifts_range, workers_range = response.json()["valueRanges"]
        values = shifts_range.get("values", [])
        roster = workers_range.get("values", [])
        expected = {0: "дата", 1: "працівник", 2: "роль", 3: "чистий час", 7: "початок зміни", 8: "кінець зміни"}
        if not values or any(index >= len(values[0]) or values[0][index].strip().casefold() != title
                             for index, title in expected.items()):
            raise ValueError("Unexpected shift sheet columns")
        chat_id = os.environ["WORK_TIME_CHAT_ID"]
        return list(sheet_rows(values[1:], chat_id, roster=roster[1:]))
