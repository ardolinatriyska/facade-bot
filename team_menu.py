"""Short-lived Telegram forms and preflight checks for delegated group actions."""
from dataclasses import dataclass
from datetime import datetime, timedelta
import os
import re
from uuid import uuid4

import requests

from team_roster import TEAMS, TEAM_AREAS, assignments_on, canonical, teams_on, validate_also, validate_roster

BUTTON = "ЗА КОМАНДУ"
INPUT_PREFIX = "За команду · "
ACTIONS = {
    "start": "Початок зміни", "end": "Кінець зміни",
    "pause": "Перерва команди", "resume": "Стоп перерви команди",
    "capture": "Змінити захватку", "goal": "Ціль зміни",
    "general": "Почати загальні роботи", "back": "Завершити загальні роботи",
    "return": "Завершити допомогу",
}


def help_rows(home_teams, target, day):
    """Offer an explicit destination. A matching area changes the order, never the accounting."""
    order = sorted(enumerate(TEAMS), key=lambda pair: TEAM_AREAS[pair[1]] != target["name"])
    return [[("Допомога · " + team, "help" + str(i)), ("Вказати час", "later" + str(i))]
            for i, team in order if team in teams_on(day) and any(home != team for home in home_teams)]


def weekly_changes(day):
    """Read the dashboard's effective roster, including removals from secondary teams."""
    monday = (day - timedelta(days=day.weekday())).isoformat()
    url = os.getenv("WORK_TIME_ROSTER_URL", "").rstrip("/")
    key = os.getenv("WORK_TIME_ROSTER_KEY", "")
    if not url.startswith("https://") or len(key) < 32:
        raise ValueError("Не налаштовано читання складу команд")
    response = requests.get(url + "/internal/weekly-roster", params={"monday": monday},
                            headers={"Authorization": "Bearer " + key}, timeout=5, allow_redirects=False)
    if response.status_code != 200:
        raise ValueError("Склад не підтверджено")
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("monday") != monday:
        raise ValueError("Не підтверджено тиждень")
    roster = validate_roster(payload.get("roster"), monday)
    also = validate_also(roster, payload.get("also"))
    return [(monday, {"moves": roster, "also": {n: also.get(n) for n in roster}})]


def last_closures(values, ids, today, parse_datetime):
    if not values or values[0][8:9] != ["кінець зміни"] or values[0][12:13] != ["telegram_user_id"]:
        raise ValueError("Перевірте структуру табеля")
    latest = {}
    for row in values[1:]:
        if len(row) < 13 or str(row[12]).strip() not in ids:
            continue
        if len(row) > 19 and str(row[19]).strip().upper() == "ВИКЛЮЧИТИ":
            continue
        uid = str(row[12]).strip()
        end = parse_datetime(row[8])
        if end is None:
            if row[0] == today.strftime("%d.%m.%Y"):
                raise ValueError("Не підтверджено попереднє закриття")
            continue
        ended = datetime.fromtimestamp(end, today.tzinfo)
        latest[uid] = max(latest.get(uid, ended), ended)
    return latest


def selection_state(menu, users, last_closed):
    """Do not apply a prompt to a replacement shift or a newly eligible worker."""
    state = []
    for name in menu.selected:
        uid = menu.ids.get(name)
        u = users.get(uid, {})
        state.append((uid, last_closed.get(uid), u.get("shift_id"), u.get("shift_start_time"),
                      u.get("capture_since"), dict(u.get("shift_capture") or {}), u.get("assistance"),
                      dict(u.get("selected_capture") or {}), u.get("break_start_time"),
                      u.get("total_break"), u.get("general_work_started_at"),
                      tuple(u.get("general_work_intervals", ())), u.get("foreman_started_at"),
                      tuple(u.get("foreman_intervals", ())),
                      bool(u.get("shift_started")), bool(u.get("break_active")),
                      any(u.get(k) for k in BUSY)))
    return state


