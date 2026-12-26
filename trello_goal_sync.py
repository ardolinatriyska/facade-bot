"""One-way Trello projection of shift goals. No Telegram or Sheets writes."""

import json
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests


KYIV = ZoneInfo("Europe/Kyiv")
GOAL_KEY = r"goal-(?:tag-)?[a-f0-9]{32}"
TRELLO_ID = r"[a-f0-9]{24}"
OWNER = re.compile(rf"\AРахуй · ({GOAL_KEY})\n")
TITLE_PREFIX = re.compile(r"^\[Рахуй(?: · частково)?\] ")
NOTES = "\n\n---\n\nНотатки Trello:"
REPORT_SHEET = "Звіти змін"
REPORT_COLUMNS = ("shift_id", "дата", "telegram_user_id", "telegram_chat_id", "кінець зміни", "відповіді по цілях")
ANSWER_LABELS = {"done": "Виконано", "partial": "Частково", "no": "Не виконано", "skipped": "Без відповіді"}
STATES = {
    "заплановано": "Заплановано",
    "у процесі": "У процесі",
    "частково": "Частково",
    "виконано": "Виконано",
    "не виконано": "Не виконано",
}


class SyncError(Exception):
    pass


def one_line(value):
    return " ".join(value.split())


def comparable(value):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold()))


def shorten(text, length):
    return text if len(text) <= length else text[:length - 1].rstrip() + "…"


@dataclass(frozen=True)
class Goal:
    key: str
    day: date
    plan: str
    capture: str
    people: tuple[str, ...]
    status: str
    shift_id: str
    member_ids: tuple[str, ...]

    @property
    def complete(self):
        return self.status == "Виконано"

    @property
    def prefix(self):
        return "[Рахуй · частково] " if self.status == "Частково" else "[Рахуй] "

    @property
    def title(self):
        workers = shorten(", ".join(self.people), 70)
        subject = shorten(one_line(self.plan), 105)
        return f"{self.prefix}{workers} · {subject} · {self.day:%d.%m}"

    def description(self, answers, carried=None):
        plan = self.plan.replace(NOTES, "\n\nНотатки з плану:\n")
        report = ""
        if answers:
            lines = []
            for uid, name in zip(self.member_ids, self.people):
                if uid in answers:
                    status, note = answers[uid]
                    lines.append(f"{name}: {ANSWER_LABELS[status]}" + (f" · {note}" if note else ""))
            report = "\n\nЗвіт за ціллю:\n" + "\n".join(lines)
        next_day = f"\nПеренесено на: {carried:%d.%m.%Y}" if carried else ""
        return (
            f"Рахуй · {self.key}\n"
            f"Дата: {self.day:%d.%m.%Y}\n"
            f"Захватка: {self.capture or 'Не вказано'}\n"
            f"Виконавці: {', '.join(self.people)}\n"
            f"Тип: {'Групова' if len(self.member_ids) > 1 else 'Особиста'}\n"
            f"Статус: {self.status}{next_day}\n\n{plan}{report}{NOTES}"
        )


