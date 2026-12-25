"""Manager-only process catalogue and evidence. No payroll or Sheets writes."""
import hashlib
import io
import json
import re
import uuid
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from flask import Response, abort, jsonify, request
from PIL import Image, ImageOps, UnidentifiedImageError


CATALOG = json.loads(Path(__file__).with_name("process_catalog.json").read_text())
PROCESSES = {p["code"]: p for p in CATALOG}
TASK_SCHEMA = """
CREATE TABLE IF NOT EXISTS process_rates (
    code TEXT PRIMARY KEY, cents INTEGER, revision INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS process_entries (
    goal TEXT PRIMARY KEY, shift TEXT NOT NULL, code TEXT NOT NULL, plan TEXT, actual TEXT,
    rate INTEGER, revision INTEGER NOT NULL, added INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS task_photos (
    id INTEGER PRIMARY KEY, goal TEXT NOT NULL, checksum TEXT NOT NULL, jpeg BLOB NOT NULL,
    UNIQUE(goal, checksum)
);
"""


def clean_quantity(value, places=3):
    if value is None or value == "":
        return None
    raw = str(value).strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1," + str(places) + r"})?", raw):
        abort(400)
    return Decimal(raw)


def cents(value):
    number = clean_quantity(value, 2)
    return None if number is None else int(number * 100)


def enrich_details(db, shifts):
    entries = {r["goal"]: r for r in db.execute("SELECT * FROM process_entries ORDER BY rowid")}
    photos = {}
    for row in db.execute("SELECT id, goal FROM task_photos ORDER BY id"):
        photos.setdefault(row["goal"], []).append(row["id"])
    custom = {}
    for key, item in entries.items():
        if item["added"]:
            custom.setdefault(item["shift"], []).append({"goal_id": key, "plan": None, "actual": None})
    for shift in shifts:
        shift["goals"].extend(custom.get(shift["id"], []))
        for index, goal in enumerate(shift["goals"]):
            # A shared Telegram goal has one identity across all participating shifts.
            key = goal.get("goal_id", "")
            if not re.fullmatch(r"[\w-]{1,80}", key):
                seed = json.dumps([shift["id"], index, goal["title"]])
                key = "legacy-" + hashlib.sha256(seed.encode()).hexdigest()
            goal.update(goal_id=key, images=photos.get(key, []), revision=0)
            record = entries.get(key)
            if not record:
                match = next((p for p in CATALOG if p["title"] == goal["title"] and p["unit"] == goal["unit"]), None)
                goal["code"] = match["code"] if match else ""
                continue
            process = PROCESSES[record["code"]]
            if not record["added"]:
                goal["original"] = goal["title"]
            if ((goal.get("completion") or {}).get("status") and goal["actual"] is not None
                    and goal["unit"] != process["unit"]):
                # The reported volume is evidence, not a measurement in the catalogue's different unit.
                goal["completion"]["measurement"] = {"actual": goal["actual"], "unit": goal["unit"]}
                goal["actual"] = None
            goal.update(title=process["title"], unit=process["unit"], code=record["code"],
                        revision=record["revision"], price=record["rate"])
            if record["plan"] is not None:
                goal["plan"] = float(record["plan"])
            if record["actual"] is not None:
                goal["actual"] = float(record["actual"])
                if record["rate"] is not None:
                    goal["amount"] = int((Decimal(record["actual"]) * record["rate"]).quantize(
                        Decimal(1), rounding=ROUND_HALF_UP))
            goal["percentage"] = (round(goal["actual"] * 100 / goal["plan"], 1)
                                  if goal.get("plan") and goal["actual"] is not None else None)
    return shifts


def find_task(db, shift_id, key):
    row = db.execute("SELECT body FROM shift_details WHERE id=1").fetchone()
    if not row:
        abort(404)
    shifts = [s for s in json.loads(row["body"]) if s["id"] == shift_id]
    if len(shifts) != 1:
        abort(404)
    shift = enrich_details(db, shifts)[0]
    if key is None:
        return shift, None
    task = next((g for g in shift["goals"] if g["goal_id"] == key), None)
    if not task:
        abort(404)
    return shift, task


def photo_bytes(file):
    try:
        with Image.open(file, formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > 32_000_000 or getattr(image, "is_animated", False):
                abort(413)
            image.thumbnail((1920, 1920))
            buf = io.BytesIO()
            ImageOps.exif_transpose(image).convert("RGB").save(buf, "JPEG", quality=85)
            return buf.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, ValueError, OSError):
        abort(400)


