"""Read-only work time dashboard with its own persistent SQLite store."""

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, time as midnight, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, abort, jsonify, request, send_from_directory

from team_roster import RETIRED_FROM, TEAM_OF, assignments_on, canonical, reconcile, teams_on, valid_assists
from work_tasks import TASK_SCHEMA, enrich_details, register_task_routes
from work_time_feed import ROLE_CODES, manager_ids, token_shape, valid_capture_spans, valid_work_windows


KYIV = ZoneInfo("Europe/Kyiv")
ASSETS = Path(__file__).with_name("work_time_web")
COOKIE = "rahuy_work_time"
SESSION_SECONDS = 8 * 60 * 60
VIEW_COOKIE = "rahuy_work_time_view"
VIEW_SECONDS = 180 * 24 * 60 * 60
REFRESH_INTERVAL = 24 * 60 * 60
LOGIN_SECONDS = 300
STALE_SECONDS = 45
SCHEMA = """
CREATE TABLE IF NOT EXISTS shifts (
    id TEXT PRIMARY KEY, revision INTEGER NOT NULL, seen INTEGER NOT NULL,
    start REAL NOT NULL, end REAL, body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS shifts_period ON shifts(start, end);
CREATE TABLE IF NOT EXISTS login_tokens (
    digest TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    digest TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY CHECK(id=1), seen INTEGER NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shift_details (
    id INTEGER PRIMARY KEY CHECK(id=1), seen INTEGER NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS goal_archive (
    day TEXT PRIMARY KEY, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS team_changes (
    revision INTEGER PRIMARY KEY, monday TEXT NOT NULL, moves TEXT NOT NULL
);
"""
PUBLIC_SHIFT_FIELDS = frozenset(("id", "name", "role", "capture", "start", "end", "pending_end", "worked", "break_seconds",
                                 "breaks", "open_break", "day", "state", "detailed", "seen",
                                 "general_work", "general_work_start", "general_work_seconds",
                                 "foreman_work", "foreman_work_start", "foreman_seconds", "capture_spans", "assists"))


@contextmanager
def database(path):
    connection = sqlite3.connect(path, timeout=4)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def backup_before_team_migration(connection, db_path):
    tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "shifts" not in tables or "team_changes" in tables:
        return
    # SQLite's backup API includes committed WAL pages. Only publish a checked copy.
    path = Path(db_path)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        candidate = Path(tmp) / "snapshot.sqlite3"
        with database(candidate) as snapshot:
            connection.backup(snapshot)
            if snapshot.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("Pre-migration snapshot failed integrity check")
            count = snapshot.execute("SELECT COUNT(*) FROM shifts").fetchone()[0]
        candidate.chmod(0o600)
        candidate.rename(path.with_name(f"{path.name}.before-teams-{time.time_ns()}"))
    print(f"Verified pre-team SQLite snapshot: {count} shift observations", flush=True)


def digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def read_changes(connection):
    rows = connection.execute("SELECT * FROM team_changes ORDER BY monday, revision").fetchall()
    return (max((r["revision"] for r in rows), default=0),
            [(r["monday"], json.loads(r["moves"])) for r in rows])


def valid_monday(value):
    try:
        monday = date.fromisoformat(value)
    except (TypeError, ValueError):
        return False
    return monday.isoformat() == value and monday.weekday() == 0 and 2000 <= monday.year <= 2100


def calendar_date(timestamp):
    return datetime.fromtimestamp(timestamp, KYIV).date()


def day_boundary(day):
    return datetime.combine(day, midnight.min, KYIV).timestamp()