def read_goals(values, project, today):
    required = {"goal_id", "shift_id", "дата", "обʼєкт", "захватка", "учасники", "participant_ids",
                "відповідальний", "responsible_id", "підпроцес", "статус"}
    if not values or not isinstance(values[0], list):
        raise SyncError("Missing shift goal headers.")
    headers = [str(h).strip() for h in values[0]]
    if not required <= set(headers) or any(headers.count(h) != 1 for h in required):
        raise SyncError("Unexpected shift goal headers.")

    seen, ambiguous = {}, set()
    expected = comparable(project)
    for row in values[1:]:
        record = dict(zip(headers, map(str, row)))
        if comparable(record.get("обʼєкт", "")) != expected:
            continue
        key = record.get("goal_id", "").strip()
        if not re.fullmatch(GOAL_KEY, key):
            continue
        state = STATES.get(record.get("статус", "").strip().casefold())
        plan = record.get("підпроцес", "").strip()
        names = record.get("учасники", "") or record.get("відповідальний", "")
        people = tuple(one_line(name) for name in names.split(";") if name.strip())
        raw_ids = record.get("participant_ids", "") or record.get("responsible_id", "")
        ids = tuple(part.strip() for part in raw_ids.split(";") if part.strip())
        shift_id = record.get("shift_id", "").strip()
        try:
            day = datetime.strptime(record.get("дата", ""), "%d.%m.%Y").date()
        except ValueError:
            continue
        valid_members = (len(people) == len(ids) == len(set(ids)) and bool(ids)
                         and all(re.fullmatch(r"[0-9]{1,20}", uid) for uid in ids))
        goal = (Goal(key, day, plan[:4096], one_line(record.get("захватка", "")), people, state, shift_id, ids)
                if state and plan and shift_id and valid_members and day <= today else None)
        if key in seen and seen[key] != goal:
            ambiguous.add(key)
        seen[key] = goal
    return [goal for key, goal in seen.items() if goal is not None and key not in ambiguous], len(ambiguous)


def read_goal_answers(values, goals, chat_id):
    by_key = {goal.key: goal for goal in goals}
    latest = {}
    for shift_id, day, uid, chat, end, raw in values:
        if chat != chat_id or not shift_id or not raw:
            continue
        try:
            ended = datetime.strptime(end, "%d.%m.%Y %H:%M:%S")
            answers = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if day != ended.strftime("%d.%m.%Y") or not isinstance(answers, list):
            continue
        for item in answers:
            if (not isinstance(item, dict) or not isinstance(item.get("goal_id"), str)
                    or not isinstance(item.get("status"), str) or item["status"] not in ANSWER_LABELS):
                continue
            goal = by_key.get(item["goal_id"])
            if (not goal or uid not in goal.member_ids or not goal.day <= ended.date() <= goal.day + timedelta(days=1)
                    or (len(goal.member_ids) == 1 and shift_id != goal.shift_id)):
                continue
            raw_note = item.get("note")
            note = one_line(raw_note[:240]) if isinstance(raw_note, str) else ""
            # Mirror only the per-goal comment, not private photo or other links.
            note = re.sub(r"(?:https?://|t\.me/)\S+", "", note, flags=re.IGNORECASE).strip()
            answer = (item["status"], note if item["status"] != "skipped" else "")
            key = (goal.key, uid)
            current = latest.get(key)
            if current is None or ended > current[0]:
                latest[key] = (ended, answer)
            elif ended == current[0] and answer != current[1]:
                latest[key] = (ended, None)
    grouped = defaultdict(dict)
    for (key, uid), (_, answer) in latest.items():
        if answer is not None:
            grouped[key][uid] = answer
    return grouped


def goal_outcome(goal, answers, today):
    statuses = {status for status, _ in answers.values()}
    reported = bool(goal.member_ids) and set(goal.member_ids) == answers.keys()
    if goal.complete or (reported and statuses == {"done"}):
        return replace(goal, status="Виконано"), None
    if "partial" in statuses or (reported and "done" in statuses):
        goal = replace(goal, status="Частково")
    elif reported and "no" in statuses and goal.status != "Частково":
        goal = replace(goal, status="Не виконано")
    # An unfinished card gets one next-day placement, not a new copy every night.
    return goal, goal.day + timedelta(days=1) if reported or goal.day < today else None


