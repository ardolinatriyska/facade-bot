"""Optional observation feed. Shift handlers never wait on the dashboard."""

import json
import os
import re
import threading
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


WORK_TIME_ROLES = {
    "майстер": "master",
    "бригадир": "foreman",
    "підсобник": "helper",
    "адмін": "admin",
    "адміністратор": "admin",
}
ROLE_CODES = frozenset(WORK_TIME_ROLES.values()) | {""}


def work_time_role(value):
    return WORK_TIME_ROLES.get(str(value or "").strip().casefold(), "")


def manager_ids():
    return frozenset(value for value in re.split(r"[,;\s]+", os.getenv("WORK_TIME_MANAGER_IDS", "")) if value.isascii() and value.isdecimal())


def token_shape(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{43}", value)


def valid_work_windows(windows):
    return (isinstance(windows, list) and len(windows) <= 1000
            and all(isinstance(pair, list) and len(pair) == 2
                    and all(type(value) in (int, float) and 0 < value < 4_200_000_000 for value in pair)
                    and pair[0] <= pair[1] for pair in windows))


def capture_spans(user, end=None):
    """Capture, start, end, credited seconds. Only the last live span has no end."""
    start = user["shift_start_time"].timestamp()
    spans = []
    for when, name in user.get("capture_switches", ()):
        if end is not None and when >= end:
            return spans + [[name, start, end.timestamp(), None]]
        spans.append([name, start, when.timestamp(), None])
        start = when.timestamp()
    return spans + [[user["shift_capture"]["name"], start, end.timestamp() if end else None, None]]


def assist_labels(user, spans):
    destinations = user.get("assist_by_span", {})
    return [destinations.get(i, "") for i in range(len(spans))]


def valid_capture_spans(spans, work, general=0):
    if not isinstance(spans, list) or not 1 <= len(spans) <= 128:
        return False
    total = 0
    for index, span in enumerate(spans):
        if not isinstance(span, list) or len(span) != 4:
            return False
        name, start, end, seconds = span
        if not isinstance(name, str) or not 1 <= len(name) <= 240:
            return False
        if type(start) not in (int, float) or not 0 < start < 4_200_000_000:
            return False
        if index and start != spans[index - 1][2]:
            return False
        if end is None:
            if work is not None or index != len(spans) - 1:
                return False
        elif type(end) not in (int, float) or not start <= end < 4_200_000_000:
            return False
        if work is None:
            if seconds is not None:
                return False
        elif type(seconds) is not int or seconds < 0:
            return False
        else:
            total += seconds
    return (spans[-1][2] is None if work is None else
            type(general) is int and general >= 0 and total + general == work)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


class WorkTimeFeed:
    def __init__(self, ingest_url, public_url, key):
        self.ingest_url = ingest_url.rstrip("/")
        self.public_url = public_url.rstrip("/")
        self.key = key
        try:
            host = urlsplit(self.ingest_url).hostname or ""
        except ValueError:
            host = ""
        secure = self.ingest_url.startswith("https://")
        private = self.ingest_url.startswith("http://") and host.endswith(".railway.internal")
        self.chat_id = os.getenv("WORK_TIME_CHAT_ID", "")
        self.enabled = bool(
            host and len(key) >= 32 and key.isascii() and (secure or private)
            and re.fullmatch(r"-[0-9]+", self.chat_id)
        )
        self.pending = {}
        self.lock = threading.Lock()

    @classmethod
    def from_env(cls):
        return cls(*(os.getenv(name, "") for name in (
            "WORK_TIME_INGEST_URL", "WORK_TIME_PUBLIC_URL", "WORK_TIME_INGEST_KEY",
        )))

    def request(self, path, payload):
        request = Request(
            self.ingest_url + path,
            data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
            method="POST",
        )
        with build_opener(NoRedirect()).open(request, timeout=5) as response:
            return json.load(response)

    def record(self, user, worker, *, end=None, total=None, work=None):
        if not self.enabled or not self.chat_id or str(user.get("shift_chat_id")) != self.chat_id:
            return
        try:
            start = user["shift_start_time"].timestamp()
            break_start = user.get("dashboard_break_start")
            general_start = user.get("general_work_started_at")
            general = list(user.get("general_work_intervals", ()))
            duty_start = user.get("foreman_started_at")
            duty = list(user.get("foreman_intervals", ()))
            if end is not None and duty_start is not None:
                duty.append((duty_start, end))
                duty_start = None
            if end is not None:
                duty = [(a, min(b, end)) for a, b in duty if a < min(b, end)]
            general = sorted(general + duty)
            general_start = duty_start or general_start
            if end is not None:
                if general_start is not None:
                    general.append((general_start, end))
                general = [(a, min(b, end)) for a, b in general if a < min(b, end)]
                general_start = None
            capture = user.get("shift_capture") or {}
            snapshot = {
                "id": user["shift_id"],
                "worker_id": str(worker.get("telegram_user_id") or ""),
                "name": str(worker.get("name") or user["full_name"]),
                "role": work_time_role(worker.get("role") or (user.get("shift_worker") or {}).get("role")),
                "capture": str(capture.get("name") or ""),
                "start": start,
                "end": end.timestamp() if end is not None else None,
                "breaks": [[a.timestamp(), b.timestamp()] for a, b in user.get("dashboard_breaks", ())],
                "open_break": break_start.timestamp() if break_start is not None else None,
                "worked": int(work.total_seconds()) if work is not None else None,
                "break_seconds": int(user["total_break"].total_seconds()) if total is not None else None,
                "revision": time.time_ns(),
            }
            # Keep end null until the personal report has actually posted to the ledger.
            closing = user.get("pending_shift_close") or {}
            if end is None and closing.get("team_request") and closing["shift_id"] == snapshot["id"]:
                snapshot["pending_end"] = closing["shift_end"].timestamp()
            if user.get("capture_switches"):
                snapshot["capture_spans"] = user["capture_spans"] if end else capture_spans(user)
                if user.get("assist_by_span"):
                    snapshot["assists"] = assist_labels(user, snapshot["capture_spans"])
            if general or general_start is not None:
                snapshot.update(general_work=[[a.timestamp(), b.timestamp()] for a, b in general],
                                general_work_start=general_start.timestamp() if general_start is not None else None)
            if end is not None and user.get("general_work_seconds") is not None:
                snapshot["general_work_seconds"] = user["general_work_seconds"]
            if duty or duty_start is not None:
                snapshot.update(foreman_work=[[a.timestamp(), b.timestamp()] for a, b in duty],
                                foreman_work_start=duty_start.timestamp() if duty_start else None)
                if end is not None and user.get("foreman_seconds") is not None:
                    snapshot["foreman_seconds"] = user["foreman_seconds"]
            with self.lock:
                previous = self.pending.get(snapshot["id"])
                if not previous or previous["end"] is None:
                    self.pending[snapshot["id"]] = snapshot
        except Exception as error:
            print(f"Work-time observation skipped: {type(error).__name__}")

    def flush(self):
        with self.lock:
            records = list(self.pending.values())
        if not records:
            return
        self.request("/internal/shifts", {"shifts": records})
        with self.lock:
            for record in records:
                if record["end"] is not None and self.pending.get(record["id"]) is record:
                    self.pending.pop(record["id"], None)

    def run(self):
        while True:
            try:
                self.flush()
            except Exception as error:
                print(f"Work-time dashboard sync delayed: {type(error).__name__}")
            time.sleep(10)

    def sync_history(self, read_history):
        self.sync_sheet_copy("history", read_history)

    def sync_goal_details(self, read_snapshot):
        known_days = None
        published = {}
        while True:
            try:
                recent, archive = read_snapshot()
                self.request("/internal/details", {"rows": recent})
                if known_days is None:
                    known_days = set(self.request("/internal/goal-archive", {"list": True})["days"])
                for day in sorted(known_days | archive.keys(), reverse=True):
                    rows = archive.get(day, [])
                    if rows and published.get(day) == rows:
                        continue
                    self.request("/internal/goal-archive", {"day": day, "rows": rows})
                    if rows:
                        known_days.add(day)
                        published[day] = rows
                    else:
                        known_days.discard(day)
                        published.pop(day, None)
            except Exception as error:
                print(f"Work-time goal sync delayed: {type(error).__name__}")
            time.sleep(60)

    def sync_sheet_copy(self, source, read_rows):
        while True:
            try:
                self.request(f"/internal/{source}", {"rows": read_rows()})
            except Exception as error:
                print(f"Work-time {source} sync delayed: {type(error).__name__}")
            time.sleep(60)

    def manager_link(self, user_id):
        if not self.enabled or not self.public_url.startswith("https://") or str(user_id) not in manager_ids():
            return None
        code = self.request("/internal/login", {"user_id": str(user_id)})["code"]
        return f"{self.public_url}/work-time#{code}"
