"""Read-only Well Place 2 weekly figures. Never import the polling bot here."""
import json
import os
import re
from datetime import datetime, timedelta

from team_roster import assignments_on, canonical, reconcile, validate_roster
from work_time_history import KYIV, parse_datetime, sheet_rows

CHAT = "-1004258418040"


def read_tables():
    import gspread
    from google.oauth2.service_account import Credentials

    scopes = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
    path = os.getenv("GOOGLE_CREDENTIALS_FILE")
    creds = (Credentials.from_service_account_file(path, scopes=scopes) if path else
             Credentials.from_service_account_info(json.loads(os.environ["GOOGLE_CREDENTIALS"]), scopes=scopes))
    sheet = gspread.authorize(creds).open_by_key(os.environ["SHEET_ID"])
    if sheet.title.strip().casefold() != "well place 2":
        raise ValueError("Це не Well Place 2")
    titles = {tab.title.strip(): tab.title for tab in sheet.worksheets()}
    tasks = titles.get("Події") or titles.get("Питання")
    ranges = ["'Зміни'!A:W", "'Працівники'!A:E", "'Цілі змін'!A:X", "'Звіти змін'!A:J"]
    if tasks:
        ranges.append(f"'{tasks}'!A:O")
    data = sheet.values_batch_get(ranges, params={"valueRenderOption": "FORMATTED_VALUE"})
    rows = [block.get("values", []) for block in data["valueRanges"]]
    if len(rows) != len(ranges):
        raise ValueError("Неповна відповідь таблиці")
    return rows


def records(rows, required):
    headers = [str(h).strip().casefold() for h in rows[0]] if rows else []
    if not set(required).issubset(headers):
        raise ValueError("Змінились колонки таблиці: " + ", ".join(sorted(set(required) - set(headers))))
    for values in rows[1:]:
        yield {h: str(v if v is not None else "").strip() for h, v in zip(headers, values) if h}


def clean(text):
    text = str(text or "").strip()
    if re.fullmatch(r"(?:тест|test)(?:[\s#._-]*\d+)?[.!]?", text, re.I):
        return ""
    return re.sub(r"https?://\S+|@\w+|\b\S+@\S+|\+?\d[\d ()-]{8,}\d", "[вилучено]", text)


def hm(seconds):
    hours, tail = divmod(seconds, 3600)
    return f"{hours}:{tail // 60:02d}:{tail % 60:02d}"


def week_start(week=None):
    if not week:
        today = datetime.now(KYIV).date()
        return today - timedelta(days=today.weekday())
    return datetime.strptime(week + "-1", "%G-W%V-%u").date()