def plan_sync(goals, cards, *, today, today_list, tomorrow_list, done_list, reports=None):
    """Prepare changes to managed cards only; never take over manual ones."""
    managed = defaultdict(list)
    manual = set()
    for card in cards:
        marker = OWNER.match(card["desc"])
        if marker:
            managed[marker[1]].append(card)
        elif not card["closed"] and card["idList"] == today_list:
            manual.add(comparable(card["name"]))

    actions, counts = [], Counter()
    for goal in goals:
        answers = (reports or {}).get(goal.key, {})
        goal, carried = goal_outcome(goal, answers, today)
        destination = done_list if goal.complete else tomorrow_list if carried and carried > today else today_list
        matches = managed[goal.key]
        if len(matches) > 1:
            counts["ambiguous_cards"] += 1
            continue
        if not matches:
            if goal.day != today:
                continue
            first_line = goal.plan.splitlines()[0]
            candidates = {comparable(goal.plan), comparable(first_line), comparable(goal.title)}
            if not candidates.isdisjoint(manual):
                counts["manual_match"] += 1
                continue
            actions.append(("POST", "/cards", {
                "name": goal.title, "desc": goal.description(answers, carried), "pos": "bottom",
                "idList": destination,
            }))
            counts["create"] += 1
            continue

        card = matches[0]
        if (card["closed"] or card["idList"] not in {today_list, tomorrow_list, done_list}
                or (card["idList"] == done_list and not goal.complete)):
            counts["left_as_is"] += 1
            continue
        _, delimiter, notes = card["desc"].partition(NOTES)
        if not delimiter:
            counts["left_as_is"] += 1
            continue
        fields = {}
        desc = goal.description(answers, carried) + notes
        if card["desc"] != desc:
            fields["desc"] = desc
        name = TITLE_PREFIX.sub(goal.prefix, card["name"], count=1)
        if name != card["name"]:
            fields["name"] = name
        if card["idList"] != destination:
            fields["idList"] = destination
        if fields:
            actions.append(("PUT", f"/cards/{card['id']}", fields))
            counts["update"] += 1
    return actions, counts


class Trello:
    def __init__(self, session, key, token):
        if not all(re.fullmatch(r"[A-Za-z0-9_-]{16,200}", value) for value in (key, token)):
            raise SyncError("A Trello API key and token are required.")
        self.session = session
        self.headers = {
            "Authorization": f'OAuth oauth_consumer_key="{key}", oauth_token="{token}"',
            "Accept": "application/json",
        }

    def request(self, method, path, *, params=None, fields=None):
        response = self.session.request(
            method, f"https://api.trello.com/1{path}", headers=self.headers,
            params=params, json=fields, timeout=12, allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise SyncError(f"Trello returned HTTP {response.status_code}.")
        return response.json()

    def fetch(self, board_id, today_list, tomorrow_list, done_list):
        targets = (board_id, today_list, tomorrow_list, done_list)
        if len(set(targets)) != 4 or not all(re.fullmatch(TRELLO_ID, value) for value in targets):
            raise SyncError("Configure the exact Trello board and three list IDs.")
        path = f"/boards/{board_id}"
        board = self.request("GET", path, params={"fields": "id,closed,prefs"})
        if (board.get("id") != board_id or board.get("closed") is not False
                or board.get("prefs", {}).get("permissionLevel") not in {"private", "org"}):
            raise SyncError("The Trello board must be open and non-public.")
        lists = self.request("GET", path + "/lists", params={"filter": "open", "fields": "id,name,closed"})
        names = {item["id"]: comparable(item["name"]) for item in lists if item["closed"] is False}
        if (names.get(today_list) != "сьогодні" or names.get(tomorrow_list) != "завтра"
                or names.get(done_list) not in {"виконане", "виконані", "викнонані"}):
            raise SyncError("Check the destinations for the open Today, Tomorrow and Done lists.")
        cards = self.request("GET", path + "/cards/all", params={
            "fields": "id,name,desc,idList,closed", "limit": 1000,
        })
        if not isinstance(cards, list) or len(cards) >= 1000 or any(
                not isinstance(card, dict) or not all(isinstance(card.get(k), str) for k in ("name", "desc", "idList"))
                or not re.fullmatch(TRELLO_ID, str(card.get("id", ""))) or type(card.get("closed")) is not bool
                for card in cards):
            raise SyncError("Could not verify the complete Trello card index.")
        return cards


def combine_report_columns(blocks):
    if tuple(tuple(block[0]) if block else () for block in blocks) != (
            REPORT_COLUMNS[:3], REPORT_COLUMNS[3:5], REPORT_COLUMNS[5:]):
        raise SyncError("Unexpected shift report headers.")
    identity, timing, answers = blocks
    joined = []
    for i, row in enumerate(identity[1:], start=1):
        if len(row) != 3 or i >= len(timing) or len(timing[i]) != 2 or i >= len(answers) or not answers[i]:
            continue
        joined.append(tuple(map(str, [*row, *timing[i], answers[i][0]])))
    return joined


def read_source_values():
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.service_account import Credentials

    scope = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
    if os.getenv("GOOGLE_CREDENTIALS_FILE"):
        credentials = Credentials.from_service_account_file(os.environ["GOOGLE_CREDENTIALS_FILE"], scopes=scope)
    else:
        credentials = Credentials.from_service_account_info(json.loads(os.environ["GOOGLE_CREDENTIALS"]), scopes=scope)
    sheet = quote(os.environ["SHEET_ID"], safe="")
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet}"

    def checked(response):
        if not 200 <= response.status_code < 300:
            raise SyncError(f"Google Sheets returned HTTP {response.status_code}.")
        return response.json()

    with AuthorizedSession(credentials) as session:
        specs = checked(session.get(url, params={
            "fields": "sheets(properties(title,gridProperties(columnCount)))",
        }, timeout=12))
        widths = {item["properties"]["title"]: item["properties"]["gridProperties"]["columnCount"]
                  for item in specs["sheets"] if "gridProperties" in item["properties"]}
        ranges = ["'Цілі змін'!A1:V"]
        # M is added only when the first per-goal report is saved. Do not read H:L.
        if widths.get(REPORT_SHEET, 0) >= 13:
            ranges.extend(f"'{REPORT_SHEET}'!{cells}" for cells in ("A1:C", "F1:G", "M1:M"))
        result = checked(session.get(url + "/values:batchGet", params=[
            ("valueRenderOption", "FORMATTED_VALUE"), *(("ranges", cells) for cells in ranges),
        ], timeout=12))
        blocks = [item.get("values", []) for item in result["valueRanges"]]
        if len(blocks) != len(ranges):
            raise SyncError("Incomplete shift goal snapshot.")
        return blocks[0], combine_report_columns(blocks[1:]) if len(blocks) > 1 else []


