"""Copy the official shift figures without writing to the spreadsheet."""

import json
import os
import re
from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo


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


def sheet_rows(values, chat_id=""):
    for row in values:
        date_text, name, _, duration, capture, _, _, start, end, _, breaks, _, worker_id, row_chat = (row + [""] * 14)[:14]
        if chat_id and str(row_chat).strip() and str(row_chat).strip() != chat_id:
            continue
        try:
            day = datetime.strptime(str(date_text).strip(), "%d.%m.%Y").date()
        except ValueError:
            continue
        work = parse_duration(duration)
        if not str(name).strip() or work is None:
            continue
        yield {
            "name": str(name).strip(), "day": day.isoformat(), "worker_id": str(worker_id).strip(),
            "capture": str(capture).strip()[:240], "start": parse_datetime(start),
            "end": parse_datetime(end), "worked": work, "break_seconds": parse_duration(breaks),
            "breaks": [], "open_break": None, "state": "closed", "detailed": False,
        }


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
    range_name = quote("'Зміни'!A1:N", safe="")
    with AuthorizedSession(credentials) as session:
        response = session.get(
            f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet}/values/{range_name}",
            timeout=6,
        )
        response.raise_for_status()
        values = response.json().get("values", [])
        expected = {0: "дата", 1: "працівник", 3: "чистий час", 7: "початок зміни", 8: "кінець зміни"}
        if not values or any(index >= len(values[0]) or values[0][index].strip().casefold() != title
                             for index, title in expected.items()):
            raise ValueError("Unexpected shift sheet columns")
        chat_id = os.environ["WORK_TIME_CHAT_ID"]
        return list(sheet_rows(values[1:], chat_id))