def lineups(active_workers, changes, day):
    roster, also = assignments_on(changes, day)
    names, ids = {}, {}
    for worker in active_workers:
        uid = str(worker.get("telegram_user_id") or "").strip()
        name = canonical(worker["name"])
        if not name or not uid.isdecimal():
            continue
        if names.setdefault(name, uid) != uid or ids.setdefault(uid, name) != name:
            raise ValueError("Звірте прив’язку працівників до Telegram ID")
    groups = {}
    for team, baseline in teams_on(day).items():
        ordered = dict.fromkeys((*baseline, *roster))
        groups[team] = tuple(name for name in ordered if team in (roster[name], also.get(name)))
    return groups, names


BUSY = ("auto_close_in_progress", "pending_shift_start", "pending_shift_close", "pending_capture_switch",
        "pending_general_work", "pending_foreman", "pending_goal", "pending_delegate", "pending_event")


def reason(action, user, when, chat, target, last_closed):
    # An open form does not prevent receiving a shared goal on an active shift.
    busy = ("auto_close_in_progress", "pending_shift_close") if action == "goal" else BUSY
    if any(user.get(k) for k in busy):
        return "незавершена дія"
    if action == "start":
        if user.get("shift_started"):
            return "уже на зміні"
        if not target and not user.get("selected_capture"):
            return "не обрано захватку"
        if last_closed and when < last_closed:
            return "час перетинає попередню зміну"
        return ""
    if not user.get("shift_started") or not user.get("shift_id") or not user.get("shift_start_time"):
        return "немає відкритої зміни"
    if str(user.get("shift_chat_id")) != chat:
        return "зміна в іншій групі"
    if action == "goal":
        return ""
    if user.get("foreman_started_at") and action not in ("pause", "resume", "end"):
        return "бригадирський режим"
    if action == "resume" and not user.get("break_active"):
        return "не на перерві"
    if user.get("break_active") and action not in ("resume", "end"):
        return "на перерві"
    if user.get("break_active") and not user.get("break_start_time"):
        return "немає початку перерви"
    if action == "back" and not user.get("general_work_started_at"):
        return "не на загальних роботах"
    if action in ("capture", "return", "general") and user.get("general_work_started_at"):
        return "тривають загальні роботи"
    current = user.get("shift_capture") or {}
    if action == "general" and current.get("name","").casefold() == "загальні роботи":
        return "уже на загальних роботах"
    if action == "return" and not user.get("assistance"):
        return "не на допомозі"
    if action in ("capture", "return"):
        if not current or not target or target.get("project") != current.get("project"):
            return "перевірте об’єкт"
        if action == "capture" and target["name"] == current.get("name"):
            return "уже на цій захватці"
        if len(user.get("capture_switches", ())) >= 127:
            return "ліміт переходів"
        if user.get("capture_switches") and when <= user["capture_switches"][-1][0]:
            return "не пізніше попереднього переходу"
    # Do not backdate a group edit across an event already recorded for any person.
    bounds = [user.get(k) for k in ("shift_start_time", "capture_since", "break_start_time",
                                    "general_work_started_at", "foreman_started_at")]
    for k in ("dashboard_breaks", "general_work_intervals", "foreman_intervals"):
        bounds.extend(end for _, end in user.get(k, ()))
    if when < max(t for t in bounds if t):
        return "раніше останньої події"
    if (action == "end" and when == user["shift_start_time"]
            or action == "back" and when == user.get("general_work_started_at")
            or action == "resume" and when == user.get("break_start_time")):
        return "нульова тривалість"
    return ""


@dataclass(frozen=True)
class Proposal:
    request_id: str
    action: str
    when: datetime
    # One row per unique person. A single optional shared goal belongs to the batch.
    eligible: tuple
    skipped: tuple
    goal: str
    help_team: str = ""
    goal_existing: tuple = ()