def run():
    apply = os.getenv("TRELLO_SYNC_ENABLED") == "1"
    today = datetime.now(KYIV).date()
    project = os.getenv("TRELLO_GOAL_PROJECT", "Well Place").strip()
    if not project:
        raise SyncError("A source project is required.")
    chat = os.getenv("TRELLO_REPORT_CHAT_ID") or os.getenv("WORK_TIME_CHAT_ID", "")
    if not re.fullmatch(r"-100[0-9]{1,20}", chat):
        raise SyncError("Configure the Telegram group ID for shift reports.")
    goal_values, report_values = read_source_values()
    goals, ambiguous = read_goals(goal_values, project, today)
    reports = read_goal_answers(report_values, goals, chat)
    board, active, tomorrow, complete = [os.environ[key] for key in (
        "TRELLO_BOARD_ID", "TRELLO_TODAY_LIST_ID", "TRELLO_TOMORROW_LIST_ID", "TRELLO_DONE_LIST_ID",
    )]
    with requests.Session() as session:
        trello = Trello(session, os.environ["TRELLO_API_KEY"], os.environ["TRELLO_TOKEN"])
        cards = trello.fetch(board, active, tomorrow, complete)
        actions, counts = plan_sync(goals, cards, today=today, today_list=active, tomorrow_list=tomorrow,
                                    done_list=complete, reports=reports)
        if apply:
            for method, path, fields in actions:
                # Never retry an uncertain create until a new card index has been read.
                trello.request(method, path, fields=fields)
    print(json.dumps({
        "day": today.isoformat(), "mode": "apply" if apply else "preview",
        "today_goals": sum(g.day == today for g in goals), "conflicting_source_goals": ambiguous, **counts,
    }))


if __name__ == "__main__":
    try:
        run()
    except SyncError as error:
        sys.exit(str(error))
    except Exception as error:
        sys.exit(f"Trello goal sync stopped: {type(error).__name__}")