def period_bounds(view, date_text, today):
    if view == "yesterday":
        picked = today - timedelta(days=1)
        return picked, today
    picked = date.fromisoformat(date_text) if date_text else today
    if picked.year < 2000 or picked.year > 2100:
        raise ValueError("Unsupported year")
    if view == "day":
        return picked, picked + timedelta(days=1)
    if view == "week":
        start = picked - timedelta(days=picked.weekday())
        return start, start + timedelta(days=7)
    if view == "month":
        start = picked.replace(day=1)
        return start, (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    raise ValueError("Unsupported view")


def finite_time(value):
    return type(value) in (float, int) and math.isfinite(value) and 0 < value < 4_200_000_000


def valid_role(row):
    role = row.get("role", "")
    return isinstance(role, str) and role in ROLE_CODES


def valid_general_seconds(row):
    if "assists" in row and not valid_assists(row["assists"], row.get("capture_spans")):
        return False
    seconds = row.get("general_work_seconds")
    duty = row.get("foreman_seconds")
    if "capture_spans" in row and not valid_capture_spans(row["capture_spans"], row.get("worked"), seconds):
        return False
    if seconds is not None and not (type(seconds) is int and type(row.get("worked")) is int and 0 <= seconds <= row["worked"]):
        return False
    return (valid_work_windows(row.get("foreman_work", []))
            and (duty is None or (type(duty) is int and seconds is not None and 0 <= duty <= seconds))
            and (row.get("foreman_work_start") is None or (
                finite_time(row["foreman_work_start"]) and row.get("end") is None
                and row["foreman_work_start"] == row.get("general_work_start"))))


def valid_snapshot(item):
    return (
        isinstance(item, dict)
        and "end" in item and "open_break" in item and "worked" in item and "break_seconds" in item
        and isinstance(item.get("id"), str)
        and re.fullmatch(r"[\w-]{1,80}", item["id"])
        and all(isinstance(item.get(k), str) and len(item[k]) <= 240 for k in ("worker_id", "name", "capture"))
        and valid_role(item)
        and finite_time(item.get("start"))
        and (item.get("end") is None or finite_time(item["end"]) and item["end"] >= item["start"])
        and ("pending_end" not in item or (item["end"] is None and finite_time(item["pending_end"])
                                           and item["pending_end"] >= item["start"]))
        and (item.get("open_break") is None or finite_time(item["open_break"]))
        and type(item.get("revision")) is int and 0 <= item["revision"] < 2**63
        and all(item.get(k) is None or type(item[k]) is int and 0 <= item[k] < 4_200_000_000 for k in ("worked", "break_seconds"))
        and valid_work_windows(item.get("breaks"))
        and valid_work_windows(item.get("general_work", []))
        and (item.get("general_work_start") is None or item["end"] is None and finite_time(item["general_work_start"]))
        and valid_general_seconds(item)
    )


def valid_history_row(row):
    return (
        isinstance(row, dict) and isinstance(row.get("day"), str)
        and re.fullmatch(r"\d{4}-\d{2}-\d{2}", row["day"])
        and all(isinstance(row.get(key), str) and len(row[key]) <= 240 for key in ("worker_id", "name", "capture"))
        and valid_role(row)
        and all(key in row and (row[key] is None or finite_time(row[key])) for key in ("start", "end"))
        and type(row.get("worked")) is int and 0 <= row["worked"] < 4_200_000_000
        and (row.get("break_seconds") is None or type(row["break_seconds"]) is int and 0 <= row["break_seconds"] < 4_200_000_000)
        and valid_work_windows(row.get("general_work", [])) and valid_work_windows(row.get("breaks", []))
        and valid_general_seconds(row)
    )


def valid_detail_row(row):
    def text(value, limit):
        return isinstance(value, str) and len(value) <= limit

    def photos(urls):
        return isinstance(urls, list) and len(urls) <= 12 and all(
            text(url, 100) and re.fullmatch(r"https://t\.me/c/[0-9]+/[0-9]+", url) for url in urls)

    def goal(item):
        answer = item.get("answer") if isinstance(item, dict) else None
        completion = item.get("completion") if isinstance(item, dict) else None
        return (isinstance(item, dict) and text(item.get("title"), 700) and text(item.get("unit"), 40)
                and text(item.get("goal_id", ""), 80) and text(item.get("process", ""), 100)
                and isinstance(item.get("shared", False), bool)
                and (completion is None or (isinstance(completion, dict)
                     and completion.get("status") in (None, "done", "partial") and photos(completion.get("photos"))))
                and (answer is None or (isinstance(answer, dict)
                     and isinstance(answer.get("status"), str) and answer["status"] in {"done", "partial", "no", "skipped"}
                     and text(answer.get("note"), 240)))
                and all(key in item and (item[key] is None or
                        type(item[key]) in (int, float) and 0 <= item[key] <= 10**15)
                        for key in ("plan", "actual", "percentage")))

    return (isinstance(row, dict) and text(row.get("id"), 80) and re.fullmatch(r"[\w-]+", row["id"])
            and text(row.get("worker_id"), 240) and text(row.get("capture"), 240)
            and "end" in row and (row["end"] is None or finite_time(row["end"]))
            and ("start" not in row or (finite_time(row["start"]) and (row["end"] is None or row["start"] <= row["end"])))
            and text(row.get("report"), 700) and photos(row.get("photos"))
            and isinstance(row.get("goals"), list) and len(row["goals"]) <= 20 and all(map(goal, row["goals"])))


def link_shift_details(rows, details):
    def closing_key(row):
        if row.get("worker_id") and row["end"] is not None:
            return row["worker_id"], int(row["end"]), row["capture"]
        return None

    ids = {item["id"]: item for item in details}
    details_by_key = {closing_key(item): item for item in details}
    detail_counts = Counter(map(closing_key, details))
    shift_counts = Counter(map(closing_key, rows))
    for row in rows:
        item = ids.get(row.get("id"))
        key = closing_key(row)
        if item is None and key and detail_counts[key] == shift_counts[key] == 1:
            candidate = details_by_key[key]
            # Ledger-only details have no observed shift ID. Match both timestamps
            # when an observed ID exists, in addition to worker and capture.
            if not row.get("id") or (row.get("start") is not None and candidate.get("start") is not None
                                     and int(row["start"]) == int(candidate["start"])):
                item = candidate
        if item is not None and item["worker_id"] == row["worker_id"]:
            yield {key: item[key] for key in ("id", "goals", "report", "photos")}
        else:
            yield None


def shift_key(row):
    if row["start"] is None or row["end"] is None:
        return None
    worker = row["worker_id"] or row["name"].strip().casefold()
    return worker, int(row["start"]), int(row["end"])


def observed_rows(connection, start, end, now):
    for record in connection.execute(
        "SELECT body, seen FROM shifts WHERE COALESCE(end, start) >= ? AND COALESCE(end, start) < ?",
        (day_boundary(start), day_boundary(end)),
    ):
        item = json.loads(record["body"])
        opened = item["end"] is None
        stale = opened and now - record["seen"] > STALE_SECONDS
        item.update({
            "day": calendar_date(item["start"] if opened else item["end"]).isoformat(),
            "state": "stale" if stale else "open" if opened else "closed",
            "detailed": True,
            "seen": record["seen"],
        })
        yield item


def merge_rows(sheet, observed):
    rows = list(sheet)
    indexes = {key: index for index, row in enumerate(rows) if (key := shift_key(row)) is not None}
    for item in observed:
        key = shift_key(item)
        index = indexes.get(key)
        if index is None:
            if item["end"] is None and any(
                row["worker_id"] == item["worker_id"] and row["start"] is not None and
                int(row["start"]) == int(item["start"]) for row in rows
            ):
                continue
            rows.append(item)
        else:
            official = rows[index]
            rows[index] = dict(item, worked=official["worked"], break_seconds=official["break_seconds"],
                               role=official.get("role") or item.get("role", ""))
            if "general_work" in official and "general_work" not in item:
                rows[index].update(general_work=official["general_work"], breaks=official["breaks"])
            if "general_work_seconds" in official:
                rows[index]["general_work_seconds"] = official["general_work_seconds"]
            if "capture_spans" in official:
                rows[index]["capture_spans"] = official["capture_spans"]
                rows[index].pop("assists", None)
                if "assists" in official:
                    rows[index]["assists"] = official["assists"]
            if "foreman_work" in official:
                rows[index].update(foreman_work=official["foreman_work"], foreman_seconds=official["foreman_seconds"])
    return rows


def public_shift(row, person_aliases):
    worker_key = row.get("worker_id") or row["name"].strip().casefold()
    person_key = person_aliases.get(worker_key, worker_key)
    return dict(
        {key: value for key, value in row.items() if key in PUBLIC_SHIFT_FIELDS},
        person=hashlib.sha256(person_key.encode()).hexdigest()[:24],
    )


def demo_rows(now):
    start = day_boundary(calendar_date(now))
    offsets = [("Олег", "master", 485, 720, 745, None), ("Віктор", "foreman", 470, 705, 750, None),
               ("Ірина", "helper", 525, 795, None, None), ("Назар", "admin", 550, 695, 715, 775)]
    for index, (name, role, opened, paused, resumed, ended) in enumerate(offsets):
        absolute = lambda minute: start + minute * 60
        yield {
            "id": f"demo-{index}", "name": name, "role": role, "capture": ("АТБ 1", "Тераса 9", "Поле 1", "Загальні роботи")[index],
            "start": absolute(opened), "end": absolute(ended) if ended else None,
            "breaks": [[absolute(paused), absolute(resumed)]] if resumed else [],
            "open_break": absolute(paused) if not resumed else None,
            "worked": (ended - opened - (resumed - paused)) * 60 if ended else None,
            "break_seconds": None, "day": calendar_date(now).isoformat(),
            "state": "closed" if ended else "open", "detailed": True, "seen": now,
            **({"general_work": [[absolute(620), absolute(670)]]} if index == 0 else {}),
        }
    for day_offset in (1, 2, 4, 9):
        day = calendar_date(now) - timedelta(days=day_offset)
        for index, (name, role, opened, paused, resumed, _) in enumerate(offsets):
            if index == 2 and day_offset == 4:
                continue
            beginning = day_boundary(day) + opened * 60
            duration = 360 + index * 42 + day_offset * 6
            yield {
                "id": f"demo-{day_offset}-{index}", "name": name, "role": role, "capture": "Загальні роботи",
                "start": beginning, "end": beginning + (duration + 45) * 60,
                "worked": duration * 60, "break_seconds": 2700, "day": day.isoformat(),
                "state": "closed", "breaks": [], "open_break": None, "detailed": False,
            }


def create_app(*, db_path=None, demo=False):
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    db_path = db_path or os.getenv("WORK_TIME_DB_PATH")
    if not db_path and os.getenv("RAILWAY_VOLUME_MOUNT_PATH"):
        db_path = str(Path(os.environ["RAILWAY_VOLUME_MOUNT_PATH"]) / "work-time.sqlite3")
    if not db_path:
        raise RuntimeError("Set WORK_TIME_DB_PATH to the dashboard volume")
    ingest_key = os.getenv("WORK_TIME_INGEST_KEY", "")
    person_aliases = json.loads(os.getenv("WORK_TIME_PERSON_ALIASES") or "{}")
    if not isinstance(person_aliases, dict) or not all(
        key and isinstance(value, str) and re.fullmatch(r"[0-9]+", value)
        for key, value in person_aliases.items()
    ):
        raise ValueError("WORK_TIME_PERSON_ALIASES must map worker keys to Telegram ID strings")
    share_token = os.getenv("WORK_TIME_SHARE_TOKEN", "")
    # Rotating the link also invalidates sessions opened with the old link.
    share_id = "share:" + digest(share_token) if token_shape(share_token) else None
    with database(db_path) as connection:
        if not demo:
            backup_before_team_migration(connection, db_path)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(SCHEMA)
        connection.executescript(TASK_SCHEMA)

    def internal_only():
        if demo or len(ingest_key) < 32 or not hmac.compare_digest(
            request.headers.get("Authorization", "").encode(), f"Bearer {ingest_key}".encode(),
        ):
            abort(401)

    def session_access():
        keys = [request.cookies.get(name) for name in (COOKIE, VIEW_COOKIE)]
        primary, viewer = [digest(t) if token_shape(t) else "" for t in keys]
        if not primary and not viewer:
            return None, None
        with database(db_path) as connection:
            sessions = {row["digest"]: row for row in connection.execute(
                "SELECT * FROM sessions WHERE digest IN (?,?) AND expires>?", (primary, viewer, int(time.time())),
            )}
        row, saved = sessions.get(primary), sessions.get(viewer)
        if not share_id or not saved or saved["user_id"] != share_id:
            saved = None
        if row and row["user_id"] in manager_ids():
            return "manager", saved
        if saved or (row and row["user_id"] == share_id):
            return "share", saved
        return None, None

    register_task_routes(app, lambda: database(db_path), lambda: not demo and session_access()[0] == "manager")

    def remember_view(response, saved, now):
        # Store a separate revocable viewer session, never the link secret or manager access.
        if not share_id or (saved and saved["expires"] > now + VIEW_SECONDS - REFRESH_INTERVAL):
            return response
        token = request.cookies[VIEW_COOKIE] if saved else secrets.token_urlsafe(32)
        with database(db_path) as connection:
            if saved:
                connection.execute("UPDATE sessions SET expires=? WHERE digest=? AND user_id=?",
                                   (now + VIEW_SECONDS, saved["digest"], share_id))
            else:
                connection.execute("INSERT INTO sessions VALUES (?,?,?)", (digest(token), share_id, now + VIEW_SECONDS))
        response.set_cookie(VIEW_COOKIE, token, max_age=VIEW_SECONDS, secure=True, httponly=True, samesite="Strict")
        return response

    def session_response(token):
        response = jsonify(ok=True)
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, secure=True, httponly=True, samesite="Strict")
        return response

    @app.after_request
    def private_response(response):
        response.headers.update({
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex, nofollow",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        })
        return response

    @app.get("/")
    @app.get("/work-time")
    def index():
        return send_from_directory(ASSETS, "index.html")

    @app.get("/static/<any(app.js,style.css,tasks.js):filename>")
    @app.get("/<any(app.js,style.css,tasks.js):filename>")
    def asset(filename):
        return send_from_directory(ASSETS, filename)

    @app.get("/healthz")
    def health():
        return jsonify(ok=True)

    @app.post("/internal/login")
    def issue_login():
        internal_only()
        payload = request.get_json(silent=True)
        user_id = payload.get("user_id") if isinstance(payload, dict) else None
        if not isinstance(user_id, str) or user_id not in manager_ids():
            abort(403)
        now = int(time.time())
        code = secrets.token_urlsafe(32)
        with database(db_path) as connection:
            connection.execute("DELETE FROM login_tokens WHERE expires<=?", (now,))
            connection.execute("INSERT INTO login_tokens VALUES (?,?,?)", (digest(code), user_id, now + LOGIN_SECONDS))
        return jsonify(code=code)

    @app.post("/login")
    def login():
        now = int(time.time())
        payload = request.get_json(silent=True)
        code = payload.get("code") if isinstance(payload, dict) else None
        if demo or not token_shape(code):
            abort(401)
        token = secrets.token_urlsafe(32)
        with database(db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT user_id FROM login_tokens WHERE digest=? AND expires>?", (digest(code), now),
            ).fetchone()
            if not row or row["user_id"] not in manager_ids():
                abort(401)
            connection.execute("DELETE FROM login_tokens WHERE digest=?", (digest(code),))
            connection.execute("DELETE FROM sessions WHERE expires<=?", (now,))
            connection.execute("INSERT INTO sessions VALUES (?,?,?)", (digest(token), row["user_id"], now + SESSION_SECONDS))
        return session_response(token)

    @app.post("/share-login")
    def share_login():
        payload = request.get_json(silent=True)
        code = payload.get("code") if isinstance(payload, dict) else None
        if demo or not share_id or not token_shape(code) or not hmac.compare_digest(code, share_token):
            abort(401)
        if session_access()[0]:
            return jsonify(ok=True)
        now = int(time.time())
        token = secrets.token_urlsafe(32)
        with database(db_path) as connection:
            connection.execute("DELETE FROM sessions WHERE expires<=?", (now,))
            connection.execute("INSERT INTO sessions VALUES (?,?,?)", (digest(token), share_id, now + SESSION_SECONDS))
        return session_response(token)

    @app.post("/logout")
    def logout():
        tokens = [request.cookies.get(name) for name in (COOKIE, VIEW_COOKIE)]
        with database(db_path) as connection:
            connection.executemany("DELETE FROM sessions WHERE digest=?", [(digest(t),) for t in tokens if token_shape(t)])
        response = jsonify(ok=True)
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="Strict")
        response.delete_cookie(VIEW_COOKIE, secure=True, httponly=True, samesite="Strict")
        return response

    @app.post("/internal/shifts")
    def ingest():
        internal_only()
        payload = request.get_json(silent=True)
        shifts = payload.get("shifts") if isinstance(payload, dict) else None
        if not isinstance(shifts, list) or len(shifts) > 500 or not all(map(valid_snapshot, shifts)):
            abort(400)
        with database(db_path) as connection:
            connection.executemany(
                """INSERT INTO shifts(id, revision, seen, start, end, body) VALUES (?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET revision=excluded.revision, seen=excluded.seen,
                start=excluded.start, end=excluded.end, body=excluded.body
                WHERE excluded.revision >= shifts.revision AND (shifts.end IS NULL OR excluded.end IS NOT NULL)""",
                [(row["id"], row["revision"], int(time.time()), row["start"], row.get("end"), json.dumps(row)) for row in shifts],
            )
        return jsonify(ok=True)

    @app.post("/internal/history")
    def update_history():
        internal_only()
        payload = request.get_json(silent=True)
        incoming = payload.get("rows") if isinstance(payload, dict) else None
        if not isinstance(incoming, list) or len(incoming) > 15000 or not all(map(valid_history_row, incoming)):
            abort(400)
        rows = []
        for row in incoming:
            record = {key: row.get(key) for key in ("day", "worker_id", "name", "role", "capture", "start", "end", "worked", "break_seconds")}
            record.update(state="closed", detailed="general_work" in row, breaks=row.get("breaks", []), open_break=None)
            if isinstance(row.get("roster_name"), str):
                record["roster_name"] = canonical(row["roster_name"]) or ""
            if row.get("team_excluded") is True:
                record["team_excluded"] = True
            if "general_work" in row:
                record["general_work"] = row["general_work"]
            if "general_work_seconds" in row:
                record["general_work_seconds"] = row["general_work_seconds"]
            if "capture_spans" in row:
                record["capture_spans"] = row["capture_spans"]
                if "assists" in row:
                    record["assists"] = row["assists"]
            if row.get("assist_issue") is True:
                record["assist_issue"] = True
            if "foreman_work" in row and "foreman_seconds" in row:
                record.update(foreman_work=row["foreman_work"], foreman_seconds=row["foreman_seconds"])
            rows.append(record)
        with database(db_path) as connection:
            connection.execute(
                "INSERT INTO history VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET seen=excluded.seen,body=excluded.body",
                (int(time.time()), json.dumps(rows)),
            )
        return jsonify(ok=True)

    @app.post("/internal/details")
    def update_details():
        internal_only()
        payload = request.get_json(silent=True)
        incoming = payload.get("rows") if isinstance(payload, dict) else None
        if not isinstance(incoming, list) or len(incoming) > 400 or not all(map(valid_detail_row, incoming)):
            abort(400)
        rows = []
        for item in incoming:
            row = {key: item[key] for key in ("id", "worker_id", "capture", "end", "report", "photos")}
            if "start" in item:
                row["start"] = item["start"]
            row["goals"] = [{key: goal[key] for key in ("title", "plan", "actual", "unit", "percentage",
                                                       "goal_id", "process", "shared") if key in goal}
                            for goal in item["goals"]]
            for cleaned, goal in zip(row["goals"], item["goals"]):
                if goal.get("answer") is not None:
                    cleaned["answer"] = {key: goal["answer"][key] for key in ("status", "note")}
                if goal.get("completion") is not None:
                    cleaned["completion"] = {"status": goal["completion"].get("status"),
                                             "photos": goal["completion"]["photos"]}
            rows.append(row)
        with database(db_path) as connection:
            connection.execute(
                "INSERT INTO shift_details VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET seen=excluded.seen,body=excluded.body",
                (int(time.time()), json.dumps(rows)),
            )
        return jsonify(ok=True)

    @app.post("/internal/goal-archive")
    def update_goal_archive():
        internal_only()
        payload = request.get_json(silent=True)
        if payload == {"list": True}:
            with database(db_path) as connection:
                days = [row["day"] for row in connection.execute("SELECT day FROM goal_archive")]
            return jsonify(days=days)
        if not isinstance(payload, dict):
            abort(400)
        day, rows = payload.get("day"), payload.get("rows")
        try:
            date_key = date.fromisoformat(day)
        except (ValueError, TypeError):
            abort(400)
        if (date_key.isoformat() != day or not 2000 <= date_key.year <= 2100
                or not isinstance(rows, list) or len(rows) > 400):
            abort(400)
        titles_by_worker = {}
        for row in rows:
            if not isinstance(row, dict):
                abort(400)
            worker, titles = row.get("worker_id"), row.get("titles")
            if (not isinstance(worker, str) or not 0 < len(worker) <= 240 or worker in titles_by_worker
                    or not isinstance(titles, list) or not 0 < len(titles) <= 20
                    or not all(isinstance(title, str) and len(title) <= 700 and title.strip() for title in titles)):
                abort(400)
            titles_by_worker[worker] = titles
        with database(db_path) as connection:
            if titles_by_worker:
                connection.execute(
                    "INSERT INTO goal_archive VALUES (?,?) ON CONFLICT(day) DO UPDATE SET body=excluded.body",
                    (day, json.dumps(titles_by_worker, ensure_ascii=False)),
                )
            else:
                connection.execute("DELETE FROM goal_archive WHERE day=?", (day,))
        return jsonify(ok=True)

    @app.get("/internal/weekly-roster")
    def weekly_roster():
        # The music service can only read assignments, not ingest shifts or issue logins.
        key = os.getenv("WORK_TIME_ROSTER_KEY", "")
        if demo or len(key) < 32 or not hmac.compare_digest(
            request.headers.get("Authorization", "").encode(), f"Bearer {key}".encode()
        ):
            abort(401)
        monday = request.args.get("monday")
        if not valid_monday(monday):
            abort(400)
        with database(db_path) as connection:
            revision, changes = read_changes(connection)
        roster, also = assignments_on(changes, monday)
        return jsonify(monday=monday, revision=revision, roster=roster, also=also)

    @app.post("/api/team-changes")
    def save_team_changes():
        if demo or session_access()[0] != "manager":
            abort(403)
        if not request.is_json or request.headers.get("X-RAHUY-Edit") != "teams":
            abort(400)
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            abort(400)
        monday, moves, also = payload.get("monday"), payload.get("moves", {}), payload.get("also", {})
        if not valid_monday(monday) or monday > datetime.now(KYIV).date().isoformat():
            abort(400)
        active = teams_on(monday)
        if (
                type(payload.get("revision")) is not int or not isinstance(moves, dict)
                or not isinstance(also, dict) or not (moves or also)
                or not all(n in TEAM_OF and isinstance(t, str) and (not t or t in active) for n, t in also.items())
                or not all(n in TEAM_OF and isinstance(t, str) and t in active for n, t in moves.items())):
            abort(400)
        with database(db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            revision, changes = read_changes(connection)
            if payload["revision"] != revision:
                return jsonify(error="Склад уже змінився. Оновіть сторінку."), 409
            current, shared = assignments_on(changes, monday)
            if any(t == moves.get(n, current[n]) for n, t in also.items()):
                return jsonify(error="Додаткова команда має відрізнятися від облікової."), 400
            moves = {n: t for n, t in moves.items() if current[n] != t}
            also = {n: t for n, t in also.items() if shared.get(n, "") != t}
            if not moves and not also:
                return jsonify(revision=revision)
            change = {"moves": moves, "also": also}
            changes.append((monday, change))
            changes.sort(key=lambda change: change[0])
            try:
                # An edit to an earlier week must also leave later rosters valid.
                effective_days = {d for d, _ in changes if d >= monday}
                if monday < RETIRED_FROM:
                    effective_days.add(RETIRED_FROM)
                for day in effective_days:
                    assignments_on(changes, day)
            except ValueError:
                return jsonify(error="Не можна залишати команду без учасників."), 400
            connection.execute("INSERT INTO team_changes (monday, moves) VALUES (?, ?)",
                               (monday, json.dumps(change, ensure_ascii=False)))
        return jsonify(revision=revision + 1)

    @app.get("/api/shifts")
    def report():
        role, saved = ("manager", None) if demo else session_access()
        if not role:
            abort(401)
        view = request.args.get("view", "day")
        can_view_goals = role == "manager"
        reveal_titles = request.args.get("teams") != "1"
        reveal_goals = reveal_titles and can_view_goals and view in ("day", "yesterday") and request.args.get("goals") == "1"
        now = int(time.time()) if not demo else int(day_boundary(date(2026, 12, 2)) + 882 * 60)
        today = calendar_date(now)
        try:
            selected_month = request.args.get("date")
            start, end = period_bounds(view, selected_month, today)
        except (ValueError, OverflowError):
            abort(400)
        if demo:
            rows = [row for row in demo_rows(now) if start.isoformat() <= row["day"] < end.isoformat()]
            history_available = True
        else:
            with database(db_path) as connection:
                observed = list(observed_rows(connection, start, end, now))
                history = connection.execute("SELECT seen, body FROM history WHERE id=1").fetchone()
                if request.args.get("teams") == "1":
                    revision, changes = read_changes(connection)
                details = (connection.execute("SELECT seen, body FROM shift_details WHERE id=1").fetchone()
                           if reveal_titles else None)
                archived = {row["day"]: json.loads(row["body"]) for row in connection.execute(
                    "SELECT day, body FROM goal_archive WHERE day >= ? AND day < ?", (start.isoformat(), end.isoformat())
                )} if reveal_titles else {}
            history_rows = [row for row in json.loads(history["body"])
                            if start.isoformat() <= row["day"] < end.isoformat()] if history else []
            history_available = history is not None and now - history["seen"] <= 300
            rows = merge_rows(history_rows, observed)
        if request.args.get("teams") == "1":
            # Only official net figures. Live events may already be in the sheet.
            summary, issue = None, None
            roster_day = min(today, end - timedelta(days=1)).isoformat()
            if demo:
                issue = "Команди доступні лише в робочому табелі."
            elif not history:
                issue = "Табель ще не синхронізовано."
            else:
                try:
                    _, summary = reconcile(history_rows, person_aliases, as_of=roster_day, changes=changes)
                except ValueError as exc:
                    issue = str(exc)
            response = jsonify(now=now, today=today.isoformat(), start=start.isoformat(),
                               end=end.isoformat(), history_available=history_available, demo=demo,
                               team_summary=summary, team_issue=issue, rows=[],
                               can_edit_teams=role == "manager" and view == "week" and not demo and start <= today
                               and teams_on(start.isoformat()) == teams_on(roster_day),
                               roster_revision=revision if not demo else None)
            return response if demo else remember_view(response, saved, now)
        public_rows = [public_shift(row, person_aliases) for row in rows]
        goals_available = False
        if reveal_titles:
            if demo:
                for row in public_rows:
                    row["goal_titles"] = ["Підготувати пінопласт"]
                    if reveal_goals:
                        row["details"] = {
                            "id": row["id"], "goals": [{"title": row["goal_titles"][0], "unit": "м²", "plan": 120,
                                                     "actual": 90 if row["end"] else None,
                                                     "percentage": 75 if row["end"] else None}],
                            "report": "Підготували площу й матеріали для наступного етапу." if row["end"] else "", "photos": [],
                        }
            else:
                items = json.loads(details["body"]) if details else []
                # The shared link gets this explicit string projection, never the task object.
                for original, row, item in zip(rows, public_rows, link_shift_details(rows, items)):
                    titles = [goal["title"] for goal in item["goals"] if goal["title"]] if item else []
                    if original["state"] == "closed":
                        titles += archived.get(original["day"], {}).get(original["worker_id"], [])
                    if titles:
                        row["goal_titles"] = list(dict.fromkeys(titles))
                if reveal_goals and details:
                    with database(db_path) as connection:
                        items = enrich_details(connection, items)
                    for row, item in zip(public_rows, link_shift_details(rows, items)):
                        if item:
                            row["details"] = item
            goals_available = demo or (details is not None and now - details["seen"] <= 300)
        dates = {(start + timedelta(days=offset)).isoformat(): day_boundary(start + timedelta(days=offset))
                 for offset in range((end - start).days + 1)}
        response = jsonify(
            now=now, today=today.isoformat(), start=start.isoformat(), end=end.isoformat(),
            rows=public_rows, dates=dates, history_available=history_available, demo=demo,
            can_view_goals=can_view_goals, goals_available=goals_available,
        )
        return response if demo else remember_view(response, saved, now)

    return app


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true", required=True)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        create_app(db_path=str(Path(tmp) / "demo.sqlite3"), demo=True).run("127.0.0.1", args.port)