class TeamMenu:
    """Single-author, short-lived inline form with no direct access to the bot's state."""

    def __init__(self, context, allowed, active_workers, changes, captures, now):
        if not allowed:
            raise PermissionError("Потрібне право позначати за команду")
        self.context = context  # actor, chat, topic
        self.created = now
        self.groups, self.ids = lineups(active_workers, changes, now.date().isoformat())
        self.primary = assignments_on(changes, now.date().isoformat())[0]
        self.help_team = ""
        self.return_available = False
        self.names = tuple(dict.fromkeys(n for group in self.groups.values() for n in group))
        self.captures = tuple(dict(c) for c in captures if c.get("name") and
                              c["name"].casefold() != "загальні роботи" and len(c["name"]) <= 240)
        self.nonce = uuid4().hex[:16]
        self.version = 0
        self.selected = ()
        self.action = ""
        self.target = None
        self.goal = ""
        self.stage = "team"
        self.prompt_id = None
        self.intent = None
        self.last_closed = {}

    def rows(self):
        if self.stage == "done":
            return []
        lines = []
        if self.stage == "team":
            lines = [[(t + " · " + str(len(names)), "team"+str(i))] for i,(t,names) in enumerate(self.groups.items())]
            lines.append([("Обрати вручну", "custom")])
        elif self.stage == "people":
            choices = [(("✓ " if n in self.selected else "○ ") + n, "who"+str(i)) for i,n in enumerate(self.names)
                       if n in self.current]
            lines = [choices[i:i+2] for i in range(0,len(choices),2)]
            if self.selected:
                for a,b in (("start","end"),("pause","resume"),("capture","goal")):
                    lines.append([(ACTIONS[a],a),(ACTIONS[b],b)])
                lines.append([("Загальні роботи","modes")])
                if self.return_available:
                    lines.append([(ACTIONS["return"], "return")])
        elif self.stage == "modes":
            lines = [[(ACTIONS[k],k)] for k in ("general","back")]
        elif self.stage == "area":
            if self.action == "start":
                lines.append([("Кожному свою","own")])
            lines.extend([[(c["name"],"area"+str(i))] for i,c in enumerate(self.captures)])
        elif self.stage == "time":
            if self.action == "start":
                lines.append([("Змінити ціль" if self.goal else "Додати ціль","text")])
            lines.append([("Зараз","now"),("Вказати час","manual")])
            if self.action == "capture":
                lines.extend(help_rows({self.primary[n] for n in self.selected}, self.target, self.created.date().isoformat()))
        if self.stage != "team":
            lines.append([("Назад","prev"),("Скасувати","cancel")])
        else:
            lines.append([("Скасувати","cancel")])
        return lines

    def markup(self, bot_module):
        markup = bot_module.InlineKeyboardMarkup()
        for row in self.rows():
            markup.row(*(bot_module.InlineKeyboardButton(text, callback_data=self.key+code) for text,code in row))
        return markup

    def prompt(self, now, users, last_closed):
        if self.stage == "team":
            return "За команду · Оберіть склад"
        if self.stage == "people":
            return f"За команду · Обрано: {len(self.selected)} з {len(self.current)}"
        if self.stage == "modes":
            return "Загальні роботи · Оберіть дію"
        if self.stage == "done":
            return ""
        if self.stage == "area":
            return f"{ACTIONS[self.action]} · Оберіть захватку"
        draft = self.preview(now,users,last_closed)
        accepted = {uid for uid, _, _ in draft.eligible}
        names = [n for n in self.selected if self.ids.get(n) in accepted]
        lines = [f"{ACTIONS[self.action]} · {len(names)} з {len(self.selected)}", ", ".join(names)]
        if self.target:
            lines.append(self.target["name"])
        if self.help_team:
            lines.append("Допомога команді " + self.help_team)
        if self.goal:
            lines.append(f"Ціль для {len(accepted) + len(draft.goal_existing)}: " + self.goal[:240])
        lines.extend(f"{n}: {problem}" for n,problem in draft.skipped)
        if self.action == "end":
            lines.append("Один час завершення. Кожен здає звіт окремо.")
        return INPUT_PREFIX + "\n".join(line for line in lines if line)

    def question(self):
        return {
            "manual": "Вкажіть час у відповіді на це повідомлення (ГГ:ХХ).",
            "text": "Напишіть спільну ціль одним повідомленням (до 3000 знаків).",
            "time": "Коли зафіксувати дію?",
        }.get(self.stage, "")

    @property
    def key(self):
        return f"tm:{self.nonce}:{self.version}:"

    def handle(self, context, allowed, now, users, last_closed, *, callback=None, reply=None):
        """Pass only input matched to this form. Serialize with shift transitions."""
        if not allowed or self.context != context:
            raise PermissionError("Чуже меню")
        if (self.stage == "done" or now < self.created or now-self.created >= timedelta(minutes=10)
                or now.date() != self.created.date()):
            raise ValueError("Відкрийте нове меню")
        when = now
        if callback is not None:
            code = callback.removeprefix(self.key)
            if not callback.startswith(self.key) or code not in {k for row in self.rows() for _,k in row}:
                raise ValueError("Застаріла кнопка")
        elif self.stage == "manual":
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d",reply or ""):
                raise ValueError("Введіть ГГ:ХХ")
            when = now.replace(hour=int(reply[:2]),minute=int(reply[3:]),second=0,microsecond=0)
            if when > now:
                raise ValueError("Час у майбутньому")
            code = "now"
        elif self.stage == "text" and reply and 0 < len(reply.strip()) <= 3000:
            self.goal = reply.strip()
            code = "now" if self.action == "goal" else "clock"
        else:
            raise ValueError("Немає запиту на таку відповідь")
        self.version += 1
        if code.startswith(("help","later")):
            self.help_team = tuple(TEAMS)[int(code[-1])]
            code = "now" if code.startswith("help") else "manual"
        elif code in ("prev", "manual", "cancel") or code in ACTIONS:
            self.help_team = ""
        if code == "cancel":
            self.stage = "done"
        elif code == "prev":
            self.stage = {"people":"team","manual":"time","modes":"people","area":"people",
                          "text":"time" if self.action == "start" else "people",
                          "time":"area" if self.action in ("capture","start") else "people"}[self.stage]
        elif code.startswith("team") or code == "custom":
            self.current = self.names if code == "custom" else tuple(self.groups.values())[int(code[4:])]
            self.selected = () if code == "custom" else self.current
            self.stage = "people"
        elif code.startswith("who"):
            name = self.names[int(code[3:])]
            self.selected = tuple(n for n in self.current if (n in self.selected) != (n == name))
        elif code in ACTIONS:
            self.action, self.target, self.goal = code, None, ""
            self.stage = {"start":"area","capture":"area","goal":"text"}.get(code,"time")
        elif code.startswith("area") or code == "own":
            self.target = None if code == "own" else self.captures[int(code[4:])]
            self.stage = "time"
        elif code == "now":
            proposal = self.preview(when,users,last_closed)
            if proposal.eligible or proposal.goal_existing:
                self.stage = "done"
            elif self.stage == "time":
                self.help_team = ""
            return proposal
        else:
            self.stage = "time" if code == "clock" else code
        return None

    def preview(self, when, users, last_closed):
        if self.stage not in ("time","manual","text") or not self.action:
            raise ValueError("Спочатку виберіть дію")
        eligible, skipped, existing = [], [], []
        for name in self.selected:
            uid = self.ids.get(name)
            user = users.get(uid,{})
            target = (user.get("assistance") or {}).get("origin") if self.action == "return" else self.target
            issue = reason(self.action,user,when,str(self.context[1]),target,last_closed.get(uid)) if uid else "немає активного профілю"
            if (self.action == "start" and self.goal and uid and user.get("shift_started")
                    and not reason("goal", user, when, str(self.context[1]), None, None)
                    and user["shift_start_time"].date() == when.date()
                    and user["shift_start_time"] <= when):
                existing.append(uid)
            if not issue and self.help_team:
                if self.primary[name] == self.help_team:
                    issue = "це своя команда"
                elif user.get("assistance"):
                    issue = "вже допомагає"
                elif len(user.get("capture_switches", ())) >= 126:
                    issue = "не залишиться переходу для повернення"
                elif user["shift_capture"]["name"].casefold() == "загальні роботи":
                    issue = "спершу оберіть основну захватку"
            capture = (self.target or user.get("selected_capture")) if self.action == "start" else (
                target or user.get("shift_capture"))
            if not issue and self.action in ("start", "capture", "return") and capture not in self.captures:
                issue = "захватка недоступна"
            if issue:
                skipped.append((name, issue))
                continue
            eligible.append((uid,user.get("shift_id"),dict(capture or {})))
        return Proposal(self.nonce,self.action,when,tuple(eligible),tuple(skipped),self.goal,self.help_team,tuple(existing))