def weekly_data(tables, monday, chat=CHAT, *, roster=None, also=None):
    shifts, workers, goals, reports, *optional = tables
    day = monday.isoformat()
    if roster is None:
        roster, default_also = assignments_on((), day)
        if also is None:
            also = default_also
    team_of = validate_roster(roster, day)
    aliases = json.loads(os.getenv("WORK_TIME_PERSON_ALIASES") or "{}")

    def person(uid):
        return aliases.get(uid, uid)

    days = {(monday + timedelta(days=i)).strftime("%d.%m.%Y") for i in range(7)}
    directory = {}
    for row in workers[1:]:
        if len(row) >= 2 and row[0] and canonical(row[1]):
            directory[person(str(row[0]).strip())] = canonical(row[1])

    expected = {0: "дата", 1: "працівник", 3: "чистий час", 7: "початок зміни", 8: "кінець зміни",
                12: "telegram_user_id", 13: "telegram_chat_id"}
    if not shifts or any(i >= len(shifts[0]) or shifts[0][i].strip().casefold() != h for i, h in expected.items()):
        raise ValueError("Невідома структура табеля")
    selected = [r for r in shifts[1:] if r and str(r[0]).strip() in days and
                (len(r) <= 13 or str(r[13]).strip() in ("", chat))]
    items = list(sheet_rows(selected, chat, roster=workers[1:]))
    if len(items) != len(selected):
        raise ValueError("Не вдалося прочитати всі зміни тижня")
    ledger, accounting = reconcile(items, aliases, roster=team_of, also=also)
    # Each worker's personal hours stay in one roll call. Team totals reflect transfers.
    teams = {g["name"]: {"hours": {p["name"]: hm(p["seconds"] + p["sent"] - p["received"])
                                   for p in g["members"] if p["home"]},
                          "assistance": [{"worker": p["name"], "time": hm(p["received"])}
                                         for p in g["members"] if p["received"]],
                          "total": hm(g["seconds"]), "shifts": g["shifts"], "area": g["area"], "lineup": g["lineup"],
                          "plans": [], "reports": [], "completed_tasks": []}
             for g in accounting["teams"]}
    by_start = {(uid, r["start"]): r["member"] for (uid, _), r in ledger.items() if r["start"] is not None}
    identities = {uid: r["member"] for (uid, _), r in ledger.items()}

    matched, by_shift = {}, {}
    for r in records(reports, ["shift_id", "дата", "telegram_user_id", "telegram_chat_id", "кінець зміни", "що зроблено"]):
        key = (person(r.get("telegram_user_id")), parse_datetime(r.get("кінець зміни")))
        if r.get("telegram_chat_id") != chat or key not in ledger:
            continue
        if r.get("дата") != datetime.fromisoformat(ledger[key]["day"]).strftime("%d.%m.%Y"):
            continue
        matched[key] = r
        if r.get("shift_id"):
            by_shift[r["shift_id"]] = ledger[key]["member"]
    for key, r in matched.items():
        name, capture = ledger[key]["member"], ledger[key]["capture"]
        if name not in team_of:
            continue
        note, result = clean(r.get("що зроблено")), clean(r.get("цілі"))
        if note or result:
            teams[team_of[name]]["reports"].append(
                {"date": r["дата"], "worker": name, "place": clean(capture), "work": note, "figures": result})

    seen = set()
    for g in records(goals, ["goal_id", "shift_id", "дата", "participant_ids", "підпроцес", "факт"]):
        if g.get("дата") not in days or g.get("статус", "").casefold() in {"скасовано", "видалено", "виключити"}:
            continue
        owner = by_shift.get(g.get("shift_id")) or by_start.get(
            (person(g.get("responsible_id")), parse_datetime(g.get("початок зміни"))))
        text = clean(g.get("підпроцес"))
        key = g.get("goal_id") or (g.get("shift_id"), text, g.get("participant_ids"))
        if not owner or not text or key in seen:
            continue
        seen.add(key)
        participants = {person(i.strip()) for i in g.get("participant_ids", "").split(";")}
        members = {identities.get(i) or directory.get(i) for i in participants}
        members.discard(None)
        members.add(owner)
        for team in {team_of[m] for m in members if m in team_of}:
            teams[team]["plans"].append({
                "date": g["дата"], "members": sorted(members.intersection(teams[team]["hours"])), "shared": len(members) > 1,
                "place": clean(g.get("захватка")), "plan": text, "target": clean(g.get("план")),
                "unit": clean(g.get("одиниця")), "actual": (clean(g.get("факт")) or None) if team_of.get(owner) == team else None,
            })

    if optional and optional[0]:
        task_rows = optional[0]
        # In the legacy "Питання " tab A and E have no usable headers.
        headers = [str(h).strip().casefold() for h in task_rows[0]]
        if len(headers) < 7 or headers[1] not in {"тема", "тип", "тип події"} or "виконавець" not in headers[6]:
            raise ValueError("Невідомі колонки завдань")
        for cells in task_rows[1:]:
            row = [str(v or "").strip() for v in cells] + [""] * len(headers)
            if "telegram_chat_id" in headers and row[headers.index("telegram_chat_id")] != chat:
                continue
            name, task = canonical(row[6]), clean(row[3])
            if name in team_of and task and row[0] in days and row[1] == "Завдання" and row[4].casefold() == "виконано":
                done = teams[team_of[name]]["completed_tasks"]
                item = {"created": row[0], "worker": name, "task": task}
                if item not in done:
                    done.append(item)

    return {"week": monday.strftime("%G-W%V"), "monday": monday.isoformat(),
            "sunday": (monday + timedelta(days=6)).isoformat(), "teams": teams,
            "unassigned": sorted(p["name"] for p in accounting["outside"]["members"]),
            "accounting": accounting}