def register_task_routes(app, database, is_manager):
    def require_manager():
        if not is_manager():
            abort(403)
        if request.method == "POST" and request.headers.get("X-RAHUY-Edit") != "tasks":
            abort(403)

    @app.route("/api/processes", methods=["GET", "POST"])
    def processes():
        require_manager()
        with database() as db:
            if request.method == "POST":
                db.execute("BEGIN IMMEDIATE")
                body = request.get_json()
                rates = body.get("rates") if isinstance(body, dict) else None
                if not isinstance(rates, dict) or not rates or not rates.keys() <= PROCESSES.keys():
                    abort(400)
                revision = db.execute("SELECT coalesce(max(revision),0) FROM process_rates").fetchone()[0]
                if body.get("revision") != revision:
                    abort(409)
                for code, value in rates.items():
                    db.execute("INSERT OR REPLACE INTO process_rates VALUES (?,?,?)",
                               (code, cents(value), revision + 1))
            rows = db.execute("SELECT * FROM process_rates").fetchall()
        return jsonify(items=CATALOG, rates={r["code"]:r["cents"] for r in rows},
                       revision=max((r["revision"] for r in rows), default=0))

    @app.post("/api/tasks")
    def save_process():
        require_manager()
        body = request.get_json()
        if not isinstance(body, dict) or not isinstance(body.get("code"), str) or body["code"] not in PROCESSES:
            abort(400)
        plan, actual = clean_quantity(body.get("plan")), clean_quantity(body.get("actual"))
        code = body["code"]
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            shift, goal = find_task(db, body.get("shift"), body.get("goal"))
            if goal is None:
                if len(shift["goals"]) >= 20 or any(t.get("code") == code for t in shift["goals"]):
                    abort(409)
                key = "task-" + uuid.uuid4().hex
            else:
                key = goal["goal_id"]
                proposed_fact = (actual is not None or shift["end"] is not None or
                                 not (goal.get("completion") or {}).get("status"))
                if (goal["revision"] != body.get("revision") or
                        (goal.get("unit") and (goal.get("plan") is not None or goal.get("actual") is not None)
                         and goal["unit"] != PROCESSES[code]["unit"]) or
                        (goal.get("plan") is not None and plan != Decimal(str(goal["plan"]))) or
                        (goal.get("code") and goal["code"] != code) or
                        (proposed_fact and goal.get("actual") is not None and actual != Decimal(str(goal["actual"])))):
                    abort(409)
            if shift["end"] is None and actual is not None:
                abort(409)
            rate = db.execute("SELECT cents FROM process_rates WHERE code=?", (code,)).fetchone()
            price = rate[0] if rate and actual is not None else None
            if goal and goal.get("price") is not None:
                price = goal["price"]
            if actual is not None and body.get("price") != price:
                abort(409)
            db.execute("""INSERT INTO process_entries VALUES (?,?,?,?,?,?,1,?)
                          ON CONFLICT(goal) DO UPDATE SET plan=excluded.plan, actual=excluded.actual,
                          rate=excluded.rate, revision=process_entries.revision+1""",
                       (key, shift["id"], code, None if plan is None else str(plan),
                        None if actual is None else str(actual), price, int(goal is None)))
        return jsonify(goal=key)

    @app.post("/api/task-photos")
    def add_photo():
        require_manager()
        request.max_content_length = 12 * 1024 * 1024
        file = request.files.get("photo")
        if file is None:
            abort(400)
        jpeg = photo_bytes(file)
        checksum = hashlib.sha256(jpeg).hexdigest()
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            _, task = find_task(db, request.form.get("shift"), request.form.get("goal"))
            if not task:
                abort(404)
            key = task["goal_id"]
            if len(task["images"]) >= 12 and not db.execute(
                    "SELECT 1 FROM task_photos WHERE goal=? AND checksum=?", (key, checksum)).fetchone():
                abort(409)
            db.execute("INSERT OR IGNORE INTO task_photos (goal,checksum,jpeg) VALUES (?,?,?)", (key,checksum,jpeg))
            photo_id = db.execute("SELECT id FROM task_photos WHERE goal=? AND checksum=?", (key,checksum)).fetchone()[0]
        return jsonify(photo_id=photo_id)

    @app.get("/api/task-photos/<int:photo_id>")
    def get_photo(photo_id):
        require_manager()
        with database() as db:
            row = db.execute("SELECT jpeg FROM task_photos WHERE id=?", (photo_id,)).fetchone()
        if row is None:
            abort(404)
        return Response(row[0], mimetype="image/jpeg")
