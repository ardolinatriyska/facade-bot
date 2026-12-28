from email.mime import message
import os
from dotenv import load_dotenv

load_dotenv()

import json
import re
import base64
from functools import wraps
from types import SimpleNamespace
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from difflib import SequenceMatcher
from html import escape
import gspread
from google.oauth2.service_account import Credentials
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import team_menu
import daily_payments
from work_time_feed import WorkTimeFeed, assist_labels, capture_spans, manager_ids, token_shape, valid_capture_spans
from work_time_history import parse_datetime as parse_sheet_datetime, parse_duration, read_history

import telebot
from telebot.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyParameters,
)


TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TOKEN")
SHEET_ID = os.getenv("SHEET_ID")
GOOGLE_CREDENTIALS = os.getenv("GOOGLE_CREDENTIALS")
GOOGLE_CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
MATERIALS_CHAT_ID = os.getenv("MATERIALS_CHAT_ID")
MATERIALS_THREAD_ID = os.getenv("MATERIALS_THREAD_ID")

# "Події" у WellPlaceBOT. Ця тема має ідентифікатор 1 у посиланні Telegram.
WEATHER_CHAT_ID = -1004258418040
WEATHER_THREAD_ID = 1
EVENTS_CHAT_ID = os.getenv("EVENTS_CHAT_ID", str(WEATHER_CHAT_ID))
EVENTS_THREAD_ID = os.getenv("EVENTS_THREAD_ID", str(WEATHER_THREAD_ID))
BOT_TOPIC_CHAT_ID = os.getenv("BOT_TOPIC_CHAT_ID", str(WEATHER_CHAT_ID))
BOT_TOPIC_THREAD_ID = os.getenv("BOT_TOPIC_THREAD_ID", "82")
GENERAL_WORK_THREAD_ID = os.getenv("GENERAL_WORK_THREAD_ID", "359")
GENERAL_WORK_CAPTURE_ID = os.getenv("GENERAL_WORK_CAPTURE_ID", "well-place-general-works")
# Personal controls are deliberately independent of worker roles and dashboard access.
FOREMAN_ID = 1890913278
FOREMAN_EVENTS_MENU = os.getenv("FOREMAN_EVENTS_MENU", "").strip() == "1"
TEAM_ACTIONS_ENABLED = os.getenv("TEAM_ACTIONS_ENABLED", "").strip() == "1"
DAILY_PAYMENTS_ENABLED = os.getenv("DAILY_PAYMENTS_ENABLED", "").strip() == "1"
FOREMAN_BUTTONS = {"БРИГАДИР+": "start", "БРИГАДИР-": "end"}
CALCULATIONS_CHAT_ID = os.getenv("CALCULATIONS_CHAT_ID", str(WEATHER_CHAT_ID))
CALCULATIONS_THREAD_ID = os.getenv("CALCULATIONS_THREAD_ID")
SASHA_RECEIPT_ALLOWED_USER_IDS = frozenset(
    item
    for item in re.split(
        r"[,;\s]+",
        os.getenv(
            "SASHA_RECEIPT_ALLOWED_USER_IDS",
            "1890913278,5665169791",
        ).strip(),
    )
    if item
)
WEATHER_LATITUDE = 49.8157
WEATHER_LONGITUDE = 24.1346
WEATHER_ALBUM_CHAT_ID = os.getenv("WEATHER_ALBUM_CHAT_ID", "").strip()

KYIV_TZ = ZoneInfo("Europe/Kyiv")

if not TOKEN:
    raise ValueError("TOKEN is not set")

bot = telebot.TeleBot(TOKEN)
BOT_INFO = bot.get_me()
BOT_USERNAME = BOT_INFO.username
BOT_ID = BOT_INFO.id
MATERIAL_WRITE_LOCK = threading.RLock()
SHIFT_TRANSITION_LOCK = threading.RLock()
WEEKLY_SUMMARY_LOCK = threading.RLock()
WEEKLY_SUMMARY_LAST_CHECK_DATE = None
work_time_feed = WorkTimeFeed.from_env()


def serialize_shift_transition(function):
    @wraps(function)
    def locked(*args, **kwargs):
        with SHIFT_TRANSITION_LOCK:
            return function(*args, **kwargs)
    return locked

WEEKLY_SUMMARY_SHEET = "Підсумок захваток"
WEEKLY_SUMMARY_FIRST_ROW = 4
WEEKLY_SUMMARY_BLOCK_ROWS = 18
WEEKLY_SUMMARY_LAST_COLUMN_INDEX = 12
WEEKLY_SUMMARY_MIN_FUTURE_WEEKS = 26
WEEKLY_SUMMARY_TARGET_FUTURE_WEEKS = 52


def serialized_material_write(function):
    """Keep stock read-modify-write sequences ordered inside one bot process."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        with MATERIAL_WRITE_LOCK:
            return function(*args, **kwargs)

    return wrapped

DIALOG_GOAL_TEXT = (
    "Моя задача — допомогти підготувати дані для акту приймання-передачі виконаних робіт.\n"
    "Можу допомогти уточнити:\n"
    "1. обʼєкт;\n"
    "2. захватку;\n"
    "3. вид робіт;\n"
    "4. період виконання;\n"
    "5. працівників;\n"
    "6. години;\n"
    "7. примітки до акту."
)
def is_direct_message_to_bot(message):
    if message.chat.type == "private":
        return True

    text = message.text or ""

    if BOT_USERNAME and f"@{BOT_USERNAME}" in text:
        return True

    if message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user.id == BOT_ID

    return False

def handle_dialog_message(message):
    user_name = get_user_name(message)
    text = (message.text or "").replace(f"@{BOT_USERNAME}", "").strip()

    if not text:
        reply = (
            f"{user_name}, я на звʼязку.\n\n"
            f"{DIALOG_GOAL_TEXT}\n\n"
            "Напишіть, що саме потрібно підготувати або уточнити."
        )
    else:
        reply = (
            f"{user_name}, прийняв повідомлення.\n\n"
            f"Текст звернення:\n{text}\n\n"
            f"{DIALOG_GOAL_TEXT}\n\n"
            "Для підготовки акту вкажіть, будь ласка:\n"
            "обʼєкт, захватку, період робіт і вид виконаних робіт."
        )

    send_with_keyboard(message, reply)
    
def today_goal_lines(user_id):
    try:
        goals = goals_for_user_date(user_id, now_dt().date())
    except Exception as error:
        print(f"Goal status loading failed: {error}")
        return ["Не вдалося прочитати цілі на сьогодні."]
    if not goals:
        return []
    return ["Цілі на сьогодні:", *(format_goal_progress(goal) for goal in goals)]


def send_plan_text(message, text, *, keyboard=False):
    # Keep an entire Telegram-sized plan even when the status adds another page.
    while len(text) > 3800:
        cut = text.rfind("\n", 0, 3801)
        if cut <= 0:
            cut = 3800
        send_with_markup(message, text[:cut], None)
        text = text[cut:].removeprefix("\n")
    if keyboard:
        send_with_keyboard(message, text)
    else:
        send_with_markup(message, text, None)


def show_status(message):
    user = get_user(message.from_user.id, get_user_name(message))
    capture = current_goal_capture(user) or {}
    capture_name = capture.get("name") or "не обрано"
    goal_lines = today_goal_lines(message.from_user.id) or ["Цілі на сьогодні:", "— Не задано."]
    goals_text = "\n" + "\n".join(goal_lines)

    if not user["shift_started"]:
        pending_start = user.get("pending_shift_start") or {}
        status = "поза зміною"
        if pending_start.get("subject_user_id") == str(message.from_user.id):
            status += " · очікується ціль або її пропуск"
        send_plan_text(
            message,
            f"Працівник: {user['full_name']}\n"
            f"Telegram ID: {message.from_user.id}\n"
            f"Статус: {status}\n"
            f"Захватка: {capture_name}" + goals_text,
            keyboard=True,
        )
        return

    current_break = timedelta()
    closing = user["pending_shift_close"] if team_close_pending(user) else None
    state = (f"очікується звіт · кінець о {closing['shift_end']:%H:%M}" if closing
             else "перерва" if user["break_active"] else "у зміні")
    if not closing and not user["break_active"] and user.get("foreman_started_at"):
        state = "бригадирство"
    if user["break_active"] and user["break_start_time"] is not None:
        current_break = (closing["shift_end"] if closing else now_dt()) - user["break_start_time"]

    active_capture = (current_work_capture(user) or {}).get("name") or capture_name
    if user.get("assistance"):
        active_capture += " · допомога команді " + user["assistance"]["team"]
    status_text = (
        f"Працівник: {user['full_name']}\n"
        f"Telegram ID: {message.from_user.id}\n"
        f"Початок зміни: {format_datetime(user['shift_start_time'])}\n"
        f"Статус: {state}\n"
        f"Захватка: {active_capture}\n"
        f"Накопичені перерви: {format_duration(user['total_break'] + current_break)}"
        + goals_text
    )

    send_plan_text(message, status_text, keyboard=True)
    
@bot.message_handler(commands=["chat_id"])
def chat_id_command(message):
    thread_id = getattr(message, "message_thread_id", None)
    options = {"message_thread_id": thread_id} if thread_id is not None else {}
    bot.send_message(
        message.chat.id,
        f"chat_id цієї групи:\n{message.chat.id}",
        **options,
    )
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

@bot.message_handler(commands=["my_id"])
def my_id_command(message):
    thread_id = getattr(message, "message_thread_id", None)
    options = {"message_thread_id": thread_id} if thread_id is not None else {}
    bot.send_message(
        message.chat.id,
        f"Твій user_id:\n{message.from_user.id}",
        **options,
    )
@bot.message_handler(commands=["thread_id"])
def thread_id_command(message):
    thread_id = getattr(message, "message_thread_id", None)

    bot.send_message(
        message.chat.id,
        f"chat_id:\n{message.chat.id}\n\nthread_id:\n{thread_id}",
        message_thread_id=thread_id
    )
def get_sheet():
    if not SHEET_ID:
        raise ValueError("SHEET_ID не задано")

    if GOOGLE_CREDENTIALS_FILE:
        credentials = Credentials.from_service_account_file(
            GOOGLE_CREDENTIALS_FILE,
            scopes=SCOPES,
        )
    elif GOOGLE_CREDENTIALS:
        creds_dict = json.loads(GOOGLE_CREDENTIALS)
        credentials = Credentials.from_service_account_info(
            creds_dict,
            scopes=SCOPES,
        )
    else:
        raise ValueError("GOOGLE_CREDENTIALS_FILE або GOOGLE_CREDENTIALS не задано")

    client = gspread.authorize(credentials)
    spreadsheet = client.open_by_key(SHEET_ID)
    return spreadsheet


def weekly_summary_block_starts(column_values, formulas=False):
    starts = []
    for offset, row in enumerate(column_values):
        row_number = WEEKLY_SUMMARY_FIRST_ROW + offset
        if (row_number - WEEKLY_SUMMARY_FIRST_ROW) % WEEKLY_SUMMARY_BLOCK_ROWS:
            continue
        value = row[0] if row else ""
        text = str(value or "").strip()
        if text and (not formulas or text.startswith("=")):
            starts.append(row_number)
    return starts


def ensure_weekly_summary_horizon(spreadsheet=None):
    spreadsheet = spreadsheet or get_sheet()
    worksheet = spreadsheet.worksheet(WEEKLY_SUMMARY_SHEET)
    range_name = f"C{WEEKLY_SUMMARY_FIRST_ROW}:C{worksheet.row_count}"
    formula_values = worksheet.get(range_name, value_render_option="FORMULA")
    displayed_values = worksheet.get(range_name, value_render_option="FORMATTED_VALUE")
    template_starts = weekly_summary_block_starts(formula_values, formulas=True)
    visible_starts = weekly_summary_block_starts(displayed_values)

    if not template_starts:
        raise ValueError("У вкладці «Підсумок захваток» не знайдено шаблон тижня.")

    last_template_start = max(template_starts)
    last_visible_start = max(visible_starts) if visible_starts else min(template_starts)
    future_weeks = max(
        0,
        (last_template_start - last_visible_start) // WEEKLY_SUMMARY_BLOCK_ROWS,
    )
    if future_weeks >= WEEKLY_SUMMARY_MIN_FUTURE_WEEKS:
        return 0

    target_last_start = (
        last_visible_start
        + WEEKLY_SUMMARY_TARGET_FUTURE_WEEKS * WEEKLY_SUMMARY_BLOCK_ROWS
    )
    block_count = (
        target_last_start - last_template_start + WEEKLY_SUMMARY_BLOCK_ROWS - 1
    ) // WEEKLY_SUMMARY_BLOCK_ROWS
    new_block_starts = [
        last_template_start + index * WEEKLY_SUMMARY_BLOCK_ROWS
        for index in range(1, block_count + 1)
    ]
    if not new_block_starts:
        return 0

    sheet_id = worksheet.id
    required_rows = new_block_starts[-1] + WEEKLY_SUMMARY_BLOCK_ROWS - 1
    requests = []
    if required_rows > worksheet.row_count:
        requests.append({
            "appendDimension": {
                "sheetId": sheet_id,
                "dimension": "ROWS",
                "length": required_rows - worksheet.row_count,
            }
        })

    source_start_index = min(template_starts) - 1
    source_end_index = source_start_index + WEEKLY_SUMMARY_BLOCK_ROWS
    for block_start in new_block_starts:
        destination_start_index = block_start - 1
        requests.append({
            "copyPaste": {
                "source": {
                    "sheetId": sheet_id,
                    "startRowIndex": source_start_index,
                    "endRowIndex": source_end_index,
                    "startColumnIndex": 0,
                    "endColumnIndex": WEEKLY_SUMMARY_LAST_COLUMN_INDEX,
                },
                "destination": {
                    "sheetId": sheet_id,
                    "startRowIndex": destination_start_index,
                    "endRowIndex": destination_start_index + WEEKLY_SUMMARY_BLOCK_ROWS,
                    "startColumnIndex": 0,
                    "endColumnIndex": WEEKLY_SUMMARY_LAST_COLUMN_INDEX,
                },
                "pasteType": "PASTE_NORMAL",
                "pasteOrientation": "NORMAL",
            }
        })

    spreadsheet.batch_update({"requests": requests})
    return len(new_block_starts)


def ensure_weekly_summary_once_per_day(force=False, spreadsheet=None, current=None):
    global WEEKLY_SUMMARY_LAST_CHECK_DATE
    check_date = (current or now_dt()).date()
    with WEEKLY_SUMMARY_LOCK:
        if not force and WEEKLY_SUMMARY_LAST_CHECK_DATE == check_date:
            return 0
        created = ensure_weekly_summary_horizon(spreadsheet)
        WEEKLY_SUMMARY_LAST_CHECK_DATE = check_date
        return created


def get_or_create_worksheet(spreadsheet, title, headers):
    try:
        worksheet = spreadsheet.worksheet(title)
    except gspread.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(
            title=title,
            rows=1000,
            cols=len(headers)
        )

    current_cols = worksheet.col_count
    if current_cols < len(headers):
        worksheet.add_cols(len(headers) - current_cols)

    worksheet.update(range_name="A1", values=[headers])

    return worksheet


def normalize_sheet_header(value):
    value = str(value or "").strip().lower()
    return " ".join(
        value.replace("’", "'").replace("ʼ", "'").replace("`", "'").replace("_", " ").split()
    )


def get_record_value(record, aliases):
    normalized_aliases = {normalize_sheet_header(alias) for alias in aliases}
    for key, value in record.items():
        if normalize_sheet_header(key) in normalized_aliases:
            return value
    return ""


def get_capture_objects(spreadsheet):
    """Read unique object names from the existing capture directory without changing it."""
    try:
        captures_sheet = spreadsheet.worksheet("Захватки")
    except gspread.WorksheetNotFound:
        return []

    objects = []
    seen = set()
    for row in captures_sheet.get_all_records():
        name = str(
            get_record_value(row, {"об'єкт", "проєкт", "проект", "object", "project"}) or ""
        ).strip()
        key = name.casefold()
        if name and key not in seen:
            objects.append(name)
            seen.add(key)
    return objects


def get_or_create_objects_worksheet(spreadsheet):
    """Create only the explicitly approved object directory when it is absent."""
    try:
        return spreadsheet.worksheet(OBJECTS_SHEET)
    except gspread.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(
            title=OBJECTS_SHEET,
            rows=1000,
            cols=len(OBJECTS_HEADERS),
        )
        values = [OBJECTS_HEADERS]
        values.extend([[name, "TRUE"] for name in get_capture_objects(spreadsheet)])
        worksheet.update(range_name="A1", values=values)
        return worksheet


def get_active_objects(create_if_missing=True):
    spreadsheet = get_sheet()
    if create_if_missing:
        worksheet = get_or_create_objects_worksheet(spreadsheet)
    else:
        worksheet = spreadsheet.worksheet(OBJECTS_SHEET)
    headers = worksheet.row_values(1)
    if not any(
        normalize_sheet_header(header) in {"об'єкт", "назва", "object", "name", "project", "проєкт"}
        for header in headers
    ):
        raise ValueError("Вкладка «Об’єкти» повинна містити колонку «об’єкт» або «назва».")

    objects = []
    seen = set()
    for row in worksheet.get_all_records():
        active = str(get_record_value(row, {"active", "активний", "активна"}) or "TRUE").strip().upper()
        if active in {"FALSE", "0", "НІ", "NO", "CLOSED", "INACTIVE"}:
            continue
        name = str(
            get_record_value(row, {"об'єкт", "назва", "object", "name", "project", "проєкт"}) or ""
        ).strip()
        key = name.casefold()
        if name and key not in seen:
            objects.append({"name": name})
            seen.add(key)
    return objects


def event_field_for_header(header):
    normalized = normalize_sheet_header(header)
    for field, aliases in EVENT_FIELD_ALIASES.items():
        if normalized in {normalize_sheet_header(alias) for alias in aliases}:
            return field
    return None


def event_fields_from_headers(headers):
    fields = [event_field_for_header(header) for header in headers]
    if "date" not in fields and "event_type" in fields:
        event_type_index = fields.index("event_type")
        if event_type_index > 0 and fields[event_type_index - 1] is None:
            fields[event_type_index - 1] = "date"
    if "status" not in fields and len(fields) > 4 and fields[4] is None:
        fields[4] = "status"
    return fields


def get_question_worksheet(spreadsheet):
    worksheets = spreadsheet.worksheets()
    by_title = {worksheet.title.strip(): worksheet for worksheet in worksheets}
    for title in (EVENTS_SHEET, QUESTIONS_SHEET):
        if title in by_title:
            return by_title[title]
    raise ValueError("У налаштованій таблиці немає вкладки «Події» або «Питання».")


def append_event_to_sheet(message, event_type, object_name, content, target_worker=None):
    """Append a question or task while keeping target and initiator separate."""
    spreadsheet = get_sheet()
    worksheet = get_question_worksheet(spreadsheet)

    headers = worksheet.row_values(1)
    fields = event_fields_from_headers(headers)
    missing_fields = {
        required
        for required in ("event_type", "object", "question", "status", "target", "initiator")
        if required not in fields
    }
    if missing_fields:
        raise ValueError(
            "Цільова вкладка повинна мати колонки для типу, об’єкта, тексту, "
            "адресата/виконавця та ініціатора/реєстратора."
        )

    timestamp = now_dt()
    initiator_name = get_user_name(message)
    target_name = (target_worker or {}).get("name") or initiator_name
    values = {
        "date": timestamp.strftime("%d.%m.%Y"),
        "time": timestamp.strftime("%H:%M:%S"),
        "event_type": event_type,
        "object": object_name,
        "question": content,
        "target": target_name,
        "initiator": initiator_name,
        "author": initiator_name,
        "telegram_user_id": str(message.from_user.id),
        "telegram_chat_id": str(message.chat.id),
        "telegram_message_id": str(message.message_id),
        "telegram_thread_id": str(getattr(message, "message_thread_id", "") or ""),
        "status": ACTIVE_EVENT_STATUS,
        "timestamp": format_datetime(timestamp),
    }
    worksheet.append_row(
        [values.get(field, "") for field in fields],
        value_input_option="RAW",
    )
    return worksheet.title.strip()


def get_event_records(event_type, active_only=False):
    spreadsheet = get_sheet()
    worksheet = get_question_worksheet(spreadsheet)
    rows = worksheet.get_all_values()
    if not rows:
        return []

    fields = event_fields_from_headers(rows[0])
    records = []
    for row_number, row in enumerate(rows[1:], start=2):
        padded = list(row) + [""] * max(0, len(fields) - len(row))
        record = {
            field: padded[index]
            for index, field in enumerate(fields)
            if field is not None
        }
        if str(record.get("event_type", "")).strip() != event_type:
            continue
        status = str(record.get("status", "")).strip() or ACTIVE_EVENT_STATUS
        if active_only and status.casefold() not in {
            ACTIVE_EVENT_STATUS.casefold(),
            "active",
            "нове",
        }:
            continue
        record["status"] = status
        record["row_number"] = row_number
        records.append(record)
    return records


def set_event_final_status(row_number, event_type):
    records = get_event_records(event_type)
    record = next((item for item in records if item["row_number"] == row_number), None)
    if not record:
        raise ValueError("Запис не знайдено або його тип змінився.")
    if record["status"].casefold() not in {
        ACTIVE_EVENT_STATUS.casefold(),
        "active",
        "нове",
    }:
        raise ValueError("Цей запис уже не активний.")

    new_status = (
        RESOLVED_QUESTION_STATUS
        if event_type == QUESTION_TEXT
        else COMPLETED_TASK_STATUS
    )
    worksheet = get_question_worksheet(get_sheet())
    worksheet.update_cell(row_number, 5, new_status)
    return new_status


def append_question_to_events(message, object_name, question, target_worker=None):
    return append_event_to_sheet(
        message,
        QUESTION_TEXT,
        object_name,
        question,
        target_worker,
    )


def get_lookup_row(spreadsheet, sheet_name, key_column, key_value):
    try:
        sheet = spreadsheet.worksheet(sheet_name)
    except gspread.WorksheetNotFound:
        return {}

    rows = sheet.get_all_records()

    for row in rows:
        if str(row.get(key_column)) == str(key_value):
            return row

    return {}


def get_active_captures():
    spreadsheet = get_sheet()
    captures_sheet = spreadsheet.worksheet("Захватки")
    captures = []

    for row in captures_sheet.get_all_records():
        if str(row.get("active", "")).strip().upper() != "TRUE":
            continue
        if not row.get("назва"):
            continue
        captures.append({
            "capture_id": str(row.get("capture_id", "")).strip(),
            "name": str(row.get("назва", "")).strip(),
            "project": str(row.get("обʼєкт", "")).strip(),
        })

    return captures


def is_active_sheet_value(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().upper() in {
        "TRUE", "1", "ТАК", "YES", "ACTIVE",
    }


def sheet_number(value):
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip().replace("\u00a0", "").replace(" ", "")
    if not text:
        return 0.0
    text = text.replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return 0.0


def get_all_records_preserving_formatted_values(worksheet):
    """Return rows without gspread turning decimal commas into thousands."""
    values = worksheet.get_all_values()
    if not values:
        return []
    headers = values[0]
    records = []
    for row in values[1:]:
        padded = list(row) + [""] * max(0, len(headers) - len(row))
        records.append(dict(zip(headers, padded)))
    return records


def get_active_payment_workers(spreadsheet=None):
    worksheet = (spreadsheet if spreadsheet is not None else get_sheet()).worksheet("Працівники")
    workers = []
    for row in get_all_records_preserving_formatted_values(worksheet):
        name = str(get_record_value(row, {"піб", "працівник", "name"}) or "").strip()
        active = get_record_value(row, {"active", "активний", "активна"})
        if not name or not is_active_sheet_value(active):
            continue
        workers.append({
            "telegram_user_id": str(
                get_record_value(row, {"telegram_user_id", "telegram id", "user id", ""}) or ""
            ).strip(),
            "name": name,
            "daily_key": str(get_record_value(row, {"ключ розрахунків"}) or "").strip(),
            "rate": sheet_number(
                get_record_value(row, {"ставка, грн/год", "ставка грн/год", "ставка"})
            ),
            "initial_balance": sheet_number(
                get_record_value(
                    row,
                    {"початковий баланс, грн", "початковий баланс грн", "початковий баланс"},
                )
            ),
        })
    return workers


def get_active_captures_for_object(object_name):
    worksheet = get_sheet().worksheet("Захватки")
    captures = []
    expected_object = str(object_name or "").strip().casefold()
    for row_number, row in enumerate(worksheet.get_all_records(), start=2):
        active = get_record_value(row, {"active", "активна", "активний"})
        name = str(get_record_value(row, {"назва", "захватка", "name"}) or "").strip()
        project = str(
            get_record_value(row, {"об'єкт", "проєкт", "проект", "object", "project"}) or ""
        ).strip()
        if not name or not is_active_sheet_value(active):
            continue
        if expected_object and project.casefold() != expected_object:
            continue
        captures.append({
            "capture_id": str(get_record_value(row, {"capture_id", "id"}) or "").strip(),
            "name": name,
            "project": project,
            "row_number": row_number,
        })
    return captures


def validate_payments_sheet(worksheet):
    headers = worksheet.row_values(1)[:len(PAYMENT_HEADERS)]
    if [normalize_sheet_header(value) for value in headers] != [
        normalize_sheet_header(value) for value in PAYMENT_HEADERS
    ]:
        raise ValueError(
            "Вкладка «Виплати» повинна мати колонки A:L у погодженому порядку."
        )


def append_payment_operation(message, operation):
    spreadsheet = get_sheet()
    worksheet = spreadsheet.worksheet(PAYMENTS_SHEET)
    validate_payments_sheet(worksheet)
    amount = operation.get("amount", 0.0)
    is_sasha_receipt = operation.get("source") == "Саша"
    if is_sasha_receipt and not can_record_sasha_receipt(message.from_user.id):
        raise PermissionError("Ця дія доступна тільки Андрію Резуненку та Майбі Павлу.")
    paid = (
        amount
        if not is_sasha_receipt and operation["type"] in {"Аванс", "Повний розрахунок"}
        else 0.0
    )
    adjustment = amount if operation["type"] == "Коригування" else 0.0
    worker = operation.get("worker") or {}
    row = [
            now_dt().strftime("%d.%m.%Y"),
            "" if is_sasha_receipt else worker.get("name", ""),
            paid,
            adjustment,
            operation.get("comment", ""),
            operation["type"],
            operation.get("object", {}).get("name", ""),
            operation.get("capture", {}).get("name", ""),
            operation.get("capture_status", "Відкрита"),
            get_user_name(message),
            str(message.from_user.id),
            amount if is_sasha_receipt else 0.0,
        ]
    if DAILY_PAYMENTS_ENABLED and not is_sasha_receipt and operation["type"] in {"Аванс", "Повний розрахунок"}:
        operation["daily_linked"] = daily_payments.register_payment(
            spreadsheet, get_active_payment_workers(spreadsheet), worker,
            operation["daily_day"], operation["daily_id"], row,
        )
    else:
        worksheet.append_row(row, value_input_option="USER_ENTERED")


def deactivate_capture(capture):
    worksheet = get_sheet().worksheet("Захватки")
    headers = worksheet.row_values(1)
    active_column = next(
        (
            index
            for index, header in enumerate(headers, start=1)
            if normalize_sheet_header(header) in {"active", "активна", "активний"}
        ),
        None,
    )
    if active_column is None:
        raise ValueError("У вкладці «Захватки» немає колонки active.")
    worksheet.update_cell(capture["row_number"], active_column, False)


def get_worker_financial_summary(worker):
    spreadsheet = get_sheet()
    worker_name = worker["name"]
    daily_sheet = spreadsheet.worksheet("Денні дані")
    total_hours = sum(
        sheet_number(get_record_value(row, {"години", "hours"}))
        for row in get_all_records_preserving_formatted_values(daily_sheet)
        if str(get_record_value(row, {"працівник", "піб", "worker"}) or "").strip().casefold()
        == worker_name.casefold()
    )
    payments_sheet = spreadsheet.worksheet(PAYMENTS_SHEET)
    validate_payments_sheet(payments_sheet)
    payment_rows = [
        row
        for row in get_all_records_preserving_formatted_values(payments_sheet)
        if str(get_record_value(row, {"працівник"}) or "").strip().casefold()
        == worker_name.casefold()
    ]
    paid = sum(sheet_number(get_record_value(row, {"виплачено, грн"})) for row in payment_rows)
    adjustment = sum(
        sheet_number(get_record_value(row, {"коригування, грн"})) for row in payment_rows
    )
    accrued = round(total_hours * worker.get("rate", 0.0), 2)
    balance = round(worker.get("initial_balance", 0.0) + accrued - paid + adjustment, 2)
    return {
        "initial_balance": worker.get("initial_balance", 0.0),
        "hours": round(total_hours, 2),
        "rate": worker.get("rate", 0.0),
        "accrued": accrued,
        "paid": round(paid, 2),
        "adjustment": round(adjustment, 2),
        "balance": balance,
        "payments": payment_rows,
    }


class ShiftLedgerConflict(ValueError):
    pass


def team_shift_already_recorded(worksheet, row):
    # The legacy tab has no shift ID. Match the stable worker, group and shift start.
    start = parse_sheet_datetime(row[7])
    existing = [cells for cells in worksheet.get_all_values()[1:] if len(cells) >= 14
                and str(cells[12]).strip() == row[12] and str(cells[13]).strip() == row[13]
                and parse_sheet_datetime(cells[7]) == start]
    if not existing:
        return False
    if len(existing) == 1:
        cells = existing[0]
        excluded = len(cells) > 19 and str(cells[19]).strip().upper() == "ВИКЛЮЧИТИ"
        expected_timeline = row[22] if len(row) > 22 else ""
        recorded_timeline = cells[22] if len(cells) > 22 else ""
        if (not excluded and cells[4:6] == row[4:6]
                and parse_sheet_datetime(cells[8]) == parse_sheet_datetime(row[8])
                and all(parse_duration(cells[i]) == parse_duration(row[i]) for i in (3, 9, 10))
                and sheet_number(cells[11]) == row[11] and recorded_timeline == expected_timeline):
            return True
    raise ShiftLedgerConflict("Для цієї зміни вже є запис у табелі. Перевірте його: години не записано повторно.")


def save_shift_to_sheet(
    message,
    user,
    shift_end,
    total_time,
    work_time,
    worker=None,
    chat_id=None,
    *,
    team_checkout=False,
):
    capture = user.get("shift_capture")
    if not capture:
        raise ValueError("Не вибрано захватку для зміни")

    message_user_id = message.from_user.id if message is not None else ""
    worker = worker or get_worker(message_user_id) or {}
    worker_user_id = worker.get("telegram_user_id") or message_user_id
    chat_id = chat_id if chat_id is not None else message.chat.id
    if user.get("foreman_intervals") or user.get("foreman_started_at"):
        chat_id = user["shift_chat_id"]
    spreadsheet = get_sheet()
    worksheet = spreadsheet.worksheet("Зміни")
    headers = worksheet.row_values(1)
    if headers[:len(SHIFT_HEADERS)] != SHIFT_HEADERS:
        worksheet.update(range_name="A1", values=[SHIFT_HEADERS])

    row = [
        shift_end.strftime("%d.%m.%Y"),
        worker.get("name") or user["full_name"],
        worker.get("role", ""),
        format_duration(work_time),
        capture["name"],
        capture["project"],
        worker.get("brigade", ""),
        format_datetime(user["shift_start_time"]),
        format_datetime(shift_end),
        format_duration(total_time),
        format_duration(user["total_break"]),
        round(work_time.total_seconds() / 3600, 2),
        str(worker_user_id),
        str(chat_id),
        format_datetime(now_dt()),
    ]
    allocation = general_work_allocation(user, shift_end, work_time)
    if allocation is not None:
        if headers[20:23] != GENERAL_WORK_SHEET_HEADERS:
            occupied = worksheet.get("U1:W", value_render_option="FORMULA")
            if any(cell != "" for line in occupied for cell in line):
                raise ValueError("Колонки U:W у «Зміни» зайняті; розподіл часу не записано.")
            worksheet.update(range_name="U1:W1", values=[GENERAL_WORK_SHEET_HEADERS])
        regular_time, general_time, intervals = allocation
        general_hours = round(general_time.total_seconds() / 3600, 2)
        capture_hours = round(row[11] - general_hours, 2)
        timeline = {
            "general": [(start.timestamp(), end.timestamp()) for start, end in intervals],
            "breaks": [(start.timestamp(), end.timestamp()) for start, end in user.get("dashboard_breaks", ())
                       if end > start],
            "general_seconds": int(general_time.total_seconds()),
        }
        if user.get("capture_switches"):
            spans = credited_capture_spans(user, shift_end, regular_time, intervals)
            if not valid_capture_spans(spans, int(work_time.total_seconds()), timeline["general_seconds"]):
                raise ValueError("Не збігається розподіл часу за захватками.")
            timeline["captures"] = user["capture_spans"] = spans
            if user.get("assist_by_span"):
                timeline["assists"] = assist_labels(user, spans)
            row[4] = spans[-1][0]
        foreman = work_windows(user, "foreman", shift_end)
        if foreman:
            seconds = int(min(general_time, net_window_time(user, foreman)).total_seconds())
            timeline.update(foreman=[[a.timestamp(), b.timestamp()] for a, b in foreman], foreman_seconds=seconds)
            user["foreman_seconds"] = seconds
        row += [""] * 5 + [capture_hours, general_hours, json.dumps(timeline, ensure_ascii=False, separators=(",", ":"))]
    if not team_checkout or not team_shift_already_recorded(worksheet, row):
        worksheet.append_row(row)
    if allocation is not None:
        user["general_work_seconds"] = int(general_time.total_seconds())


WORKER_CAPTURE_ID_COLUMN = 9
WORKER_CAPTURE_NAME_COLUMN = 10
WORKER_CAPTURE_PROJECT_COLUMN = 11


def find_worker_sheet_row(worksheet, user_id):
    return worker_sheet_row(worksheet.get_all_values(), user_id)


def worker_sheet_row(values, user_id):
    if not values:
        return None, None

    headers = values[0]
    user_id_column = next(
        (
            index
            for index, header in enumerate(headers)
            if normalize_sheet_header(header)
            in {"telegram user id", "telegram id", "user id"}
        ),
        None,
    )
    if user_id_column is None:
        user_id_column = next(
            (
                index
                for index, header in enumerate(headers)
                if normalize_sheet_header(header) == ""
            ),
            None,
        )
    if user_id_column is None:
        raise ValueError("У вкладці «Працівники» немає колонки telegram_user_id.")

    expected_user_id = str(user_id).strip()
    for row_number, row in enumerate(values[1:], start=2):
        row_user_id = str(row[user_id_column] if user_id_column < len(row) else "").strip()
        if row_user_id == expected_user_id:
            return row_number, row
    return None, None


def load_selected_capture(user_id):
    worksheet = get_sheet().worksheet("Працівники")
    _, row = find_worker_sheet_row(worksheet, user_id)
    return worker_capture(row)


def worker_capture(row):
    if row is None:
        return None

    padded = list(row) + [""] * max(0, WORKER_CAPTURE_PROJECT_COLUMN - len(row))
    capture_id = str(padded[WORKER_CAPTURE_ID_COLUMN - 1] or "").strip()
    capture_name = str(padded[WORKER_CAPTURE_NAME_COLUMN - 1] or "").strip()
    capture_project = str(padded[WORKER_CAPTURE_PROJECT_COLUMN - 1] or "").strip()
    if not capture_name:
        return None
    return {
        "capture_id": capture_id,
        "name": capture_name,
        "project": capture_project,
    }


def persist_selected_capture(user_id, capture):
    worksheet = get_sheet().worksheet("Працівники")
    row_number, _ = find_worker_sheet_row(worksheet, user_id)
    if row_number is None:
        raise ValueError("Працівника з таким Telegram ID не знайдено у вкладці «Працівники».")

    worksheet.update(
        range_name=f"I{row_number}:K{row_number}",
        values=[[
            str(capture.get("capture_id", "")).strip(),
            str(capture.get("name", "")).strip(),
            str(capture.get("project", "")).strip(),
        ]],
    )


def get_worker(user_id):
    spreadsheet = get_sheet()
    workers_sheet = spreadsheet.worksheet("Працівники")

    rows = workers_sheet.get_all_records()

    for row in rows:
        row_user_id = str(
            get_record_value(row, {"telegram_user_id", "telegram id", "user id", ""}) or ""
        ).strip()
        if row_user_id == str(user_id).strip():
            active = str(get_record_value(row, {"active", "активний", "активна"}) or "").strip().upper()

            if active != "TRUE":
                return None

            return {
                "telegram_user_id": row_user_id,
                "name": str(get_record_value(row, {"піб", "працівник", "name"}) or "").strip(),
                "role": str(get_record_value(row, {"роль", "role"}) or "").strip(),
                "brigade": str(get_record_value(row, {"бригада", "brigade"}) or "").strip(),
            }

    return None


def get_active_workers():
    spreadsheet = get_sheet()
    workers_sheet = spreadsheet.worksheet("Працівники")
    workers = []

    for row in workers_sheet.get_all_records():
        user_id = str(
            get_record_value(row, {"telegram_user_id", "telegram id", "user id", ""}) or ""
        ).strip()
        name = str(get_record_value(row, {"піб", "працівник", "name"}) or "").strip()
        active = str(get_record_value(row, {"active", "активний", "активна"}) or "").strip().upper()
        if active != "TRUE" or not user_id or not name:
            continue
        workers.append({
            "telegram_user_id": user_id,
            "name": name,
            "role": str(get_record_value(row, {"роль", "role"}) or "").strip(),
            "brigade": str(get_record_value(row, {"бригада", "brigade"}) or "").strip(),
        })

    return workers


users = {}
team_forms = {}

AUTO_SHIFT_END_HOUR = 18
AUTO_SHIFT_RUN_HOUR = 1

START_SHIFT_TEXT = "Початок зміни"
START_BREAK_TEXT = "Перерва"
STOP_BREAK_TEXT = "Стоп перерви"
SELECT_CAPTURE_TEXT = "Обрати захватку"
END_SHIFT_TEXT = "Кінець зміни"
GENERAL_WORK_NAME = "Загальні роботи"
GENERAL_WORK_BEGIN_TEXT = "Почати загальні роботи"
GENERAL_WORK_END_TEXT = "Закінчити загальні роботи"
GENERAL_WORK_SHEET_HEADERS = ["години на захватці", "години загальних робіт", "інтервали робіт"]
STATUS_TEXT = "Мій статус"
WHO_ON_SHIFT_TEXT = "Хто на зміні"
WEATHER_FORECAST_TEXT = "Прогноз погоди"
WORK_TIME_TEXT = "Робочий час"
SHIFT_GOAL_TEXT = "🎯 Ціль зміни"
SHIFT_REPORT_TEXT = "Звіт за день"
SKIP_SHIFT_GOAL_TEXT = "Пропустити цілі зміни"
SKIP_SHIFT_GOAL_CALLBACK = "shift:start:skip_goal"
ADD_SHIFT_GOAL_TEXT = "Додати ще ціль"
GOAL_TAG_PREFIX = "goal-tag-"
GOAL_LIST_LIMIT = 20
GOAL_RESULT_PAGE_SIZE = 5
GOAL_PHOTO_LIMIT = 12
GOAL_ANSWER_LABELS = {"done": "Виконано", "partial": "Частково", "no": "Не виконано", "skipped": "Без відповіді"}
GOAL_ANSWER_NOTE_LIMIT = 240
SHIFT_AS_PLANNED_TEXT = "Виконано за планом"
SKIP_SHIFT_REPORT_TEXT = "Закрити без звіту"
SKIP_SHIFT_FACT_TEXT = "Пропустити факт"
ATTACH_SHIFT_PHOTO_TEXT = "Прикріпити фото"
SKIP_SHIFT_PHOTO_TEXT = "Пропустити фото"
CANCEL_SHIFT_CLOSE_TEXT = "Скасувати завершення зміни"
EVENTS_STATUS_TEXT = "📊 Мій статус"
EVENTS_CAPTURE_TEXT = "📍 Обрати захватку"
EVENTS_WEATHER_TEXT = "🌦 Прогноз погоди"
EVENTS_DASHBOARD_TEXT = "Дашборд"
GOAL_BACK_TEXT = "⬅️ Назад"
GOAL_PERSONAL_TEXT = "Особиста задача"
GOAL_TEAM_TEXT = "Групова задача"
GOAL_INPUT_TIMEOUT = timedelta(minutes=30)
GOAL_TEAM_PAGE_SIZE = 4
CLEANUP_YES_TEXT = "✅ Так"
CLEANUP_NO_TEXT = "❌ Ні"
MATERIALS_TEXT = "Взяв"
MATERIAL_RETURN_TEXT = "Повернув"
INVENTORY_TEXT = "Інвентаризація"
BALANCE_TEXT = "Перевірити залишок"
MATERIAL_ORDER_TEXT = "Замовити"
DEFECT_TEXT = "Дефектний акт"
MATERIAL_CONFIRM_TEXT = "Підтвердити"
MATERIAL_CANCEL_TEXT = "Скасувати матеріал"
INVENTORY_CONFIRM_TEXT = "Підтвердити інвентаризацію"
INVOICE_CONFIRM_TEXT = "Підтвердити накладну"
DEFECT_CONFIRM_TEXT = "Підтвердити дефектний акт"
MATERIAL_OTHER_MASTER_TEXT = "Взяв інший майстер"
MARK_FOR_MASTER_TEXT = "Позначити за майстра"
DELEGATE_CANCEL_TEXT = "Скасувати позначення"
DELEGATE_CONFIRM_TEXT = "Підтвердити позначення"
DELEGATE_NOW_TEXT = "Поточний час"
DELEGATE_OTHER_TIME_TEXT = "Вказати інший час"
QUESTION_TEXT = "Питання"
TASK_TEXT = "Завдання"
ADD_TASK_TEXT = "Додати задачу"
EVENT_CANCEL_TEXT = "Скасувати"
EVENT_SELF_TEXT = "Не обирати — собі"
ACTIVE_QUESTIONS_TEXT = "Актуальні питання"
ACTIVE_TASKS_TEXT = "Актуальні завдання"
EVENT_LIST_BACK_TEXT = "Назад до подій"
RESOLVE_QUESTION_TEXT = "Позначити вирішеним"
COMPLETE_TASK_TEXT = "Позначити виконаним"

CALC_ADVANCE_TEXT = "💵 Видати аванс"
CALC_FULL_PAYMENT_TEXT = "Розрахунок"
CALC_LEGACY_FULL_PAYMENT_TEXT = "✅ Повний розрахунок"
CALC_ADJUSTMENT_TEXT = "✏️ Коригування"
CALC_BALANCE_TEXT = "📊 Баланс працівника"
CALC_HISTORY_TEXT = "📜 Історія виплат"
CALC_CLOSE_CAPTURE_TEXT = "🏁 Закрити захватку"
CALC_SASHA_GAVE_TEXT = "💰 Саша дав"
CALC_SASHA_ADVANCE_TEXT = "Аванс"
CALC_SASHA_SETTLEMENT_TEXT = "Розрахунок"
CALC_CONFIRM_TEXT = "Підтвердити"
CALC_CANCEL_TEXT = "Скасувати розрахунок"
CALC_SKIP_COMMENT_TEXT = "Пропустити"
ADD_WORKER_TEXT = "Додати працівника"
ADD_WORKER_CONFIRM = "Зберегти працівника"
ADD_WORKER_CANCEL = "Скасувати додавання"

PAYMENTS_SHEET = "Виплати"
PAYMENT_HEADERS = list(daily_payments.JOURNAL_HEADERS)

ACTIVE_EVENT_STATUS = "Активне"
RESOLVED_QUESTION_STATUS = "Вирішено"
COMPLETED_TASK_STATUS = "Виконано"

OBJECTS_SHEET = "Об’єкти"
EVENTS_SHEET = "Події"
QUESTIONS_SHEET = "Питання"
OBJECTS_HEADERS = ["об’єкт", "active"]

EVENT_FIELD_ALIASES = {
    "date": {"дата", "date"},
    "time": {"час", "time"},
    "event_type": {"тип", "тип події", "тема", "подія", "категорія", "topic", "event", "event type"},
    "object": {"об'єкт", "проєкт", "проект", "object", "project"},
    "question": {
        "питання", "текст питання", "опис", "опис події", "текст", "коментар", "question",
    },
    "target": {
        "адресат / виконавець", "адресат/виконавець", "адресат", "виконавець",
        "призначений", "recipient", "assignee",
    },
    "initiator": {
        "ініціатор / реєстратор", "ініціатор/реєстратор", "ініціатор", "реєстратор",
        "створив", "initiator", "created by",
    },
    "author": {"автор", "працівник", "користувач", "піб", "user", "user name"},
    "telegram_user_id": {"telegram user id", "telegram_user_id", "user id", "user_id"},
    "telegram_chat_id": {"telegram chat id", "telegram_chat_id", "chat id", "chat_id"},
    "telegram_message_id": {
        "telegram message id", "telegram_message_id", "message id", "message_id",
    },
    "telegram_thread_id": {
        "telegram thread id", "telegram_thread_id", "thread id", "thread_id",
    },
    "status": {"статус", "status"},
    "timestamp": {"timestamp", "created at", "created_at", "дата створення"},
}

MATERIAL_LOG_HEADERS = [
    "дата", "операція", "матеріал", "кількість", "од. виміру",
    "Захватка", "працівник", "роль", "примітка", "telegram_user_id",
    "telegram_chat_id", "timestamp", "capture_id", "обʼєкт", "shift_id",
]

MATERIAL_BALANCE_HEADERS = [
    "матеріал", "од. виміру", "початковий залишок", "надійшло",
    "видано", "поточний залишок",
]

DEFECT_HEADERS = [
    "дата", "номер акта", "матеріал", "кількість", "од. виміру",
    "захватка", "працівник", "роль", "опис", "telegram_file_id",
    "telegram_user_id", "telegram_chat_id", "telegram_message_id", "timestamp",
]

DAILY_MATERIAL_SHEET = "Рух матеріалів"
DAILY_MOVEMENT_COLUMNS = {
    "Видача": "Видано",
    "Повернення": "Прийнято",
    "Дефект": "Видано",
    "Надходження": "Прийнято",
    "Замовлення": "Замовлення",
}

SHIFT_HEADERS = [
    "дата",
    "працівник",
    "роль",
    "чистий час",
    "захватка",
    "обʼєкт",
    "бригада",
    "початок зміни",
    "кінець зміни",
    "загальна тривалість",
    "перерви",
    "години",
    "telegram_user_id",
    "telegram_chat_id",
    "timestamp",
]

SHIFT_GOALS_SHEET = "Цілі змін"
SHIFT_GOAL_HEADERS = [
    "goal_id", "shift_id", "дата", "початок зміни", "capture_id",
    "захватка", "обʼєкт", "тип цілі", "creator_id", "створив",
    "participant_ids", "учасники", "responsible_id", "відповідальний",
    "процес", "етап", "підпроцес", "одиниця", "план", "факт",
    "виконання, %", "статус", "створено", "оновлено",
]
SHIFT_GOAL_RESULT_HEADER = "виконання цілі"
SHIFT_REPORT_SHEET = "Звіти змін"
SHIFT_REPORT_HEADERS = [
    "shift_id", "дата", "telegram_user_id", "працівник", "захватка", "telegram_chat_id",
    "кінець зміни", "що зроблено", "цілі", "прибирання", "фото", "посилання на фото",
]
SHIFT_REPORT_ANSWERS = "відповіді по цілях"

SHIFT_HEADERS = [
    "дата",
    "працівник",
    "роль",
    "чистий час",
    "захватка",
    "обʼєкт",
    "бригада",
    "початок зміни",
    "кінець зміни",
    "загальна тривалість",
    "перерви",
    "години",
    "telegram_user_id",
    "telegram_chat_id",
    "timestamp",
]


def now_dt():
    return datetime.now(KYIV_TZ)


def parse_operation_datetime(value):
    text = str(value or "").strip()
    for date_format in ("%d.%m.%Y %H:%M", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, date_format).replace(tzinfo=KYIV_TZ)
        except ValueError:
            pass

    try:
        entered_time = datetime.strptime(text, "%H:%M").time()
        return datetime.combine(now_dt().date(), entered_time, tzinfo=KYIV_TZ)
    except ValueError as error:
        raise ValueError("Невірний формат дати й часу") from error


def get_vynnyky_weather_text():
    """Return a compact hourly ECMWF forecast for the working part of the day."""
    query = urllib.parse.urlencode({
        "latitude": WEATHER_LATITUDE,
        "longitude": WEATHER_LONGITUDE,
        "hourly": "temperature_2m,wind_speed_10m,precipitation_probability",
        "models": "ecmwf_ifs025",
        "timezone": "Europe/Kyiv",
        "forecast_days": 1,
    })
    request = urllib.request.Request(
        f"https://api.open-meteo.com/v1/forecast?{query}",
        headers={"User-Agent": "RAHUY-Bot/1.0"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        data = json.loads(response.read().decode("utf-8"))

    hourly = data.get("hourly", {})
    today = now_dt().date().isoformat()
    lines = []
    for timestamp, temperature, wind, precipitation in zip(
        hourly.get("time", []),
        hourly.get("temperature_2m", []),
        hourly.get("wind_speed_10m", []),
        hourly.get("precipitation_probability", []),
    ):
        if not timestamp.startswith(today):
            continue
        hour = int(timestamp[11:13])
        if 6 <= hour <= 21:
            lines.append(
                f"{hour:02d}:00 — {temperature:+.0f}°C | вітер {wind:.0f} км/год | опади {precipitation:.0f}%"
            )

    if not lines:
        raise RuntimeError("Прогноз на сьогодні не отримано")

    return (
        "Доброго ранку! ☀️\n\n"
        f"Погода у Винниках на {now_dt():%d.%m}:\n"
        + "\n".join(lines)
        + "\n\nВсім гарного робочого дня!"
    )


def get_remaining_vynnyky_weather_text():
    """Return hourly weather from the current Kyiv hour through today's end."""
    current = now_dt()
    query = urllib.parse.urlencode({
        "latitude": WEATHER_LATITUDE,
        "longitude": WEATHER_LONGITUDE,
        "hourly": "temperature_2m,wind_speed_10m,precipitation_probability",
        "models": "ecmwf_ifs025",
        "timezone": "Europe/Kyiv",
        "forecast_days": 1,
    })
    request = urllib.request.Request(
        f"https://api.open-meteo.com/v1/forecast?{query}",
        headers={"User-Agent": "RAHUY-Bot/1.0"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        data = json.loads(response.read().decode("utf-8"))

    hourly = data.get("hourly", {})
    today = current.date().isoformat()
    lines = []
    for timestamp, temperature, wind, precipitation in zip(
        hourly.get("time", []),
        hourly.get("temperature_2m", []),
        hourly.get("wind_speed_10m", []),
        hourly.get("precipitation_probability", []),
    ):
        if not timestamp.startswith(today):
            continue
        hour = int(timestamp[11:13])
        if hour >= current.hour:
            lines.append(
                f"{hour:02d}:00 — {temperature:+.0f}°C | вітер {wind:.0f} км/год | опади {precipitation:.0f}%"
            )

    if not lines:
        raise RuntimeError("Прогноз до кінця дня не отримано")

    return (
        f"Погода у Винниках до кінця дня — {current:%d.%m}:\n\n"
        + "\n".join(lines)
    )


def send_weather_forecast():
    """Send the forecast to the General topic renamed to «Події»."""
    if WEATHER_ALBUM_CHAT_ID:
        if WEATHER_ALBUM_CHAT_ID != str(EVENTS_CHAT_ID):
            raise ValueError("Weather group does not match the events group")
        from weather_delivery import deliver
        return deliver(bot, int(EVENTS_CHAT_ID), EVENTS_THREAD_ID)

    bot.send_message(
        WEATHER_CHAT_ID,
        get_vynnyky_weather_text(),
    )


def weather_scheduler():
    """Send one weekday forecast at 06:00 Kyiv time while the bot is running."""
    last_sent_date = None
    while True:
        current = now_dt()
        if (
            current.weekday() != 6
            and current.hour == 6
            and current.minute < 5
            and last_sent_date != current.date()
        ):
            try:
                send_weather_forecast()
                last_sent_date = current.date()
            except Exception as error:
                print(f"Weather forecast failed: {error}")
        time.sleep(30)


def morning_report_scheduler():
    """Independent of the forecast: every calendar day, including Sunday."""
    report_date = None
    remaining = None
    while True:
        current = now_dt()
        if current.hour == 6 and (current.minute < 5 or report_date == current.date()):
            if report_date != current.date():
                report_date = current.date()
                remaining = None
            try:
                if remaining is None:
                    remaining = daily_shift_report_parts(EVENTS_CHAT_ID, report_date - timedelta(days=1))
                while remaining:
                    options = {"parse_mode": "HTML"}
                    # A broadcast keyboard would replace the foreman's personal row.
                    if not FOREMAN_EVENTS_MENU:
                        options["reply_markup"] = events_keyboard()
                    if str(EVENTS_THREAD_ID) != "1":
                        options["message_thread_id"] = int(EVENTS_THREAD_ID)
                    bot.send_message(int(EVENTS_CHAT_ID), remaining[0], **options)
                    remaining.pop(0)
            except Exception as error:
                print(f"Morning report failed: {type(error).__name__}")
        time.sleep(30)


def weekly_summary_scheduler():
    """Keep enough future weekly report templates ready for automatic display."""
    while True:
        try:
            ensure_weekly_summary_once_per_day()
        except Exception as error:
            print(f"Weekly summary preparation failed: {error}")
        time.sleep(300)


def show_remaining_weather_forecast(message):
    if WEATHER_ALBUM_CHAT_ID:
        if WEATHER_ALBUM_CHAT_ID != str(message.chat.id) or WEATHER_ALBUM_CHAT_ID != str(EVENTS_CHAT_ID):
            return
        from weather_delivery import deliver
        return deliver(bot, message.chat.id, getattr(message, "message_thread_id", None),
                       manual=True, send_text=lambda text: send_with_keyboard(message, text))

    try:
        forecast_text = get_remaining_vynnyky_weather_text()
    except Exception as error:
        print(f"Manual weather forecast failed: {error}")
        forecast_text = "Не вдалося отримати прогноз погоди. Спробуйте ще раз пізніше."

    send_with_keyboard(message, forecast_text)


def format_datetime(value):
    if value is None:
        return "-"
    return value.strftime("%d.%m.%Y %H:%M:%S")


def format_duration(duration):
    total_seconds = int(duration.total_seconds())
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def round_up_to_minute(duration, minimum_one_minute=False):
    total_seconds = max(0, int(duration.total_seconds()))
    if total_seconds == 0 and not minimum_one_minute:
        return timedelta()

    total_minutes = max(1, (total_seconds + 59) // 60)
    return timedelta(minutes=total_minutes)


def main_keyboard(*, team_button=None, targeted=False):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True, selective=targeted)
    markup.row(
        KeyboardButton(START_SHIFT_TEXT),
        KeyboardButton(START_BREAK_TEXT),
    )
    markup.row(
        KeyboardButton(STOP_BREAK_TEXT),
        KeyboardButton(END_SHIFT_TEXT),
    )
    markup.row(KeyboardButton(team_button or STATUS_TEXT), KeyboardButton(SELECT_CAPTURE_TEXT))
    markup.row(KeyboardButton(MARK_FOR_MASTER_TEXT), KeyboardButton(ADD_TASK_TEXT))
    return markup


def bot_topic_keyboard(*, add_worker=False, targeted=False):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True, selective=targeted)
    markup.row(KeyboardButton(WHO_ON_SHIFT_TEXT), KeyboardButton(STATUS_TEXT))
    markup.row(KeyboardButton(WEATHER_FORECAST_TEXT))
    markup.row(KeyboardButton(SHIFT_REPORT_TEXT), KeyboardButton(ADD_TASK_TEXT))
    if add_worker:
        markup.row(KeyboardButton(ADD_WORKER_TEXT))
    return markup


def events_keyboard(*, targeted=False, foreman=False):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True, selective=targeted)
    markup.row(KeyboardButton(SHIFT_GOAL_TEXT), KeyboardButton(EVENTS_STATUS_TEXT))
    markup.row(KeyboardButton(EVENTS_CAPTURE_TEXT), KeyboardButton(EVENTS_WEATHER_TEXT))
    markup.row(KeyboardButton(SHIFT_REPORT_TEXT), KeyboardButton(EVENTS_DASHBOARD_TEXT))
    if targeted and foreman:
        markup.row(*(KeyboardButton(label) for label in FOREMAN_BUTTONS))
    return markup


def materials_keyboard():
    markup = ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True)
    markup.row(KeyboardButton(MATERIALS_TEXT), KeyboardButton(MATERIAL_RETURN_TEXT))
    markup.row(KeyboardButton(INVENTORY_TEXT), KeyboardButton(DEFECT_TEXT))
    markup.row(KeyboardButton(BALANCE_TEXT), KeyboardButton(MATERIAL_ORDER_TEXT))
    markup.row(KeyboardButton(MATERIAL_OTHER_MASTER_TEXT))
    return markup


def can_record_sasha_receipt(user_id):
    return str(user_id).strip() in SASHA_RECEIPT_ALLOWED_USER_IDS


def calculations_keyboard(user_id=None):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True)
    markup.row(KeyboardButton(CALC_ADVANCE_TEXT), KeyboardButton(CALC_FULL_PAYMENT_TEXT))
    markup.row(KeyboardButton(CALC_ADJUSTMENT_TEXT), KeyboardButton(CALC_BALANCE_TEXT))
    markup.row(KeyboardButton(CALC_HISTORY_TEXT), KeyboardButton(CALC_CLOSE_CAPTURE_TEXT))
    if can_record_sasha_receipt(user_id):
        markup.row(KeyboardButton(CALC_SASHA_GAVE_TEXT))
    return markup


def is_materials_topic(message):
    """Material operations are permitted only in the configured Telegram topic."""
    thread_id = getattr(message, "message_thread_id", None)
    return (
        bool(MATERIALS_CHAT_ID and MATERIALS_THREAD_ID)
        and str(message.chat.id) == str(MATERIALS_CHAT_ID)
        and str(thread_id) == str(MATERIALS_THREAD_ID)
    )


def is_general_work_topic(message):
    return (bool(GENERAL_WORK_THREAD_ID) and str(message.chat.id) == str(WEATHER_CHAT_ID)
            and str(getattr(message, "message_thread_id", None)) == GENERAL_WORK_THREAD_ID)


def is_events_topic(message):
    """Event actions are shown only in the configured «Події» topic."""
    thread_id = getattr(message, "message_thread_id", None)
    configured_thread_id = str(EVENTS_THREAD_ID).strip() if EVENTS_THREAD_ID else ""
    # Telegram omits message_thread_id for the General topic. In WellPlaceBOT
    # that topic is renamed to «Події» and is configured as topic 1.
    matches_events_thread = (
        str(thread_id) == configured_thread_id
        or (thread_id is None and configured_thread_id == "1")
    )
    return (
        bool(EVENTS_CHAT_ID and EVENTS_THREAD_ID)
        and str(message.chat.id) == str(EVENTS_CHAT_ID)
        and matches_events_thread
    )


def is_bot_topic(message):
    """Summary actions are shown only in the configured «БОТ» topic."""
    thread_id = getattr(message, "message_thread_id", None)
    return (
        bool(BOT_TOPIC_CHAT_ID and BOT_TOPIC_THREAD_ID)
        and str(message.chat.id) == str(BOT_TOPIC_CHAT_ID)
        and str(thread_id) == str(BOT_TOPIC_THREAD_ID)
    )


def configured_calculations_topic(message):
    thread_id = getattr(message, "message_thread_id", None)
    return (
        bool(CALCULATIONS_CHAT_ID and CALCULATIONS_THREAD_ID)
        and str(message.chat.id) == str(CALCULATIONS_CHAT_ID)
        and str(thread_id) == str(CALCULATIONS_THREAD_ID)
    )


def is_calculations_topic(message):
    if configured_calculations_topic(message):
        return True
    user = users.get(str(message.from_user.id), {})
    fallback_context = user.get("calculations_context") or {}
    chat_id, thread_id = message_context(message)
    return (
        str(fallback_context.get("chat_id", "")) == chat_id
        and str(fallback_context.get("thread_id", "")) == thread_id
    )


def message_context(message):
    thread_id = getattr(message, "message_thread_id", None)
    return str(message.chat.id), "" if thread_id is None else str(thread_id)


def pending_delegate_matches_message(pending, message):
    chat_id, thread_id = message_context(message)
    return (
        str(pending.get("chat_id", "")) == chat_id
        and str(pending.get("thread_id", "")) == thread_id
    )


def get_user_name(message):
    first = message.from_user.first_name or ""
    last = message.from_user.last_name or ""
    full_name = f"{first} {last}".strip()
    if not full_name:
        full_name = message.from_user.username or str(message.from_user.id)
    return full_name


def restore_selected_capture(user_id, user):
    if user.get("selected_capture"):
        user["selected_capture_loaded"] = True
        return user["selected_capture"]
    if user.get("selected_capture_loaded") or not SHEET_ID:
        return None

    try:
        capture = load_selected_capture(user_id)
    except Exception as error:
        print(f"Selected capture restoration failed: {error}")
        return None

    user["selected_capture_loaded"] = True
    if capture:
        user["selected_capture"] = capture
    return capture


def get_user(user_id, full_name, *, restore=True):
    user_key = str(user_id)
    user = users.get(user_key)
    if user is None:
        user = {
            "full_name": full_name,
            "shift_started": False,
            "shift_start_time": None,
            "break_active": False,
            "break_start_time": None,
            "total_break": timedelta(),
            "selected_capture": None,
            "shift_capture": None,
            "shift_worker": None,
            "shift_chat_id": None,
            "shift_thread_id": None,
            "shift_id": None,
            "auto_close_in_progress": False,
            "pending_material": None,
            "pending_delegate": None,
            "material_for_worker": None,
            "pending_event": None,
            "pending_goal": None,
            "pending_shift_start": None,
            "pending_shift_close": None,
            "pending_calculation": None,
            "calculations_context": None,
            "selected_capture_loaded": False,
        }
        users[user_key] = user
    if restore:
        restore_selected_capture(user_id, user)
    return user


def send_with_markup(message, text, markup, *, parse_mode=None, reply_to=None):
    send_options = {"reply_markup": markup}
    thread_id = getattr(message, "message_thread_id", None)

    if thread_id is not None:
        send_options["message_thread_id"] = thread_id
    if parse_mode is not None:
        send_options["parse_mode"] = parse_mode
    if reply_to is not None:
        send_options["reply_parameters"] = ReplyParameters(
            message_id=reply_to, allow_sending_without_reply=not getattr(markup, "selective", False)
        )

    return bot.send_message(message.chat.id, text, **send_options)


def send_with_keyboard(message, text, *, parse_mode=None, reply_to=None):
    if is_calculations_topic(message):
        keyboard = calculations_keyboard(message.from_user.id)
    elif is_materials_topic(message):
        keyboard = materials_keyboard()
    elif is_events_topic(message):
        if FOREMAN_EVENTS_MENU:
            # Telegram also targets @mentions. Never attach the owner's row to
            # user-supplied mentions or to a synthetic message from a callback.
            trigger = getattr(message, "message_id", None)
            if (trigger and getattr(message, "text", None) and not getattr(message, "sender_chat", None)
                    and not getattr(message.from_user, "is_bot", False)
                    and "@" not in text and "tg://user" not in text and reply_to in (None, trigger)):
                markup = events_keyboard(targeted=True, foreman=foreman_context(message))
                return send_with_markup(message, text, markup, parse_mode=parse_mode, reply_to=trigger)
            return send_with_markup(message, text, None, parse_mode=parse_mode, reply_to=reply_to)
        keyboard = events_keyboard()
    elif is_bot_topic(message):
        trigger = getattr(message, "message_id", None)
        if (DAILY_PAYMENTS_ENABLED and trigger and getattr(message, "text", None)
                and foreman_context(message) and "@" not in text and "tg://user" not in text
                and reply_to in (None, trigger)):
            return send_with_markup(message, text, bot_topic_keyboard(add_worker=True, targeted=True),
                                    parse_mode=parse_mode, reply_to=trigger)
        keyboard = bot_topic_keyboard()
    elif TEAM_ACTIONS_ENABLED and team_work_topic(message):
        trigger = getattr(message, "message_id", None)
        if (not trigger or not getattr(message, "text", None) or getattr(message, "sender_chat", None)
                or "@" in text or "tg://user" in text or reply_to not in (None, trigger)):
            return send_with_markup(message, text, None, parse_mode=parse_mode, reply_to=reply_to)
        button = team_menu.BUTTON if team_allowed(message) else None
        return send_with_markup(message, text, main_keyboard(team_button=button, targeted=True),
                                parse_mode=parse_mode, reply_to=trigger)
    else:
        keyboard = main_keyboard()
    send_with_markup(message, text, keyboard, parse_mode=parse_mode, reply_to=reply_to)


def goal_inline_markup(rows):
    markup = InlineKeyboardMarkup()
    for row in rows:
        markup.row(*(InlineKeyboardButton(label, callback_data=data) for label, data in row))
    return markup


def goal_edit_or_send(message, pending, text, markup):
    opening = "subject_user_id" in pending
    id_field = "prompt_id" if opening else "goal_message_id"
    message_id = pending.get(id_field)
    if message_id is not None:
        try:
            bot.edit_message_text(
                text,
                chat_id=message.chat.id,
                message_id=message_id,
                reply_markup=markup,
            )
            return
        except Exception as error:
            print(f"Goal message editing failed: {error}")

    reply_to = getattr(message, "message_id", None) if opening else None
    sent_message = send_with_markup(message, text, markup, reply_to=reply_to)
    sent_id = getattr(sent_message, "message_id", None)
    if sent_id is not None:
        pending[id_field] = sent_id


def paired_inline_rows(items):
    return [items[index:index + 2] for index in range(0, len(items), 2)]


def current_work_capture(user):
    """Return the capture that should receive current work records."""
    if user.get("foreman_started_at"):
        return user["foreman_capture"]
    if user.get("general_work_started_at"):
        return user.get("general_work_capture") or user.get("shift_capture")
    return user.get("shift_capture") or user.get("selected_capture")


def current_goal_capture(user):
    return user.get("shift_capture") or user.get("selected_capture")


def ensure_shift_id(user):
    if not user.get("shift_id"):
        start = user.get("shift_start_time") or now_dt()
        user["shift_id"] = f"shift-{start:%Y%m%d%H%M%S}-{uuid4().hex[:8]}"
    return user["shift_id"]


@serialize_shift_transition
def start_shift_goal(message):
    user = get_user(message.from_user.id, get_user_name(message))
    lines = today_goal_lines(message.from_user.id)
    if lines:
        send_plan_text(message, "\n".join(lines))
    if (user.get("pending_shift_start") or user.get("pending_shift_close")
            or pending_close_for_shift(user.get("shift_id"))[1]):
        send_with_markup(message, "Спочатку завершіть поточну дію зі зміною.", None)
        return
    if not user.get("shift_started") or user.get("shift_start_time") is None:
        if not lines:
            send_with_keyboard(message, "Спочатку відкрийте зміну у відповідній робочій гілці.")
        return

    capture = current_goal_capture(user)
    if not capture:
        user["pending_goal"] = {"stage": "waiting_capture"}
        choose_capture(message)
        return

    user["pending_goal"] = {
        "stage": "home",
        "context": event_context(message),
        "expires": now_dt() + GOAL_INPUT_TIMEOUT,
        "shift_id": ensure_shift_id(user),
        "shift_start": user["shift_start_time"],
        "capture": dict(capture),
        "creator_id": str(message.from_user.id),
        "creator_name": (user.get("shift_worker") or {}).get("name") or get_user_name(message),
        "selected_participant_ids": {str(message.from_user.id)},
    }
    render_goal_step(message, user["pending_goal"])


def goal_team_candidates(pending):
    workers = get_active_workers()
    creator_id = pending["creator_id"]
    if not any(str(worker["telegram_user_id"]) == creator_id for worker in workers):
        workers.insert(0, {
            "telegram_user_id": creator_id,
            "name": pending["creator_name"],
            "role": "",
            "brigade": "",
        })
    candidates = {str(w["telegram_user_id"]): w for w in workers}
    pending["team_candidates"] = list(candidates.values())
    pending["selected_participant_ids"].intersection_update(candidates)
    pending["team_page"] = 0


def render_goal_step(message, pending, error_text=""):
    stage = pending["stage"]
    prefix = f"{error_text}\n\n" if error_text else ""
    opening = "subject_user_id" in pending
    if opening:
        prefix += f"{pending['worker']['name']} · {pending['capture']['name']}"
        if pending["operation_time"]:
            prefix += f" · {pending['operation_time']:%H:%M}"
        prefix += "\n"

    if stage == "home":
        goal_edit_or_send(message, pending, prefix + "Ціль зміни", goal_inline_markup([
            [("Нова ціль", "g:new"), ("Закрити ціль", "g:close")],
        ]))
        return

    if stage == "type":
        personal = (GOAL_PERSONAL_TEXT, "g:type:personal")
        team = (GOAL_TEAM_TEXT, "g:type:team")
        cancel = (EVENT_CANCEL_TEXT, "g:cancel")
        if opening:
            rows = [[personal, team], [(SKIP_SHIFT_GOAL_TEXT, SKIP_SHIFT_GOAL_CALLBACK)], [cancel]]
            question = "Яка ціль зміни? Особисту можна написати одразу."
        else:
            rows = [[personal, team], [(GOAL_BACK_TEXT, "g:back"), cancel]]
            question = "Ціль зміни · Оберіть тип задачі:"
        goal_edit_or_send(message, pending, prefix + question, goal_inline_markup(rows))
        return

    if stage == "team":
        candidates = pending.get("team_candidates", [])
        page = pending.get("team_page", 0)
        page_size = GOAL_TEAM_PAGE_SIZE
        visible = candidates[page * page_size:(page + 1) * page_size]
        selected = pending["selected_participant_ids"]
        items = []
        for index, worker in enumerate(visible, start=page * page_size):
            worker_id = str(worker["telegram_user_id"])
            marker = "✅ " if worker_id in selected else ""
            items.append((f"{marker}{worker['name']}", f"g:team:{index}"))
        rows = paired_inline_rows(items)
        navigation = []
        if page > 0:
            navigation.append(("◀️", "g:team:prev"))
        if (page + 1) * page_size < len(candidates):
            navigation.append(("▶️", "g:team:next"))
        if navigation:
            rows.append(navigation)
        rows.append([("✅ Учасників обрано", "g:team:done")])
        rows.append([(GOAL_BACK_TEXT, "g:back"), (EVENT_CANCEL_TEXT, "g:cancel")])
        goal_edit_or_send(
            message,
            pending,
            f"{prefix}Групова задача · Оберіть учасників. Обрано: {len(selected)}.",
            goal_inline_markup(rows),
        )
        return

    if stage == "review":
        titles = [f"#{index:02d} {goal_tag_line(text)}" for index, text in enumerate(pending["goal_tags"], 1)]
        rows = [[(ADD_SHIFT_GOAL_TEXT, "g:add")]] if len(titles) < GOAL_LIST_LIMIT else []
        rows.append([("Готово", "g:done")])
        goal_edit_or_send(message, pending, f"{prefix}Цілі зміни збережено\n\n" + "\n".join(titles),
                          goal_inline_markup(rows))
        return

    if stage == "text":
        title = GOAL_PERSONAL_TEXT
        if pending["goal_type"] == "team":
            title = GOAL_TEAM_TEXT + " · " + ", ".join(goal_participants(pending)[1])[:600]
        continuing = bool(pending.get("goal_tags"))
        rows = [[("Готово", "g:done")]] if continuing else [
            [(GOAL_BACK_TEXT, "g:back"), (EVENT_CANCEL_TEXT, "g:cancel")]]
        goal_edit_or_send(
            message, pending, f"{prefix}{title}\nНадішліть текст цілі одним повідомленням.",
            goal_inline_markup(rows),
        )


def goal_tag_line(text, limit=140):
    line = " ".join(text.split())
    return line if len(line) <= limit else line[:limit - 1] + "…"


def continue_goal_list(message, actor, payload, *, prompt_id=None):
    pending = dict(payload, stage="review", context=event_context(message),
                   expires=now_dt() + GOAL_INPUT_TIMEOUT,
                   goal_message_id=prompt_id, goal_tags=[payload["subprocess"]])
    actor["pending_goal"] = pending
    render_goal_step(message, pending)


def parse_goal_actual(value):
    text = str(value or "").strip().replace(" ", "").replace(",", ".")
    if not re.fullmatch(r"\d+(?:\.\d+)?", text):
        raise ValueError("Введіть факт числом, наприклад 25 або 12,5.")
    number = float(text)
    if number < 0:
        raise ValueError("Факт не може бути від’ємним.")
    return number


def format_goal_number(value):
    number = float(value or 0)
    if number.is_integer():
        return str(int(number))
    return f"{number:.2f}".rstrip("0").rstrip(".").replace(".", ",")


SHIFT_MEASURE = re.compile(
    r"(?<![\w.,+−-])(?P<amount>\d{1,9}(?:[.,]\d{1,6})?)\s*"
    r"(?:(?P<area>м\s*[²2]|м\.?\s*кв\.?|кв\.?\s*м\.?|квадрат(?:ів|и)?)|"
    r"(?P<length>м\.?\s*п\.?|пог\.?\s*м\.?)|"
    r"(?P<pieces>шт\.?|штук(?:а|и)?)|(?P<sections>секці(?:я|ї|й)))(?!\w)",
    re.IGNORECASE,
)
SHIFT_MEASURE_UNITS = {"area": "м²", "length": "м.п.", "pieces": "шт.", "sections": "секції"}


def single_shift_measure(text):
    matches = list(SHIFT_MEASURE.finditer(text))
    if len(matches) != 1:
        return None
    match = matches[0]
    return float(match["amount"].replace(",", ".")), SHIFT_MEASURE_UNITS[match.lastgroup]


def goal_completion_measure(text, unit):
    text = text.strip()
    match = SHIFT_MEASURE.fullmatch(text)
    raw, label = (match["amount"], SHIFT_MEASURE_UNITS[match.lastgroup]) if match else (text, unit)
    if not label or not re.fullmatch(r"[0-9]{1,7}(?:[.,][0-9]{1,3})?", raw):
        raise ValueError("Вкажіть обсяг з одиницею: 12,5 м², 8 м.п. або 4 шт.")
    known = SHIFT_MEASURE.fullmatch(f"1 {unit}")
    if unit and label != unit and (not known or label != SHIFT_MEASURE_UNITS[known.lastgroup]):
        raise ValueError(f"Для цієї цілі одиниця: {unit}.")
    amount = float(raw.replace(",", "."))
    if amount <= 0:
        raise ValueError("Обсяг має бути більшим за нуль.")
    return amount, unit or label


def send_shift_start_prompt(message, pending, error_text=""):
    if "stage" not in pending:
        # The worker, not the delegate pressing buttons, always belongs to the group.
        worker_id = pending["subject_user_id"]
        pending.update(stage="type", creator_id=worker_id, creator_name=pending["worker"]["name"],
                       selected_participant_ids={worker_id})
    if error_text and not pending.get("resume_id"):
        error_text = "Зміна ще не відкрита. " + error_text
    render_goal_step(message, pending, error_text)


@serialize_shift_transition
def handle_shift_start_text(message, text):
    actor_id = str(message.from_user.id)
    actor = users.get(actor_id, {})
    pending = actor.get("pending_shift_start")
    if not pending or not pending_delegate_matches_message(pending, message):
        return False
    reply_id = getattr(getattr(message, "reply_to_message", None), "message_id", None)
    if getattr(message, "is_topic_message", False) and reply_id == getattr(message, "message_thread_id", None):
        reply_id = None
    skip = text in {SKIP_SHIFT_GOAL_TEXT, "Пропустити ціль зміни"}
    if pending["stage"] == "team" or text == DELEGATE_CONFIRM_TEXT:
        return True
    if not skip:
        if not text or (reply_id is not None and reply_id != pending.get("prompt_id")):
            return False
    subject = users.get(pending["subject_user_id"])
    resume = pending.get("resume_id")
    if resume and (not subject or subject is not actor or not foreman_context(message)
                   or subject.get("shift_id") != resume or not subject.get("foreman_started_at")
                   or subject["foreman_started_at"] != pending["foreman_start"]
                   or foreman_problem(subject, "end")):
        actor["pending_shift_start"] = None
        send_with_keyboard(message, "Перехід уже недоступний. Перевірте статус зміни.")
        return True
    if not subject or (subject["shift_started"] and not resume):
        actor["pending_shift_start"] = None
        send_with_keyboard(message, "Нове відкриття скасовано: зміна вже відкрита або працівника не знайдено.")
        return True
    confirmed_at = now_dt()
    if pending["requested_date"] != confirmed_at.date():
        actor["pending_shift_start"] = None
        send_with_keyboard(message, "Це запитання з минулого дня. Натисніть «Початок зміни» ще раз.")
        return True
    if len(text) > 4096:
        send_shift_start_prompt(message, pending, "Скоротіть ціль до одного повідомлення (4096 символів).")
        return True
    when = pending["operation_time"] or pending.get("first_goal_time") or confirmed_at
    shift_start = subject["shift_start_time"] if resume else when
    shift_id = resume or pending.get("first_goal_shift_id") or f"shift-{shift_start:%Y%m%d%H%M%S}-{uuid4().hex[:8]}"
    if resume and when <= subject["foreman_started_at"]:
        send_shift_start_prompt(message, pending, "Час переходу має бути пізніше початку.")
        return True
    worker, capture = pending["worker"], pending["capture"]
    worker_id = pending["subject_user_id"]
    goal = None
    if not skip:
        team = pending["stage"] == "text" and pending["goal_type"] == "team"
        # A quantity in a group plan is not an individual target for each participant.
        measure = None if team else single_shift_measure(text)
        target, unit = measure if measure and measure[0] > 0 else ("", "")
        goal = pending.get("first_goal")
        if goal is None:
            goal = {
                "shift_id": shift_id, "shift_start": shift_start, "capture": capture,
                "creator_id": actor_id, "creator_name": actor["full_name"], "goal_type": "team" if team else "personal",
                "responsible_id": worker_id, "responsible_name": worker["name"],
                "selected_participant_ids": pending["selected_participant_ids"] if team else {worker_id},
                "team_candidates": pending["team_candidates"] if team else [worker],
                "process": "", "category": "", "subprocess": text, "unit": unit, "target": target, "tagged": True,
            }
            pending.update(first_goal=goal, first_goal_time=when, first_goal_shift_id=shift_id)
        if goal["subprocess"] != text:
            send_shift_start_prompt(message, pending, "Підтвердіть повторно той самий текст цілі або пропустіть цілі.")
            return True
        try:
            append_shift_goal(message, goal, value_input_option="RAW")
        except Exception as error:
            print(f"Quick shift goal saving failed: {error}")
            send_shift_start_prompt(message, pending, "Не вдалося зберегти ціль. Спробуйте ще раз.")
            return True
    actor["pending_shift_start"] = None
    if resume:
        finish_foreman(message, subject, when, capture)
    else:
        activate_shift(message, subject, worker, capture, shift_start, shift_id)
    if goal:
        continue_goal_list(message, actor, goal, prompt_id=pending.get("prompt_id"))
    elif pending.get("prompt_id") is not None:
        try:
            bot.edit_message_reply_markup(chat_id=message.chat.id, message_id=pending["prompt_id"], reply_markup=None)
        except Exception as error:
            print(f"Shift start button cleanup failed: {error}")
    return True


@bot.callback_query_handler(func=lambda call: getattr(call, "data", None) == SKIP_SHIFT_GOAL_CALLBACK)
@serialize_shift_transition
def skip_shift_goal_callback(call):
    actor = users.get(str(call.from_user.id), {})
    pending = actor.get("pending_shift_start")
    prompt = getattr(call, "message", None)
    if (not pending or pending["stage"] != "type" or not prompt or pending.get("prompt_id") != prompt.message_id
            or pending["chat_id"] != str(prompt.chat.id)):
        bot.answer_callback_query(call.id, "Ця кнопка не для вас або запитання вже закрите.", show_alert=True)
        return
    bot.answer_callback_query(call.id)
    message = SimpleNamespace(
        chat=prompt.chat, from_user=call.from_user, message_id=prompt.message_id,
        message_thread_id=int(pending["thread_id"]) if pending["thread_id"] else None,
    )
    handle_shift_start_text(message, SKIP_SHIFT_GOAL_TEXT)


def get_shift_goals_worksheet():
    spreadsheet = get_sheet()
    try:
        worksheet = spreadsheet.worksheet(SHIFT_GOALS_SHEET)
    except gspread.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(
            title=SHIFT_GOALS_SHEET,
            rows=1000,
            cols=len(SHIFT_GOAL_HEADERS),
        )
        worksheet.update(range_name="A1", values=[SHIFT_GOAL_HEADERS])
        return worksheet

    headers = worksheet.row_values(1)
    if not headers:
        if worksheet.col_count < len(SHIFT_GOAL_HEADERS):
            worksheet.add_cols(len(SHIFT_GOAL_HEADERS) - worksheet.col_count)
        worksheet.update(range_name="A1", values=[SHIFT_GOAL_HEADERS])
        return worksheet
    if [normalize_sheet_header(value) for value in headers[:len(SHIFT_GOAL_HEADERS)]] != [
        normalize_sheet_header(value) for value in SHIFT_GOAL_HEADERS
    ]:
        raise ValueError(
            f"Вкладка «{SHIFT_GOALS_SHEET}» має іншу структуру; дані не змінено."
        )
    return worksheet


def goal_participants(pending):
    selected = pending["selected_participant_ids"]
    candidates = pending.get("team_candidates") or []
    by_id = {str(worker["telegram_user_id"]): worker["name"] for worker in candidates}
    by_id.setdefault(pending["creator_id"], pending["creator_name"])
    participant_ids = sorted(selected)
    return participant_ids, [by_id[user_id] for user_id in participant_ids]


def append_shift_goal(message, pending, *, value_input_option="USER_ENTERED"):
    if pending.get("saved"):
        return pending["goal_id"]
    participant_ids, participant_names = goal_participants(pending)
    pending["participant_names"] = participant_names
    timestamp = now_dt()
    worksheet = get_shift_goals_worksheet()
    goal_id = pending.get("goal_id")
    if goal_id:
        # A write can succeed even if its network response is lost.
        existing = next((row for row in worksheet.get_all_values()[1:] if row and row[0] == goal_id), None)
        if existing is not None:
            if existing[16:17] != [pending["subprocess"]]:
                raise ValueError("Ціль уже записана з іншим текстом.")
            pending["saved"] = True
            return goal_id
    else:
        prefix = GOAL_TAG_PREFIX if pending.get("tagged") else "goal-"
        goal_id = pending["goal_id"] = prefix + uuid4().hex
    worksheet.append_row([
        goal_id,
        pending["shift_id"],
        pending["shift_start"].strftime("%d.%m.%Y"),
        format_datetime(pending["shift_start"]),
        pending["capture"].get("capture_id", ""),
        pending["capture"].get("name", ""),
        pending["capture"].get("project", ""),
        "Командна" if pending["goal_type"] == "team" else "Особиста",
        pending["creator_id"],
        pending["creator_name"],
        ";".join(participant_ids),
        "; ".join(participant_names),
        pending.get("responsible_id", pending["creator_id"]),
        pending.get("responsible_name", pending["creator_name"]),
        pending["process"],
        pending["category"],
        pending["subprocess"],
        pending["unit"],
        pending["target"],
        "",
        "",
        "Заплановано",
        format_datetime(timestamp),
        format_datetime(timestamp),
    ], value_input_option=value_input_option)
    pending["saved"] = True
    pending["goal_id"] = goal_id
    return goal_id


def split_goal_participant_ids(value):
    return {part.strip() for part in str(value or "").split(";") if part.strip()}


def read_goal_completion(value):
    if not value:
        return {}
    try:
        result = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(result, dict):
        return None
    photos = result.get("photos")
    if (not isinstance(photos, list) or len(photos) > GOAL_PHOTO_LIMIT or not all(
            isinstance(url, str) and re.fullmatch(r"https://t\.me/c/[0-9]{1,20}/[0-9]{1,20}", url)
            for url in photos)):
        return None
    if "at" not in result:
        return {"photos": photos}
    if (not isinstance(result["at"], str) or parse_sheet_datetime(result["at"]) is None
            or not re.fullmatch(r"[0-9]{1,20}", str(result.get("by", "")))
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", str(result.get("shift", "")))):
        return None
    return {key: result[key] for key in ("at", "by", "shift", "photos")}


def goal_record(row, row_number=None):
    target = sheet_number(get_record_value(row, {"план"}))
    raw_actual = get_record_value(row, {"факт"})
    actual = None if raw_actual is None or str(raw_actual).strip() == "" else sheet_number(raw_actual)
    percentage = None if actual is None or target <= 0 else round(actual / target * 100, 1)
    return {
        "row_number": row_number,
        "goal_id": str(get_record_value(row, {"goal_id"}) or "").strip(),
        "shift_id": str(get_record_value(row, {"shift_id"}) or "").strip(),
        "date": str(get_record_value(row, {"дата"}) or "").strip(),
        "capture": str(get_record_value(row, {"захватка"}) or "").strip(),
        "creator_id": str(get_record_value(row, {"creator_id"}) or "").strip(),
        "participant_ids": split_goal_participant_ids(
            get_record_value(row, {"participant_ids"})
        ),
        "responsible_id": str(get_record_value(row, {"responsible_id"}) or "").strip(),
        "participants": str(get_record_value(row, {"учасники"}) or "").strip(),
        "process": str(get_record_value(row, {"процес"}) or "").strip(),
        "category": str(get_record_value(row, {"етап"}) or "").strip(),
        "subprocess": str(get_record_value(row, {"підпроцес"}) or "").strip(),
        "unit": str(get_record_value(row, {"одиниця"}) or "").strip(),
        "target": target,
        "actual": actual,
        "percentage": percentage,
        "status": str(get_record_value(row, {"статус"}) or "Заплановано").strip(),
        "completion": read_goal_completion(get_record_value(row, {SHIFT_GOAL_RESULT_HEADER})),
    }


def load_shift_goal_records():
    try:
        worksheet = get_sheet().worksheet(SHIFT_GOALS_SHEET)
    except gspread.WorksheetNotFound:
        return None, []
    records = [
        goal_record(row, row_number)
        for row_number, row in enumerate(get_all_records_preserving_formatted_values(worksheet), start=2)
    ]
    return worksheet, records


def goals_for_user_date(user_id, target_date, capture_name=""):
    _, goals = load_shift_goal_records()
    expected_id = str(user_id)
    expected_date = target_date.strftime("%d.%m.%Y")
    return [
        goal
        for goal in goals
        if goal["date"] == expected_date
        and expected_id in goal["participant_ids"]
        and goal["status"].casefold() not in {"скасовано", "видалено"}
        and (not capture_name or goal["capture"] == capture_name)
    ]


def goals_for_active_shift(user, worker_id, records=None):
    shift_start = user.get("shift_start_time")
    if shift_start is None:
        return []
    goals = load_shift_goal_records()[1] if records is None else records
    expected_id = str(worker_id)
    expected_date = shift_start.strftime("%d.%m.%Y")
    shift_id = str(user.get("shift_id") or "")
    matching = []
    seen = set()
    for goal in goals:
        key = goal.get("goal_id", "")
        if (goal["date"] != expected_date or expected_id not in goal["participant_ids"]
                or goal.get("status", "").casefold() in {"скасовано", "видалено"}
                or (goal["shift_id"] != shift_id and len(goal["participant_ids"]) <= 1)
                or (key and key in seen)):
            continue
        matching.append(goal)
        if key:
            seen.add(key)
    return matching


def goal_is_recorded(goal):
    return goal.get("actual") is not None or bool((goal.get("completion") or {}).get("at"))


def goal_actual_note(goal):
    if goal.get("actual") is None:
        return ""
    amount = f"{goal['actual']:.6f}".rstrip("0").rstrip(".").replace(".", ",")
    return f"Обсяг: {amount} {goal['unit']}".rstrip()


def goal_completion_status(goal):
    return "partial" if goal["status"].casefold() == "частково" else "done"


def save_goal_completion(message, pending, *, finish=False, measure=None, photos=()):
    worker_id = str(message.from_user.id)
    user = users[worker_id]
    worksheet, records = load_shift_goal_records()
    matches = [row for row in records if row["goal_id"] == pending["result_goal"]["goal_id"]]
    if (len(matches) != 1 or not goals_for_active_shift(user, worker_id, matches)
            or str(user.get("shift_chat_id")) != str(message.chat.id)):
        raise ValueError("Ціль більше не доступна для цієї зміни.")
    goal = matches[0]
    previous = goal["completion"]
    if previous is None:
        raise ValueError("Є незрозумілий запис виконання. Його не змінено.")
    if finish and goal_is_recorded(goal):
        return goal, "Результат цієї цілі вже зафіксовано."
    if measure and goal["unit"] and goal["unit"] != measure[1]:
        raise ValueError(f"Для цієї цілі одиниця: {goal['unit']}.")

    links = list(previous.get("photos", ()))
    if photos:
        chat_id = str(message.chat.id)
        if not re.fullmatch(r"-100[0-9]{1,20}", chat_id):
            raise ValueError("Додавайте фото в робочій групі.")
        links = list(dict.fromkeys([*links, *(f"https://t.me/c/{chat_id[4:]}/{mid}" for mid in photos)]))
        if len(links) > GOAL_PHOTO_LIMIT:
            count = len(previous.get("photos", ()))
            raise ValueError(f"Ліміт на одну ціль: {GOAL_PHOTO_LIMIT} фото. Додано раніше: {count}.")
    if not finish and links == previous.get("photos", []):
        return goal, "Ці фото вже додано."

    extended = [*SHIFT_GOAL_HEADERS, SHIFT_GOAL_RESULT_HEADER]
    headers = worksheet.row_values(1)
    if headers == SHIFT_GOAL_HEADERS:
        if worksheet.col_count < len(extended):
            worksheet.add_cols(len(extended) - worksheet.col_count)
        worksheet.update(range_name="Y1:Y1", values=[[SHIFT_GOAL_RESULT_HEADER]])
    elif headers != extended:
        raise ValueError("Структура вкладки цілей змінилась. Дані не змінено.")

    row = goal["row_number"]
    timestamp = format_datetime(now_dt())
    result = dict(previous, photos=links)
    updates = []
    if finish:
        amount, unit = measure if measure else (None, goal["unit"])
        target = goal["target"]
        percentage = round(amount / target * 100, 1) if amount is not None and target > 0 else None
        status = GOAL_ANSWER_LABELS["partial" if percentage is not None and amount < target else "done"]
        if measure and not goal["unit"]:
            updates.append({"range": f"R{row}:R{row}", "values": [[unit]]})
        updates.append({"range": f"T{row}:V{row}", "values": [[
            amount if amount is not None else "", percentage if percentage is not None else "", status,
        ]]})
        result.update(at=timestamp, by=worker_id, shift=pending["shift_id"])
        goal.update(actual=amount, unit=unit, percentage=percentage, status=status)
    updates.append({"range": f"X{row}:Y{row}", "values": [[timestamp, json.dumps(result, separators=(",", ":"))]]})
    worksheet.batch_update(updates, value_input_option="RAW")
    goal["completion"] = result
    return goal, (f"Ціль закрито · {goal['status']}." if finish else f"Фото додано: {len(links)}.")


def update_goal_actual(goal, actual):
    worksheet, rows = load_shift_goal_records()
    matches = [row for row in rows if row["goal_id"] and row["goal_id"] == goal.get("goal_id")]
    if worksheet is None or len(matches) != 1:
        raise ValueError("Запис цілі не знайдено.")
    current = matches[0]
    if (current.get("completion") or {}).get("at"):
        goal.update(current)
        return
    headers = worksheet.row_values(1)
    columns = {
        normalize_sheet_header(header): index
        for index, header in enumerate(headers, start=1)
    }
    target = current["target"]
    percentage = round(actual / target * 100, 1) if target > 0 else 0.0
    status = "Виконано" if actual >= target else "Частково"
    values = {
        "факт": actual,
        "виконання, %": percentage,
        "статус": status,
        "оновлено": format_datetime(now_dt()),
    }
    for header, value in values.items():
        column = columns.get(normalize_sheet_header(header))
        if column is None:
            raise ValueError(f"У вкладці «{SHIFT_GOALS_SHEET}» немає колонки «{header}».")
        worksheet.update_cell(current["row_number"], column, value)
    goal.update({"actual": actual, "percentage": percentage, "status": status})


def format_goal_progress(goal):
    if goal["target"] <= 0:
        line = f"• {goal['subprocess']} · {goal['capture']}"
        if (goal.get("completion") or {}).get("at"):
            return " · ".join(filter(None, (line, goal["status"], goal_actual_note(goal))))
        return line
    fact = "—" if goal.get("actual") is None else format_goal_number(goal["actual"])
    percentage_value = goal.get("percentage")
    percentage = "—" if percentage_value is None else f"{format_goal_number(percentage_value)}%"
    filled = 0 if percentage_value is None else min(10, int(percentage_value // 10))
    progress_bar = "█" * filled + "░" * (10 - filled)
    state = (goal["status"] if (goal.get("completion") or {}).get("at")
             else "Виконано" if percentage_value is not None and percentage_value >= 100 else "У процесі")
    shared = "Командна · " if len(goal.get("participant_ids", set())) > 1 else ""
    return (
        f"• {goal['subprocess']} · {goal['capture']}\n"
        f"  {progress_bar} {percentage} · {shared}{state}\n"
        f"  План {format_goal_number(goal['target'])} {goal['unit']} · Факт {fact} {goal['unit']}"
    )


def active_goal(user, message):
    pending = user.get("pending_goal") or {}
    owner = users.get(pending.get("responsible_id"), user)
    if (not owner.get("shift_started") or not pending.get("shift_id")
            or pending["shift_id"] != owner.get("shift_id")
            or pending["context"] != event_context(message)
            or now_dt() > pending["expires"]
            or pending_close_for_shift(pending["shift_id"])[1]):
        return None
    return pending


GOAL_RESULT_TITLE = "Ціль зміни · Виконання"


def render_goal_completion(message, pending, notice="", *, fresh=False):
    stage = pending["stage"]
    rows = []
    lines = [GOAL_RESULT_TITLE]
    if notice:
        lines.append(notice)
    if stage == "result_list":
        goals, page = pending["result_goals"], pending["result_page"]
        start = page * GOAL_RESULT_PAGE_SIZE
        lines.append("Оберіть ціль." if goals else "Для цієї зміни поки немає цілей.")
        for index, goal in enumerate(goals[start:start + GOAL_RESULT_PAGE_SIZE], start):
            marker = "✓ " if goal_is_recorded(goal) else ""
            rows.append([(f"{marker}{index + 1}. {goal_tag_line(goal['subprocess'], 48)}", str(index))])
        navigation = []
        if page:
            navigation.append(("◀", "prev"))
        if start + GOAL_RESULT_PAGE_SIZE < len(goals):
            navigation.append(("▶", "next"))
        if navigation:
            rows.append(navigation)
        rows.append([(GOAL_BACK_TEXT, "home")])
    else:
        goal = pending["result_goal"]
        photos = len((goal.get("completion") or {}).get("photos", ()))
        kind = "Групова ціль" if len(goal["participant_ids"]) > 1 else "Особиста ціль"
        lines.append(f"{kind} · {goal['capture']}\n{goal_tag_line(goal['subprocess'], 350)}")
        if goal_is_recorded(goal):
            lines.append(" · ".join(filter(None, (goal["status"], goal_actual_note(goal)))))
        if photos:
            lines.append(f"Фото: {photos}/{GOAL_PHOTO_LIMIT}")
        if stage == "result_volume":
            unit = goal["unit"]
            example = f"12,5 {unit}" if unit else "12,5 м², 8 м.п. або 4 шт."
            lines.append(f"Відповідайте на це повідомлення. Наприклад: {example}")
            rows.append([("Закрити без обсягу", "finish")])
        elif stage == "result_photo":
            lines.append("Надішліть фото або альбом відповіддю на це повідомлення.")
        else:
            actions = []
            if not goal_is_recorded(goal):
                actions.append(("Вказати обсяг", "volume"))
            if photos < GOAL_PHOTO_LIMIT:
                actions.append(("Додати фото", "photo"))
            if actions:
                rows.append(actions)
        rows.append([(GOAL_BACK_TEXT, "list")] if stage == "result_card" else [("До цілі", "card")])

    if fresh:
        # Replies must keep pointing to the goal that originally asked for them.
        old_id = pending.pop("goal_message_id", None)
        if old_id is not None:
            try:
                bot.edit_message_reply_markup(chat_id=message.chat.id, message_id=old_id, reply_markup=None)
            except Exception:
                pass
    token = pending["result_token"] = uuid4().hex[:10]
    markup = goal_inline_markup([[(label, f"g:r:{token}:{action}") for label, action in row] for row in rows])
    goal_edit_or_send(message, pending, "\n\n".join(lines), markup)


def open_goal_completion_list(message, user, pending):
    if not is_events_topic(message) or str(user.get("shift_chat_id")) != str(message.chat.id):
        raise ValueError("Закривайте цілі в «Подіях» своєї робочої групи.")
    visible = [goal for goal in goals_for_active_shift(user, message.from_user.id)
               if goal["goal_id"] and goal["subprocess"]]
    pending.update(stage="result_list", result_goals=visible, result_page=0)
    pending.pop("result_album", None)
    render_goal_completion(message, pending)


def submit_goal_completion(message, pending, **entries):
    try:
        goal, notice = save_goal_completion(message, pending, **entries)
    except ValueError as error:
        render_goal_completion(message, pending, str(error))
        return
    except Exception as error:
        print(f"Goal completion saving failed: {type(error).__name__}")
        render_goal_completion(message, pending, "Не вдалося підтвердити збереження. Спробуйте ще раз.")
        return
    pending["result_goal"] = goal
    if entries.get("finish") or len(goal["completion"].get("photos", ())) >= GOAL_PHOTO_LIMIT:
        pending["stage"] = "result_card"
    pending["expires"] = now_dt() + GOAL_INPUT_TIMEOUT
    render_goal_completion(message, pending, notice)


def handle_goal_completion_callback(call, user, pending):
    prompt = call.message
    message = SimpleNamespace(chat=prompt.chat, from_user=call.from_user, message_id=prompt.message_id,
                              message_thread_id=getattr(prompt, "message_thread_id", None))
    stage = pending["stage"]
    if call.data == "g:close" and stage == "home":
        bot.answer_callback_query(call.id)
        try:
            open_goal_completion_list(message, user, pending)
        except ValueError as error:
            render_goal_step(message, pending, str(error))
        except Exception as error:
            print(f"Goal completion list failed: {type(error).__name__}")
            render_goal_step(message, pending, "Не вдалося завантажити цілі. Спробуйте ще раз.")
        return
    _, _, token, action = call.data.split(":", 3) if call.data.count(":") == 3 else ("", "", "", "")
    if not stage.startswith("result_") or not token or token != pending.get("result_token"):
        bot.answer_callback_query(call.id, "Меню вже змінилося.")
        return
    bot.answer_callback_query(call.id)
    pending["expires"] = now_dt() + GOAL_INPUT_TIMEOUT
    if stage == "result_list":
        page, goals = pending["result_page"], pending["result_goals"]
        start = page * GOAL_RESULT_PAGE_SIZE
        if action == "home":
            pending["stage"] = "home"
            render_goal_step(message, pending)
            return
        if action == "prev" and page:
            pending["result_page"] -= 1
        elif action == "next" and start + GOAL_RESULT_PAGE_SIZE < len(goals):
            pending["result_page"] += 1
        elif re.fullmatch(r"[0-9]{1,4}", action) and start <= int(action) < min(start + GOAL_RESULT_PAGE_SIZE, len(goals)):
            pending.update(stage="result_card", result_goal=goals[int(action)])
        else:
            return
        render_goal_completion(message, pending)
    elif stage == "result_card" and action == "list":
        try:
            open_goal_completion_list(message, user, pending)
        except Exception as error:
            print(f"Goal completion list refresh failed: {type(error).__name__}")
            render_goal_completion(message, pending, "Не вдалося оновити список. Спробуйте ще раз.")
    elif stage == "result_card" and action in {"photo", "volume"}:
        if action == "volume" and goal_is_recorded(pending["result_goal"]):
            return
        pending["stage"] = "result_" + action
        render_goal_completion(message, pending, fresh=True)
    elif action == "finish" and stage == "result_volume":
        submit_goal_completion(message, pending, finish=True)
    elif action == "card" and stage in {"result_volume", "result_photo"}:
        pending.pop("result_album", None)
        pending["stage"] = "result_card"
        render_goal_completion(message, pending)


def goal_reply_id(message):
    return getattr(getattr(message, "reply_to_message", None), "message_id", None)


@serialize_shift_transition
def handle_goal_completion_text(message, text):
    if not is_events_topic(message):
        return False
    parent = getattr(message, "reply_to_message", None)
    if parent is None:
        return False
    pending = active_goal(users.get(str(message.from_user.id), {}), message)
    if (not pending or pending["stage"] != "result_volume"
            or pending.get("goal_message_id") != parent.message_id):
        return (getattr(getattr(parent, "from_user", None), "id", None) == BOT_ID
                and (getattr(parent, "text", "") or "").startswith(GOAL_RESULT_TITLE))
    try:
        measure = goal_completion_measure(text, pending["result_goal"]["unit"])
    except ValueError as error:
        render_goal_completion(message, pending, str(error))
        return True
    submit_goal_completion(message, pending, finish=True, measure=measure)
    return True


@serialize_shift_transition
def save_goal_photo_album(message, pending, album, count):
    current = active_goal(users.get(str(message.from_user.id), {}), message)
    if (current is pending and pending["stage"] == "result_photo"
            and pending.get("result_album") is album and len(album["photos"]) == count):
        pending.pop("result_album")
        submit_goal_completion(message, pending, photos=sorted(album["photos"]))


@serialize_shift_transition
def handle_goal_completion_photo(message):
    if not is_events_topic(message):
        return False
    pending = active_goal(users.get(str(message.from_user.id), {}), message)
    if not pending or pending["stage"] != "result_photo" or not getattr(message, "photo", None):
        return False
    group = getattr(message, "media_group_id", None)
    album = pending.get("result_album")
    sibling = group and album and album["id"] == group
    if goal_reply_id(message) != pending.get("goal_message_id") and not sibling:
        return False
    if not group:
        submit_goal_completion(message, pending, photos=[message.message_id])
        return True
    if not sibling:
        if album:
            save_goal_photo_album(message, pending, album, len(album["photos"]))
            if pending["stage"] != "result_photo":
                return True
        pending["result_album"] = album = {"id": group, "photos": set()}
    album["photos"].add(message.message_id)
    timer = threading.Timer(0.9, save_goal_photo_album, args=(message, pending, album, len(album["photos"])))
    timer.daemon = True
    timer.start()
    return True


@serialize_shift_transition
def handle_goal_text(message, text):
    user = users.get(str(message.from_user.id), {})
    pending = active_goal(user, message)
    if not pending or pending["stage"] != "text":
        return False
    if text in {START_SHIFT_TEXT, END_SHIFT_TEXT, START_BREAK_TEXT, STOP_BREAK_TEXT, team_menu.BUTTON,
                SELECT_CAPTURE_TEXT, STATUS_TEXT, MARK_FOR_MASTER_TEXT, WHO_ON_SHIFT_TEXT,
                WEATHER_FORECAST_TEXT, WORK_TIME_TEXT, GENERAL_WORK_BEGIN_TEXT, GENERAL_WORK_END_TEXT,
                SHIFT_REPORT_TEXT, SKIP_SHIFT_GOAL_TEXT, SKIP_SHIFT_REPORT_TEXT, CANCEL_SHIFT_CLOSE_TEXT}:
        user["pending_goal"] = None
        return False
    if text == EVENT_CANCEL_TEXT:
        user["pending_goal"] = None
        send_with_keyboard(message, "Створення цілі скасовано.")
        return True
    reply_id = getattr(getattr(message, "reply_to_message", None), "message_id", None)
    if reply_id not in (None, pending.get("goal_message_id"), getattr(message, "message_thread_id", None)):
        return False
    if not text.strip() or len(text) > 4096:
        send_with_markup(message, "Надішліть непорожній текст до 4096 символів.", None)
        return True

    # The plan may include dates, quantities and several unrelated work items.
    # Store it literally, without extracting one of those numbers as the target.
    pending.update(process="", category="", subprocess=text.strip(), unit="", target="", tagged=True)
    try:
        append_shift_goal(message, pending, value_input_option="RAW")
    except Exception as error:
        print(f"Text goal saving failed: {type(error).__name__}")
        send_with_markup(message, "Не вдалося підтвердити запис. Перевірте «Мій статус» перед повтором.", None)
        return True

    pending.setdefault("goal_tags", []).append(pending["subprocess"])
    pending.update(stage="review", expires=now_dt() + GOAL_INPUT_TIMEOUT)
    render_goal_step(message, pending)
    return True


@serialize_shift_transition
def handle_goal_callback(call):
    message = getattr(call, "message", None)
    if message is None:
        bot.answer_callback_query(call.id, "Меню недоступне.")
        return
    user = users.get(str(call.from_user.id), {})
    start = user.get("pending_shift_start")
    opening = bool(start and start.get("prompt_id") == message.message_id
                   and pending_delegate_matches_message(start, message))
    pending = start if opening else active_goal(user, message)
    if not pending or (not opening and pending.get("goal_message_id") != message.message_id):
        bot.answer_callback_query(call.id, "Це не ваша ціль або меню вже закрито.")
        return
    data, stage = call.data, pending["stage"]
    if not opening and (data == "g:close" or data.startswith("g:r:")):
        handle_goal_completion_callback(call, user, pending)
        return
    if not opening and stage == "home" and data == "g:new":
        pending.update(stage="type", expires=now_dt() + GOAL_INPUT_TIMEOUT)
        bot.answer_callback_query(call.id)
        render_goal_step(message, pending)
        return
    if not opening and data == "g:done" and pending.get("goal_tags"):
        user["pending_goal"] = None
        bot.answer_callback_query(call.id)
        goal_edit_or_send(message, pending, "Цілі зміни збережено.", None)
        return
    if not opening and data == "g:add" and stage == "review" and len(pending["goal_tags"]) < GOAL_LIST_LIMIT:
        pending.pop("goal_id", None)
        pending.pop("saved", None)
        pending.update(stage="text", expires=now_dt() + GOAL_INPUT_TIMEOUT)
        bot.answer_callback_query(call.id)
        render_goal_step(message, pending)
        return
    if data == "g:cancel":
        user["pending_shift_start" if opening else "pending_goal"] = None
        bot.answer_callback_query(call.id)
        notice = "Створення цілі скасовано."
        if opening:
            notice = "Перехід скасовано. Зміна триває." if pending.get("resume_id") else "Відкриття зміни скасовано."
        goal_edit_or_send(message, pending, notice, goal_inline_markup([]))
        return
    if stage == "type" and data == "g:type:personal":
        pending.update(goal_type="personal", stage="text",
                       selected_participant_ids={pending["creator_id"]}, team_candidates=[])
    elif stage == "type" and data == "g:type:team":
        try:
            goal_team_candidates(pending)
        except Exception as error:
            print(f"Goal team loading failed: {type(error).__name__}")
            bot.answer_callback_query(call.id, "Не вдалося завантажити працівників. Спробуйте ще раз.")
            return
        if len(pending["team_candidates"]) < 2:
            bot.answer_callback_query(call.id, "Немає інших активних працівників для групової задачі.")
            return
        pending.update(goal_type="team", stage="team")
    elif stage == "team" and data.startswith("g:team:"):
        action = data.rsplit(":", 1)[-1]
        workers = pending["team_candidates"]
        selected = pending["selected_participant_ids"]
        if action == "prev" and pending["team_page"] > 0:
            pending["team_page"] -= 1
        elif action == "next" and (pending["team_page"] + 1) * GOAL_TEAM_PAGE_SIZE < len(workers):
            pending["team_page"] += 1
        elif action == "done":
            if len(selected) < 2:
                bot.answer_callback_query(call.id, "Оберіть ще хоча б одного учасника.")
                return
            pending["stage"] = "text"
        elif action.isdecimal() and int(action) < len(workers):
            worker_id = str(workers[int(action)]["telegram_user_id"])
            if worker_id == pending["creator_id"]:
                bot.answer_callback_query(call.id, "Основний працівник уже в групі.")
                return
            selected.symmetric_difference_update({worker_id})
        else:
            bot.answer_callback_query(call.id)
            return
    elif not opening and data == "g:back" and stage == "type":
        pending["stage"] = "home"
    elif data == "g:back" and stage in ("team", "text") and not pending.get("goal_tags"):
        pending["stage"] = "team" if stage == "text" and pending["goal_type"] == "team" else "type"
    else:
        bot.answer_callback_query(call.id, "Ця дія вже недоступна.")
        return
    if not opening:
        pending["expires"] = now_dt() + GOAL_INPUT_TIMEOUT
    bot.answer_callback_query(call.id)
    render_goal_step(message, pending)


@bot.callback_query_handler(func=lambda call: str(getattr(call, "data", "")).startswith("g:"))
def goal_callback_handler(call):
    handle_goal_callback(call)


def shift_clock_text(value):
    if isinstance(value, datetime):
        return value.strftime("%H:%M")

    text = str(value or "").strip()
    match = re.search(r"(?:^|\s)(\d{1,2}:\d{2})(?::\d{2})?(?:$|\s)", text)
    return match.group(1) if match else (text or "-")


def get_completed_shifts_for_date(target_date):
    """Read completed shifts without changing the existing «Зміни» worksheet."""
    worksheet = get_sheet().worksheet("Зміни")
    expected_date = target_date.strftime("%d.%m.%Y")
    # The legacy tab has duplicated accounting headers outside the summary's fields.
    return [
        row
        for row in get_all_records_preserving_formatted_values(worksheet)
        if str(get_record_value(row, {"дата"}) or "").strip() == expected_date
    ]


def show_who_is_on_shift(message):
    current = now_dt()
    active_shifts = []
    awaiting = []
    for user in users.values():
        shift_start = user.get("shift_start_time")
        if not user.get("shift_started") or shift_start is None:
            continue
        worker = user.get("shift_worker") or {}
        if team_close_pending(user):
            item = user["pending_shift_close"]
            awaiting.append(f"• {worker['name']} · кінець о {item['shift_end']:%H:%M}")
            continue
        active_shifts.append({
            "name": worker.get("name") or user.get("full_name") or "Працівник",
            "start": shift_start,
            "on_break": bool(user.get("break_active")),
            "general_work": bool(user.get("general_work_started_at") or user.get("foreman_started_at")),
            "capture": (current_work_capture(user) or {}).get("name")
            if str(user.get("shift_chat_id")) == str(message.chat.id) else None,
        })
    active_shifts.sort(key=lambda item: item["start"])

    completed_shifts = []
    completed_error = False
    try:
        completed_shifts = get_completed_shifts_for_date(current.date())
    except Exception as error:
        completed_error = True
        print(f"Completed shift summary failed: {error}")

    lines = [f"Хто на зміні — {current.strftime('%d.%m.%Y')}", "", "🟢 Зараз працюють:"]
    if active_shifts:
        for item in active_shifts:
            status = "на перерві" if item["on_break"] else ("загальні роботи" if item["general_work"] else "на зміні")
            capture = f" · {item['capture']}" if item["capture"] and not item["general_work"] else ""
            lines.append(
                f"• {item['name']} — початок {shift_clock_text(item['start'])} ({status}){capture}"
            )
    else:
        lines.append("— Нікого.")

    if awaiting:
        lines.extend(["", "Очікується особистий звіт:", *awaiting])
    lines.extend(["", "✅ Закрили зміну сьогодні:"])
    if completed_error:
        lines.append("— Не вдалося отримати дані про завершені зміни.")
    elif completed_shifts:
        for row in completed_shifts:
            name = str(get_record_value(row, {"працівник"}) or "Працівник").strip()
            start = shift_clock_text(get_record_value(row, {"початок зміни"}))
            end = shift_clock_text(get_record_value(row, {"кінець зміни"}))
            breaks = str(get_record_value(row, {"перерви"}) or "-").strip()
            duration = str(
                get_record_value(row, {"загальна тривалість"}) or "-"
            ).strip()
            lines.extend([
                f"• {name}",
                f"  Початок: {start} · Кінець: {end}",
                f"  Перерви: {breaks} · Тривалість зміни: {duration}",
            ])
    else:
        lines.append("— Ніхто.")

    send_with_keyboard(message, "\n".join(lines))


def event_noun(event_type):
    return "питання" if event_type == QUESTION_TEXT else "завдання"


def event_target_label(event_type):
    return "Адресат" if event_type == QUESTION_TEXT else "Виконавець"


def send_event_object_selection(message, event_type, objects, error_text=""):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for item in objects:
        markup.row(KeyboardButton(item["name"]))
    markup.row(KeyboardButton(EVENT_CANCEL_TEXT))
    prefix = f"{error_text}\n\n" if error_text else ""
    send_with_markup(
        message,
        f"{prefix}Оберіть об’єкт для {event_noun(event_type)}:",
        markup,
    )


def send_event_worker_selection(message, pending, error_text=""):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(EVENT_SELF_TEXT))
    for worker in pending["workers"]:
        markup.row(KeyboardButton(worker_button_text(worker)))
    markup.row(KeyboardButton(EVENT_CANCEL_TEXT))
    prefix = f"{error_text}\n\n" if error_text else ""
    target_word = "адресата питання" if pending["event_type"] == QUESTION_TEXT else "виконавця завдання"
    send_with_markup(
        message,
        f"{prefix}Необов’язково оберіть {target_word}. "
        f"Якщо нікого не обирати, запис буде призначено вам:",
        markup,
    )


def send_event_content_prompt(message, pending):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(EVENT_CANCEL_TEXT))
    target_worker = pending.get("target_worker")
    target_name = (target_worker or {}).get("name") or get_user_name(message)
    prompt = (
        "Напишіть питання одним повідомленням:"
        if pending["event_type"] == QUESTION_TEXT
        else "Опишіть завдання одним повідомленням:"
    )
    send_with_markup(
        message,
        f"Об’єкт: {pending['object']}\n"
        f"{event_target_label(pending['event_type'])}: {target_name}\n\n"
        f"{prompt}",
        markup,
    )


def start_event(message, event_type, *, target_worker=None, project=""):
    user = get_user(message.from_user.id, get_user_name(message))
    user["pending_event"] = None
    pending = {
        "kind": "question" if event_type == QUESTION_TEXT else "task",
        "event_type": event_type, "context": event_context(message),
        "target_worker": target_worker, "stage": "object",
    }
    if project and target_worker:
        pending.update(stage="content", object=project)
        user["pending_event"] = pending
        send_event_content_prompt(message, pending)
        return
    try:
        objects = get_active_objects(create_if_missing=event_type != TASK_TEXT)
    except Exception as error:
        print(f"Object directory loading failed: {error}")
        send_with_keyboard(message, f"Не вдалося завантажити об’єкти. {error}")
        return

    if not objects:
        send_with_keyboard(
            message,
            "У вкладці «Об’єкти» немає активних об’єктів. Додайте об’єкт і повторіть спробу.",
        )
        return

    pending["objects"] = objects
    user["pending_event"] = pending
    send_event_object_selection(message, event_type, objects)


def start_question(message):
    start_event(message, QUESTION_TEXT)


def start_task(message):
    start_event(message, TASK_TEXT)


def event_context(message):
    # Telegram may omit the General topic ID, including for keyboard replies.
    return (str(message.chat.id), str(EVENTS_THREAD_ID)) if is_events_topic(message) else message_context(message)


def start_work_task(message):
    if not (is_events_topic(message) or is_bot_topic(message) or str(message.chat.id) == str(WEATHER_CHAT_ID)):
        send_with_keyboard(message, "Створюйте задачі в робочій групі.")
        return
    actor = get_user(message.from_user.id, get_user_name(message))
    for key in ("pending_shift_start", "pending_shift_close", "pending_general_work"):
        if pending_delegate_matches_message(actor.get(key) or {}, message):
            send_with_markup(message, "Спочатку завершіть поточну дію зі зміною.", None)
            return
    delegate = actor.get("pending_delegate") or {}
    worker = None
    subject = actor
    if pending_delegate_matches_message(delegate, message):
        if delegate.get("kind") != "shift" or delegate.get("stage") != "action":
            send_with_keyboard(message, "Спочатку завершіть або скасуйте позначення за майстра.")
            return
        worker = delegate["worker"]
        subject = users.get(str(worker["telegram_user_id"]), {})
        actor["pending_delegate"] = None
    project = ""
    if subject.get("shift_started") and str(subject.get("shift_chat_id")) == str(message.chat.id):
        project = (current_work_capture(subject) or {}).get("project", "")
        worker = worker or subject.get("shift_worker")
    start_event(message, TASK_TEXT, target_worker=worker, project=project)
    if actor.get("pending_event"):
        actor["pending_event"]["expires"] = now_dt() + timedelta(minutes=10)


def event_record_button(record):
    prefix = f"#{record['row_number']} {record.get('object') or 'Без об’єкта'}: "
    content = str(record.get("question") or "Без тексту").strip()
    return (prefix + content)[:60]


def send_active_event_list(message, event_type, prefix=""):
    user = get_user(message.from_user.id, get_user_name(message))
    try:
        records = get_event_records(event_type, active_only=True)
    except Exception as error:
        print(f"Active event list loading failed: {error}")
        user["pending_event"] = None
        send_with_keyboard(message, f"Не вдалося завантажити активні записи. {error}")
        return

    if not records:
        user["pending_event"] = None
        message_text = f"Активних {event_noun(event_type)} немає."
        if prefix:
            message_text = f"{prefix}\n\n{message_text}"
        send_with_keyboard(message, message_text)
        return

    user["pending_event"] = {
        "kind": "manage",
        "context": event_context(message),
        "event_type": event_type,
        "stage": "list",
        "records": records,
    }
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for record in records[:30]:
        markup.row(KeyboardButton(event_record_button(record)))
    markup.row(KeyboardButton(EVENT_LIST_BACK_TEXT))
    message_text = f"Оберіть активне {event_noun(event_type)}:"
    if prefix:
        message_text = f"{prefix}\n\n{message_text}"
    send_with_markup(message, message_text, markup)


def send_event_record_details(message, pending, error_text=""):
    record = pending["record"]
    action_text = (
        RESOLVE_QUESTION_TEXT
        if pending["event_type"] == QUESTION_TEXT
        else COMPLETE_TASK_TEXT
    )
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(action_text))
    markup.row(KeyboardButton(EVENT_LIST_BACK_TEXT))
    prefix = f"{error_text}\n\n" if error_text else ""
    send_with_markup(
        message,
        f"{prefix}#{record['row_number']} — {pending['event_type']}\n"
        f"Об’єкт: {record.get('object') or '-'}\n"
        f"{event_target_label(pending['event_type'])}: {record.get('target') or '-'}\n"
        f"Ініціатор: {record.get('initiator') or '-'}\n"
        f"Статус: {record.get('status') or ACTIVE_EVENT_STATUS}\n\n"
        f"{record.get('question') or '-'}",
        markup,
    )


def handle_events_text(message, text):
    user = get_user(message.from_user.id, get_user_name(message))
    if text in {SHIFT_REPORT_TEXT, EVENTS_STATUS_TEXT, EVENTS_CAPTURE_TEXT, EVENTS_WEATHER_TEXT,
                ADD_TASK_TEXT, ACTIVE_QUESTIONS_TEXT, ACTIVE_TASKS_TEXT, QUESTION_TEXT, TASK_TEXT,
                EVENT_LIST_BACK_TEXT, SHIFT_GOAL_TEXT}:
        user["pending_goal"] = None

    if text == SHIFT_REPORT_TEXT:
        if (user.get("pending_event") or {}).get("context") == event_context(message):
            user["pending_event"] = None
        show_daily_shift_report(message)
        return True

    if text == ADD_TASK_TEXT:
        start_work_task(message)
        return True

    if text == SHIFT_GOAL_TEXT:
        user["pending_event"] = None
        start_shift_goal(message)
        return True

    if text == EVENTS_STATUS_TEXT:
        user["pending_event"] = None
        show_status(message)
        if foreman_context(message) and not FOREMAN_EVENTS_MENU:
            foreman_menu(user)
        return True

    if text == EVENTS_CAPTURE_TEXT:
        user["pending_event"] = None
        choose_capture(message)
        return True

    if text == EVENTS_WEATHER_TEXT:
        user["pending_event"] = None
        show_remaining_weather_forecast(message)
        return True

    if text == ACTIVE_QUESTIONS_TEXT:
        send_active_event_list(message, QUESTION_TEXT)
        return True

    if text == ACTIVE_TASKS_TEXT:
        send_active_event_list(message, TASK_TEXT)
        return True

    if text == QUESTION_TEXT:
        start_question(message)
        return True

    if text == TASK_TEXT:
        start_task(message)
        return True

    if text == EVENT_LIST_BACK_TEXT:
        user["pending_event"] = None
        send_with_keyboard(message, "Меню подій.")
        return True

    return handle_event_reply(message, text, user)


def handle_event_reply(message, text, user):
    pending = user.get("pending_event")
    if not pending or pending["context"] != event_context(message):
        return False
    if pending["stage"] == "saving":
        return True
    if pending.get("expires") and now_dt() >= pending["expires"]:
        user["pending_event"] = None
        return False
    if text == EVENT_CANCEL_TEXT:
        user["pending_event"] = None
        send_with_keyboard(message, "Створення запису скасовано.")
        return True

    if pending.get("kind") == "manage" and pending.get("stage") == "list":
        selected = next(
            (
                record
                for record in pending["records"][:30]
                if event_record_button(record) == text
            ),
            None,
        )
        if not selected:
            send_active_event_list(
                message,
                pending["event_type"],
                "Запис не знайдено. Оберіть його кнопкою.",
            )
            return True
        pending["record"] = selected
        pending["stage"] = "details"
        send_event_record_details(message, pending)
        return True

    if pending.get("kind") == "manage" and pending.get("stage") == "details":
        expected_action = (
            RESOLVE_QUESTION_TEXT
            if pending["event_type"] == QUESTION_TEXT
            else COMPLETE_TASK_TEXT
        )
        if text != expected_action:
            send_event_record_details(message, pending, "Оберіть дію кнопкою.")
            return True
        try:
            new_status = set_event_final_status(
                pending["record"]["row_number"],
                pending["event_type"],
            )
        except Exception as error:
            print(f"Event status update failed: {error}")
            send_event_record_details(message, pending, f"Не вдалося змінити статус. {error}")
            return True
        event_type = pending["event_type"]
        send_active_event_list(
            message,
            event_type,
            f"Статус змінено на «{new_status}».",
        )
        return True

    main_actions = {
        START_SHIFT_TEXT,
        START_BREAK_TEXT,
        STOP_BREAK_TEXT,
        END_SHIFT_TEXT,
        STATUS_TEXT,
        SELECT_CAPTURE_TEXT,
        MARK_FOR_MASTER_TEXT,
        DELEGATE_CANCEL_TEXT,
        WHO_ON_SHIFT_TEXT,
        WEATHER_FORECAST_TEXT,
        WORK_TIME_TEXT,
        SHIFT_REPORT_TEXT,
        GENERAL_WORK_BEGIN_TEXT,
        GENERAL_WORK_END_TEXT,
        SHIFT_GOAL_TEXT,
        EVENTS_STATUS_TEXT,
        EVENTS_CAPTURE_TEXT,
        EVENTS_WEATHER_TEXT,
    }
    if text in main_actions:
        user["pending_event"] = None
        return False

    if pending.get("stage") == "object":
        selected = next(
            (
                item
                for item in pending["objects"]
                if item["name"].casefold() == text.casefold()
            ),
            None,
        )
        if not selected:
            send_event_object_selection(
                message,
                pending["event_type"],
                pending["objects"],
                "Об’єкт не знайдено. Оберіть його кнопкою.",
            )
            return True

        pending["object"] = selected["name"]
        if pending.get("target_worker"):
            pending["stage"] = "content"
            send_event_content_prompt(message, pending)
            return True
        pending["stage"] = "worker"
        try:
            pending["workers"] = get_active_workers()
            error_text = "" if pending["workers"] else "Активних працівників не знайдено."
        except Exception as error:
            print(f"Worker directory loading failed: {error}")
            pending["workers"] = []
            error_text = "Не вдалося завантажити працівників."
        send_event_worker_selection(message, pending, error_text)
        return True

    if pending.get("stage") == "worker":
        if text == EVENT_SELF_TEXT:
            pending["target_worker"] = None
        else:
            selected_worker = find_worker_option(text, pending["workers"])
            if not selected_worker:
                send_event_worker_selection(
                    message,
                    pending,
                    "Працівника не знайдено. Оберіть його кнопкою або призначте запис собі.",
                )
                return True
            pending["target_worker"] = selected_worker
        pending["stage"] = "content"
        send_event_content_prompt(message, pending)
        return True

    if pending.get("stage") == "content":
        if not text:
            markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
            markup.row(KeyboardButton(EVENT_CANCEL_TEXT))
            send_with_markup(
                message,
                f"{pending['event_type']} не може бути порожнім. Введіть текст одним повідомленням:",
                markup,
            )
            return True
        pending["stage"] = "saving"
        try:
            sheet_title = append_event_to_sheet(
                message,
                pending["event_type"],
                pending["object"],
                text,
                pending.get("target_worker"),
            )
        except Exception as error:
            pending["stage"] = "content"
            print(f"Event saving failed: {error}")
            markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
            markup.row(KeyboardButton(EVENT_CANCEL_TEXT))
            send_with_markup(message, f"Не вдалося записати {event_noun(pending['event_type'])}. {error}", markup)
            return True

        object_name = pending["object"]
        event_type = pending["event_type"]
        target_name = (pending.get("target_worker") or {}).get("name") or get_user_name(message)
        user["pending_event"] = None
        send_with_keyboard(
            message,
            f"{event_type} записано у вкладку «{sheet_title}».\n"
            f"Об’єкт: {object_name}\n"
            f"{event_target_label(event_type)}: {target_name}",
        )
        return True

    user["pending_event"] = None
    return False


def worker_button_text(worker):
    return f"{worker['name']} | {worker['telegram_user_id']}"


def find_worker_option(text, workers):
    normalized = str(text or "").strip().lower()
    for worker in workers:
        if normalized in {
            worker_button_text(worker).lower(),
            str(worker["telegram_user_id"]).lower(),
            worker["name"].lower(),
        }:
            return worker
    return None


def send_worker_selection(message, kind):
    workers = get_active_workers()
    if not workers:
        send_with_keyboard(message, "У таблиці «Працівники» немає активних працівників із Telegram ID.")
        return

    user = get_user(message.from_user.id, get_user_name(message))
    chat_id, thread_id = message_context(message)
    user["pending_delegate"] = {
        "kind": kind,
        "stage": "worker",
        "workers": workers,
        "chat_id": chat_id,
        "thread_id": thread_id,
    }
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for worker in workers:
        markup.row(KeyboardButton(worker_button_text(worker)))
    markup.row(KeyboardButton(DELEGATE_CANCEL_TEXT))
    prompt = (
        "Оберіть, хто взяв матеріал:"
        if kind == "material"
        else "Оберіть майстра або працівника, за якого потрібно позначити подію:"
    )
    send_with_markup(message, prompt, markup)


def delegate_action_keyboard():
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(START_SHIFT_TEXT), KeyboardButton(END_SHIFT_TEXT))
    markup.row(KeyboardButton(START_BREAK_TEXT), KeyboardButton(STOP_BREAK_TEXT))
    markup.row(KeyboardButton(ADD_TASK_TEXT))
    markup.row(KeyboardButton(DELEGATE_CANCEL_TEXT))
    return markup


def send_material_for_worker_prompt(message, worker, error_text=""):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(DELEGATE_CANCEL_TEXT))
    prefix = f"{error_text}\n\n" if error_text else ""
    send_with_markup(
        message,
        f"{prefix}Введіть матеріал і кількість, які взяв «{worker['name']}».\n"
        "Наприклад: 5 кутиків або клей-піна 1 балон.",
        markup,
    )


def snapshot_material_context(user):
    """Freeze the capture and shift that a material write belongs to."""
    capture = current_work_capture(user)
    if not capture or not str(capture.get("name", "")).strip():
        return None
    return {
        "capture": dict(capture),
        "shift_id": str(user.get("shift_id") or ""),
    }


def send_material_capture_required(message, worker=None):
    if worker:
        text = (
            f"У працівника «{worker['name']}» не обрано захватку. "
            "Спочатку працівник має обрати її в меню «Події»."
        )
    else:
        text = (
            "Спочатку оберіть захватку в меню «Події». "
            "Без захватки операцію з матеріалом не записано."
        )
    send_with_keyboard(message, text)


def material_log_context_values(capture, shift_id):
    return [
        str(capture.get("capture_id", "")),
        str(capture.get("project", "")),
        str(shift_id or ""),
    ]


def start_material_issue(message, error_text="", operation="Видача"):
    user = get_user(message.from_user.id, get_user_name(message))
    context = snapshot_material_context(user)
    if not context:
        user["pending_material"] = None
        send_material_capture_required(message)
        return

    send_material_issue_input_prompt(
        message,
        context["capture"],
        error_text,
        operation=operation,
        shift_id=context["shift_id"],
    )


def send_material_issue_input_prompt(
    message,
    capture,
    error_text="",
    operation="Видача",
    shift_id=None,
):
    user = get_user(message.from_user.id, get_user_name(message))
    if shift_id is None:
        shift_id = str(user.get("shift_id") or "")
    user["pending_material"] = {
        "kind": "issue_input",
        "capture": dict(capture),
        "shift_id": str(shift_id or ""),
        "operation": operation,
    }
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(MATERIAL_CANCEL_TEXT))
    prefix = f"{error_text}\n\n" if error_text else ""
    input_question = (
        "Який матеріал замовляємо та яка кількість?"
        if operation == "Замовлення"
        else "Який матеріал беремо та яка кількість?"
    )
    send_with_markup(
        message,
        f"{prefix}Захватка: {capture['name']}\n\n"
        f"{input_question}",
        markup,
    )


@serialize_shift_transition
def choose_capture(message):
    user = get_user(message.from_user.id, get_user_name(message))
    if user.get("assistance") and user.get("shift_chat_id") == message.chat.id:
        user["pending_capture_switch"] = None
        send_assist_return(message, user)
        return
    captures = get_active_captures()
    if not captures:
        send_with_keyboard(message, "Немає активних захваток у таблиці «Well Place 2».")
        return

    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for capture in captures:
        markup.row(KeyboardButton(capture["name"]))
    markup.row(KeyboardButton("Скасувати вибір"))

    options = {"reply_markup": markup}
    thread_id = getattr(message, "message_thread_id", None)
    if thread_id is not None:
        options["message_thread_id"] = thread_id
    pending_start = user.get("pending_shift_start")
    if pending_start and pending_delegate_matches_message(pending_start, message):
        user["pending_shift_start"] = None
    user["pending_capture_switch"] = None
    prompt = "Оберіть захватку для наступної зміни:"
    if (user.get("pending_goal") or {}).get("stage") == "waiting_capture":
        prompt = "Оберіть захватку для цілі зміни:"
    elif user.get("shift_started") and user.get("shift_capture"):
        prompt = f"Зараз: {current_work_capture(user)['name']}\nОберіть захватку:"
    bot.send_message(message.chat.id, prompt, **options)


def remember_capture(message, user, capture):
    try:
        persist_selected_capture(message.from_user.id, capture)
    except Exception as error:
        print(f"Selected capture saving failed: {type(error).__name__}")
        send_with_keyboard(message, "Не вдалося зберегти захватку за працівником. Спробуйте ще раз.")
        return False
    user["selected_capture"] = dict(capture)
    user["selected_capture_loaded"] = True
    return True


@serialize_shift_transition
def select_capture(message, capture_name):
    user = get_user(message.from_user.id, get_user_name(message))
    for capture in get_active_captures():
        if capture["name"] == capture_name:
            user["pending_capture_switch"] = None
            if user.get("shift_started") and user.get("shift_capture"):
                if str(user.get("shift_chat_id")) != str(message.chat.id):
                    send_with_keyboard(message, "Оберіть захватку в групі, де відкрито зміну.")
                elif user["shift_capture"]["name"] == capture_name:
                    send_with_keyboard(message, f"Цю захватку вже обрано: {capture_name}. Час не змінено.")
                else:
                    capture_switch_prompt(message, user, capture)
                return True
            if not remember_capture(message, user, capture):
                return True
            pending_goal = user.get("pending_goal") or {}
            if pending_goal.get("stage") == "waiting_capture" and user.get("shift_started"):
                if not user.get("shift_capture"):
                    user["shift_capture"] = dict(capture)
                start_shift_goal(message)
                return True
            send_with_keyboard(message, f"Обрано захватку: {capture['name']}\nОбʼєкт: {capture['project']}")
            return True
    return False


def capture_switch_problem(user, target):
    if user.get("auto_close_in_progress") or pending_close_for_shift(user["shift_id"])[1]:
        return "Спочатку завершіть або скасуйте закриття зміни."
    if user.get("break_active"):
        return "Спочатку завершіть перерву."
    if user.get("foreman_started_at"):
        return "Спочатку натисніть «БРИГАДИР-»."
    if user.get("general_work_started_at"):
        return "Спочатку завершіть загальні роботи."
    if len(user.get("capture_switches", ())) >= 127:
        return "Досягнуто ліміту переходів у цій зміні."
    if len(target["name"]) > 240 or len(user["shift_capture"]["name"]) > 240:
        return "Назва захватки задовга для розподілу часу."
    if target["project"] != user["shift_capture"].get("project"):
        return "На інший об’єкт можна перейти з наступної зміни."
    if is_general_work_capture(target):
        return "У гілці «Загальні роботи» натисніть «Почати загальні роботи»."
    return ""


def help_home(message, user):
    if (not TEAM_ACTIONS_ENABLED or message.chat.id != WEATHER_CHAT_ID
            or user.get("shift_chat_id") != WEATHER_CHAT_ID or getattr(message, "sender_chat", None)
            or is_general_work_capture(user.get("shift_capture")) or user.get("assistance")):
        return None
    worker = user.get("shift_worker") or {}
    name = team_menu.canonical(worker.get("name"))
    if not name or str(worker.get("telegram_user_id")) != str(message.from_user.id):
        return None
    day = now_dt().date()
    try:
        return team_menu.assignments_on(team_menu.weekly_changes(day), day.isoformat())[0][name]
    except Exception as error:
        print(f"Assistance roster unavailable: {type(error).__name__}")
        return None


def send_assist_return(message, user):
    active = user["assistance"]
    key = "ar:" + active["nonce"] + ":"
    rows = [[("Повернутися зараз", key + "now"), ("Вказати час", key + "manual")]]
    text = (f"Допомога команді {active['team']} з {active['since']:%H:%M}\n"
            f"Зараз: {user['shift_capture']['name']}\nПовернення: {active['origin']['name']}")
    send_with_markup(message, text, goal_inline_markup(rows))


@bot.callback_query_handler(func=lambda call: str(getattr(call, "data", "")).startswith("ar:"))
@serialize_shift_transition
def assist_return_callback(call):
    prompt = getattr(call, "message", None)
    user = users.get(str(call.from_user.id), {})
    active = user.get("assistance")
    if (not TEAM_ACTIONS_ENABLED or not active or not prompt
            or prompt.chat.id != WEATHER_CHAT_ID or prompt.chat.id != user.get("shift_chat_id")
            or call.data not in ("ar:" + active["nonce"] + ":now", "ar:" + active["nonce"] + ":manual")):
        bot.answer_callback_query(call.id, "Допомогу вже завершено або це не ваша зміна.", show_alert=True)
        return
    bot.answer_callback_query(call.id)
    message = SimpleNamespace(chat=prompt.chat, from_user=call.from_user, message_id=prompt.message_id,
                              message_thread_id=getattr(prompt, "message_thread_id", None))
    if call.data.endswith(":manual"):
        capture_switch_prompt(message, user, active["origin"], manual=True)
    else:
        apply_capture_switch(message, user, active["origin"], now_dt())
    if not user.get("assistance"):
        dismiss_switch_buttons(message, user, {"prompt_id": prompt.message_id})


def capture_switch_prompt(message, user, target, *, manual=False, error="", help_team=""):
    problem = capture_switch_problem(user, target)
    home = None
    text = f"{user['shift_capture']['name']} → {target['name']}\n"
    rows = []
    if problem:
        text += problem
    elif manual:
        if help_team:
            text += f"Допомога команді {help_team}\n"
        text += (error + "\n" if error else "") + "Вкажіть час переходу за Києвом, наприклад 10:20."
    else:
        text += "Коли перейти?"
        rows.append([("Перейти зараз", "cs:now"), ("Вказати час", "cs:manual")])
        home = help_home(message, user)
        if home:
            text += "\nАбо оберіть, якій команді допомогти:"
            for row in team_menu.help_rows({home}, target, now_dt().date().isoformat()):
                rows.append([(label, "cs:" + code) for label, code in row])
    rows.append([("На наступну зміну", "cs:next"), ("Скасувати", "cs:cancel")])
    sent = send_with_markup(message, text, goal_inline_markup(rows))
    user["pending_capture_switch"] = dict(
        context=event_context(message), shift_id=user["shift_id"], prompt_id=sent.message_id,
        target=dict(target), manual=manual and not problem, expires=now_dt() + GOAL_INPUT_TIMEOUT,
        help_team=help_team, home=home,
    )


def pending_capture_switch(message, user):
    pending = user.get("pending_capture_switch")
    if (pending and user.get("shift_started") and pending["shift_id"] == user.get("shift_id")
            and pending["context"] == event_context(message) and now_dt() < pending["expires"]):
        return pending
    return None


def apply_capture_switch(message, user, target, when, *, help_team=""):
    if when is not None:
        problem = capture_switch_problem(user, target)
        if problem:
            user["pending_capture_switch"] = None
            send_with_keyboard(message, problem)
            return
        start = user["shift_start_time"]
        changes = user.get("capture_switches", [])
        excluded = (user.get("dashboard_breaks", []) + user.get("general_work_intervals", [])
                    + user.get("foreman_intervals", []))
        if when < (user.get("capture_since") or start) or when > now_dt() or (changes and when <= changes[-1][0]):
            problem = "Час має бути в межах зміни й пізніше попереднього переходу."
        elif any(a <= when < b for a, b in excluded):
            problem = "На цей час припадає перерва, загальна або бригадирська робота."
        if problem:
            capture_switch_prompt(message, user, target, manual=True, error=problem, help_team=help_team)
            return
    if help_team:
        home = help_home(message, user)
        if (not home or help_team == home or help_team not in team_menu.teams_on(now_dt().date().isoformat()) or when is None
                or len(user.get("capture_switches", ())) >= 126):
            user["pending_capture_switch"] = None
            send_with_keyboard(message, "Не вдалося підтвердити іншу команду. Захватку не змінено.")
            return
    try:
        available = target in get_active_captures()
    except Exception as error:
        print(f"Capture check failed: {type(error).__name__}")
        send_with_keyboard(message, "Не вдалося перевірити захватку. Спробуйте ще раз.")
        return
    if not available:
        user["pending_capture_switch"] = None
        send_with_keyboard(message, "Захватка вже недоступна. Оберіть іншу.")
        return
    returning = user.get("assistance") and target == user["assistance"]["origin"] and when is not None
    if not help_team and not returning and not remember_capture(message, user, target):
        return
    user["pending_capture_switch"] = None
    previous = user["shift_capture"]
    if when is None:
        send_with_keyboard(message, f"Наступна зміна: {target['name']}.\nЗараз: {current_work_capture(user)['name']}.")
        return
    switch_active_capture(user, target, when, help_team=help_team)
    if returning:
        user["selected_capture"] = dict(target)
    if help_team:
        send_assist_return(message, user)
        return
    send_with_keyboard(message, f"{user['shift_worker']['name']} · {previous['name']} → {target['name']}\n"
                                f"Перехід о {when:%H:%M}. Зміна триває з {start:%H:%M}.")


def switch_active_capture(user, target, when, *, help_team=""):
    previous = user["shift_capture"]
    start = user["shift_start_time"]
    if is_general_work_capture(previous):
        # An entire general shift has no explicit windows until the first handover.
        cursor = start
        for a, b in work_windows(user, "foreman", when):
            if cursor < a:
                user.setdefault("general_work_intervals", []).append((cursor, a))
            cursor = b
        if cursor < when:
            user.setdefault("general_work_intervals", []).append((cursor, when))
    else:
        user.setdefault("capture_switches", []).append((when, previous["name"]))
    user["assistance"] = None
    if help_team:
        user["assistance"] = dict(team=help_team, origin=dict(previous), since=when, nonce=uuid4().hex[:16])
        user.setdefault("assist_by_span", {})[len(user["capture_switches"])] = help_team
    user.update(shift_capture=dict(target), pending_goal=None, pending_general_work=None,
                pending_foreman=None, capture_since=when)
    work_time_feed.record(user, user["shift_worker"])


@bot.callback_query_handler(func=lambda call: str(getattr(call, "data", "")).startswith("cs:"))
@serialize_shift_transition
def capture_switch_callback(call):
    prompt = getattr(call, "message", None)
    user = users.get(str(call.from_user.id), {})
    pending = pending_capture_switch(prompt, user) if prompt else None
    if not pending or pending["prompt_id"] != prompt.message_id:
        bot.answer_callback_query(call.id, "Це не ваш запит або він уже закритий.", show_alert=True)
        return
    bot.answer_callback_query(call.id)
    message = SimpleNamespace(chat=prompt.chat, from_user=call.from_user, message_id=prompt.message_id,
                              message_thread_id=getattr(prompt, "message_thread_id", None))
    if call.data == "cs:cancel":
        user["pending_capture_switch"] = None
        send_with_keyboard(message, "Захватку не змінено.")
    elif call.data == "cs:manual":
        capture_switch_prompt(message, user, pending["target"], manual=True, help_team=pending.get("help_team", ""))
    elif pending.get("home") and re.fullmatch(r"cs:(help|later)[0-2]", call.data):
        team = tuple(team_menu.TEAMS)[int(call.data[-1])]
        if team not in team_menu.teams_on(now_dt().date().isoformat()):
            user["pending_capture_switch"] = None
            send_with_keyboard(message, "Ця команда вже неактивна. Оберіть захватку повторно.")
        elif call.data.startswith("cs:later"):
            capture_switch_prompt(message, user, pending["target"], manual=True, help_team=team)
        else:
            apply_capture_switch(message, user, pending["target"], now_dt(), help_team=team)
    elif call.data in ("cs:now", "cs:next"):
        apply_capture_switch(message, user, pending["target"], now_dt() if call.data == "cs:now" else None)
    dismiss_switch_buttons(message, user, pending)


def dismiss_switch_buttons(message, user, pending):
    if user.get("pending_capture_switch") is not pending:
        try:
            bot.edit_message_reply_markup(chat_id=message.chat.id, message_id=pending["prompt_id"], reply_markup=None)
        except Exception:
            pass  # The old prompt ID is already invalid.


@serialize_shift_transition
def handle_capture_switch_time(message, text):
    user = users.get(str(message.from_user.id), {})
    pending = pending_capture_switch(message, user)
    if not pending or not pending["manual"]:
        return False
    reply = getattr(getattr(message, "reply_to_message", None), "message_id", None)
    if reply not in (None, pending["prompt_id"], getattr(message, "message_thread_id", None)):
        return False
    if reply != pending["prompt_id"] and not re.fullmatch(r"\d{1,2}:\d{2}", text):
        return False
    try:
        when = parse_operation_datetime(text)
    except ValueError:
        capture_switch_prompt(message, user, pending["target"], manual=True, error="Не вдалося прочитати час.",
                              help_team=pending.get("help_team", ""))
    else:
        apply_capture_switch(message, user, pending["target"], when, help_team=pending.get("help_team", ""))
    dismiss_switch_buttons(message, user, pending)
    return True


def normalize_material_text(value):
    value = str(value or "").lower().replace("ʼ", "'")
    value = value.replace("-", " ")
    value = re.sub(r"[^\w\s]", " ", value, flags=re.UNICODE)
    return " ".join(value.split())


def material_aliases(row):
    aliases = str(row.get("Синоніми", "") or "")
    aliases = aliases.replace("Синоніми:", "").replace("синоніми:", "")
    return [normalize_material_text(alias) for alias in aliases.split(",") if alias.strip()]


def get_material_catalog():
    spreadsheet = get_sheet()
    worksheet = spreadsheet.worksheet("Довідник матеріалів")
    return [row for row in worksheet.get_all_records() if row.get("Матеріал")]


def extract_material_quantity(text):
    numeric_match = re.search(r"(\d+(?:[.,]\d+)?)", text)
    if numeric_match:
        return float(numeric_match.group(1).replace(",", "."))

    word_numbers = {
        "один": 1, "одна": 1, "одне": 1, "два": 2, "дві": 2,
        "одну": 1,
        "три": 3, "чотири": 4, "пять": 5, "п'ять": 5,
        "пятьох": 5, "шість": 6, "сім": 7, "вісім": 8,
        "девять": 9, "дев'ять": 9, "десять": 10,
    }
    normalized = normalize_material_text(text)
    for word, number in word_numbers.items():
        if word in normalized.split():
            return float(number)
    return None


def material_match_score(text, row):
    normalized = normalize_material_text(text)
    material_name = normalize_material_text(row.get("Матеріал", ""))
    aliases = material_aliases(row)

    if material_name and material_name in normalized:
        return 1.0
    if any(alias and alias in normalized for alias in aliases):
        return 0.95

    query_tokens = set(normalized.split())
    name_tokens = set(material_name.split())
    alias_tokens = set(" ".join(aliases).split())
    meaningful_tokens = query_tokens - {
        "взяв", "взяла", "взяли", "видати", "видай", "видав", "мені",
        "будь", "ласка", "штук", "шт", "штуки", "балон", "балони",
        "один", "одна", "два", "дві", "три", "чотири", "пять", "п'ять",
    }
    material_tokens = name_tokens | alias_tokens
    overlap = meaningful_tokens & material_tokens
    stem_overlap = {
        query_token
        for query_token in meaningful_tokens
        for material_token in material_tokens
        if len(query_token) >= 4 and len(material_token) >= 4
        and query_token[:3] == material_token[:3]
    }
    if not overlap and not stem_overlap:
        return 0.0
    token_score = len(overlap | stem_overlap) / max(1, len(meaningful_tokens))
    similarity = SequenceMatcher(None, normalized, material_name).ratio()
    return max(token_score, similarity * 0.5)


def column_letter(column):
    result = ""
    while column:
        column, remainder = divmod(column - 1, 26)
        result = chr(65 + remainder) + result
    return result


def parse_sheet_number(value):
    try:
        return float(str(value or "0").replace(" ", "").replace(",", "."))
    except ValueError:
        return 0.0


def is_cubic_unit(value):
    normalized = normalize_material_text(str(value or "").replace("³", "3"))
    compact = re.sub(r"[\s._-]+", "", normalized)
    return any(marker in compact for marker in ("м3", "мкуб", "куб"))


def insulation_thickness_mm(material):
    source = " ".join([
        str(material.get("Матеріал", "")),
        str(material.get("Синоніми", "")),
    ]).lower().replace(",", ".")
    matches = re.findall(r"(?<!\d)(\d+(?:\.\d+)?)\s*(мм|см)(?!\w)", source)
    for raw_value, unit in matches:
        value = float(raw_value)
        thickness = value * 10 if unit == "см" else value
        if 5 <= thickness <= 500:
            return thickness
    return None


def convert_invoice_quantity(material, quantity, source_unit):
    material_name = str(material.get("Матеріал", ""))
    is_insulation = normalize_material_text(material.get("Група", "")) == "утеплювачі"
    if not is_insulation or not (is_cubic_unit(source_unit) or is_cubic_unit(material_name)):
        return {
            "quantity": quantity,
            "unit": material.get("Од. виміру / примітка", "") or source_unit,
            "source_quantity": quantity,
            "source_unit": source_unit,
            "thickness_mm": None,
        }

    thickness_mm = insulation_thickness_mm(material)
    if not thickness_mm:
        return None

    return {
        "quantity": round(quantity * 1000 / thickness_mm, 3),
        "unit": "м.кв.",
        "source_quantity": quantity,
        "source_unit": source_unit or "м.куб.",
        "thickness_mm": thickness_mm,
    }


def append_unique_text(existing, value):
    entries = [part.strip() for part in str(existing or "").split(",") if part.strip()]
    if value and value not in entries:
        entries.append(value)
    return ", ".join(entries)


def date_matches(value, timestamp):
    value = str(value or "").strip()
    return value in {
        timestamp.strftime("%d.%m.%Y"),
        timestamp.strftime("%d.%m.%y"),
    }


def legacy_material_score(material, legacy_name):
    legacy = normalize_material_text(legacy_name)
    variants = [normalize_material_text(material.get("Матеріал", ""))]
    variants.extend(material_aliases(material))
    best_score = 0.0
    for variant in variants:
        if not variant or not legacy:
            continue
        if variant in legacy or legacy in variant:
            return 1.0
        variant_tokens = set(variant.split())
        legacy_tokens = set(legacy.split())
        overlap = variant_tokens & legacy_tokens
        if overlap:
            best_score = max(best_score, len(overlap) / max(1, len(variant_tokens)))
        best_score = max(best_score, SequenceMatcher(None, variant, legacy).ratio() * 0.6)
    return best_score


def get_daily_material_column(worksheet, material, operation):
    headers = worksheet.row_values(2)
    material_names = worksheet.row_values(3)
    best_match = (0.0, None)
    for index, legacy_name in enumerate(material_names, start=1):
        if not legacy_name:
            continue
        score = legacy_material_score(material, legacy_name)
        if score > best_match[0]:
            best_match = (score, index)

    if best_match[0] < 0.5 or best_match[1] is None:
        raise ValueError(f"Не знайшов колонку для матеріалу «{material['Матеріал']}» у «Рух матеріалів»")

    start_column = best_match[1]
    next_material = len(headers) + 1
    for index in range(start_column + 1, len(material_names) + 1):
        if material_names[index - 1]:
            next_material = index
            break

    target_header = DAILY_MOVEMENT_COLUMNS[operation]
    for index in range(start_column, next_material):
        if str(headers[index - 1]).strip() == target_header:
            return index

    raise ValueError(
        f"Для «{material['Матеріал']}» немає поля «{target_header}» у «Рух матеріалів»"
    )


def get_book_material_balance(worksheet, material):
    """Read the calculated on-book balance shown above a material's three columns."""
    received_column = get_daily_material_column(worksheet, material, "Надходження")
    return parse_sheet_number(worksheet.acell(f"{column_letter(received_column)}4").value)


def extend_movement_totals(worksheet, total_row, previous_last_data_row, new_last_data_row):
    formulas = worksheet.row_values(total_row, value_render_option="FORMULA")
    updates = []
    old_end = f":{previous_last_data_row})"
    new_end = f":{new_last_data_row})"
    for column, formula in enumerate(formulas, start=1):
        formula = str(formula or "")
        if formula.startswith("=SUM(") and formula.endswith(old_end):
            updates.append({
                "range": f"{column_letter(column)}{total_row}",
                "values": [[formula[:-len(old_end)] + new_end]],
            })
    if updates:
        worksheet.batch_update(updates, value_input_option="USER_ENTERED")


def get_daily_movement_row(worksheet, timestamp):
    """Return the visible daily row immediately after the existing records."""
    # Only the identity columns define the end of the journal. Material cells
    # contain helper formulas, so they must not influence the destination row.
    data_limit = 200
    rows = worksheet.get("A1:D200")
    details = [
        (index, row[:4])
        for index, row in enumerate(rows[4:data_limit], start=5)
    ]

    def row_has_data(row):
        return any(str(value or "").strip() for value in row)

    def is_bot_row(row):
        return any("RAHUY Bot" in str(value or "") for value in row[1:4])

    human_rows = [index for index, row in details if row_has_data(row) and not is_bot_row(row)]
    last_used = max(human_rows, default=4)
    detail_rows = dict(details)
    while last_used + 1 <= data_limit:
        next_row = detail_rows.get(last_used + 1, [])
        if row_has_data(next_row) and is_bot_row(next_row):
            last_used += 1
        else:
            break

    for index in range(5, last_used + 1):
        row = detail_rows.get(index, [])
        if row and date_matches(row[0], timestamp):
            return index

    return last_used + 1


def sync_daily_material_movement(
    spreadsheet,
    message,
    material,
    operation,
    quantity,
    worker,
    timestamp,
    source_name="",
    movement_label="",
):
    worksheet = spreadsheet.worksheet(DAILY_MATERIAL_SHEET)
    pending_updates = []
    row_number = get_daily_movement_row(worksheet, timestamp)
    if not worksheet.acell(f"A{row_number}").value:
        pending_updates.append({
            "range": f"'{DAILY_MATERIAL_SHEET}'!A{row_number}",
            "values": [[timestamp.strftime("%d.%m.%Y")]],
        })

    details = worksheet.get(f"B{row_number}:D{row_number}")
    details = details[0] if details else ["", "", ""]
    details += [""] * (3 - len(details))
    worker_name = worker.get("name") or get_user_name(message)
    if operation == "Видача":
        actor_worker = get_worker(message.from_user.id) or {}
        actor_id = str(actor_worker.get("telegram_user_id") or message.from_user.id)
        target_id = str(worker.get("telegram_user_id") or message.from_user.id)
        issued_by = "RAHUY"
        if actor_id != target_id:
            issued_by = actor_worker.get("name") or get_user_name(message)
        details[0] = append_unique_text(details[0], movement_label or "Видача через RAHUY Bot")
        details[1] = append_unique_text(details[1], issued_by)
        details[2] = append_unique_text(details[2], worker_name)
    elif operation == "Повернення":
        details[0] = append_unique_text(details[0], "Повернення через RAHUY Bot")
        details[1] = append_unique_text(details[1], worker_name)
        details[2] = append_unique_text(details[2], "RAHUY / склад")
    elif operation == "Дефект":
        details[0] = append_unique_text(details[0], "Дефектний акт через RAHUY Bot")
        details[1] = append_unique_text(details[1], worker_name)
        details[2] = append_unique_text(details[2], "RAHUY / склад (дефект)")
    else:
        side_label = movement_label or (
            "Надходження за накладною" if operation == "Надходження" else "Замовлення через RAHUY Bot"
        )
        details[0] = append_unique_text(details[0], side_label)
        details[1] = append_unique_text(
            details[1], source_name or ("Постачальник" if operation == "Надходження" else worker_name),
        )
        details[2] = append_unique_text(details[2], worker_name)
    column = get_daily_material_column(worksheet, material, operation)
    cell = f"{column_letter(column)}{row_number}"
    current_value = worksheet.acell(cell).value
    pending_updates.extend([
        {
            "range": f"'{DAILY_MATERIAL_SHEET}'!B{row_number}:D{row_number}",
            "values": [details],
        },
        {
            "range": f"'{DAILY_MATERIAL_SHEET}'!{cell}",
            "values": [[parse_sheet_number(current_value) + quantity]],
        },
    ])
    spreadsheet.values_batch_update({
        "valueInputOption": "USER_ENTERED",
        "data": pending_updates,
    })
    return row_number


def find_material_candidates(text):
    candidates = []
    for row in get_material_catalog():
        score = material_match_score(text, row)
        if score >= 0.35:
            candidates.append((score, row))

    candidates.sort(key=lambda item: item[0], reverse=True)
    normalized = normalize_material_text(text)
    exact_candidates = [
        row
        for _, row in candidates
        if normalized == normalize_material_text(row.get("Матеріал", ""))
        or normalized in material_aliases(row)
    ]
    if exact_candidates:
        return exact_candidates[:3]
    return [row for _, row in candidates[:3]]


def response_output_text(response):
    """Return text from a raw Responses API payload (not the SDK convenience property)."""
    direct_text = str(response.get("output_text") or "").strip()
    if direct_text:
        return direct_text
    for output in response.get("output", []):
        for content in output.get("content", []):
            if content.get("type") == "output_text" and content.get("text"):
                return str(content["text"])
    raise ValueError("Відповідь OpenAI не містить тексту")


def interpret_material_with_ai(text, catalog):
    """Turns a colloquial material request into a safe, structured suggestion.

    The result is only a suggestion. The Telegram confirmation step still decides
    whether anything is written to the spreadsheet.
    """
    if not OPENAI_API_KEY or not catalog:
        return None

    materials = [
        {
            "name": str(row.get("Матеріал", "")),
            "aliases": str(row.get("Синоніми", "")),
            "unit": str(row.get("Од. виміру / примітка", "")),
        }
        for row in catalog
        if row.get("Матеріал")
    ]
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "quantity": {"type": ["number", "null"]},
            "material": {"type": ["string", "null"]},
            "confidence": {"type": "number"},
        },
        "required": ["quantity", "material", "confidence"],
    }
    instructions = (
        "Ти розпізнаєш короткі українські повідомлення працівників про матеріали та кількість. "
        "Обери material тільки як точну назву з каталогу. Використовуй синоніми лише для зіставлення. "
        "Не визначай тип операції. Не вигадуй матеріал або кількість. Якщо даних недостатньо, поверни null. "
        "Це лише пропозиція для подальшого підтвердження працівником."
    )
    payload = {
        "model": OPENAI_MODEL,
        "instructions": instructions,
        "input": json.dumps({"message": text, "catalog": materials}, ensure_ascii=False),
        "text": {"format": {"type": "json_schema", "name": "material_operation", "strict": True, "schema": schema}},
    }
    request = urllib.request.Request(
        "https://api.openai.com/v1/responses",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {OPENAI_API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8"))
        output_text = response_output_text(result)
        parsed = json.loads(output_text)
    except (urllib.error.URLError, urllib.error.HTTPError, ValueError, json.JSONDecodeError):
        return None

    material_name = parsed.get("material")
    selected = next((row for row in catalog if row.get("Матеріал") == material_name), None)
    if not selected or float(parsed.get("confidence", 0) or 0) < 0.65:
        return None

    quantity = parsed.get("quantity")
    try:
        quantity = float(quantity) if quantity is not None else None
    except (TypeError, ValueError):
        quantity = None
    if quantity is None or quantity <= 0:
        return None

    return {"quantity": quantity, "selected": selected}


def interpret_invoice_photo_with_ai(image_bytes, catalog):
    """Extract a delivery invoice into only catalog-backed material arrivals."""
    if not OPENAI_API_KEY or not catalog:
        return None

    materials = [
        {
            "name": str(row.get("Матеріал", "")),
            "aliases": str(row.get("Синоніми", "")),
            "unit": str(row.get("Од. виміру / примітка", "")),
        }
        for row in catalog
        if row.get("Матеріал")
    ]
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "supplier": {"type": ["string", "null"]},
            "invoice_number": {"type": ["string", "null"]},
            "invoice_date": {"type": ["string", "null"]},
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "material": {"type": ["string", "null"]},
                        "raw_name": {"type": "string"},
                        "quantity": {"type": ["number", "null"]},
                        "unit": {"type": ["string", "null"]},
                        "confidence": {"type": "number"},
                    },
                    "required": ["material", "raw_name", "quantity", "unit", "confidence"],
                },
            },
        },
        "required": ["supplier", "invoice_number", "invoice_date", "items"],
    }
    instructions = (
        "Розпізнай українську накладну з фото. Витягни постачальника, номер, дату та всі позиції. "
        "Для кожної позиції поверни одиницю саме з накладної, зокрема м³ для утеплювача в кубах. "
        "Для material використовуй лише точну назву з каталогу; зіставляй за назвою, одиницею й синонімами. "
        "Якщо відповідника немає або кількість нечитабельна, поверни material або quantity як null. "
        "Не вигадуй дані. Результат є лише чернеткою, яку людина підтвердить окремо."
    )
    image_data = base64.b64encode(image_bytes).decode("ascii")
    payload = {
        "model": OPENAI_MODEL,
        "instructions": instructions,
        "input": [{
            "role": "user",
            "content": [
                {"type": "input_text", "text": json.dumps({"catalog": materials}, ensure_ascii=False)},
                {"type": "input_image", "image_url": f"data:image/jpeg;base64,{image_data}", "detail": "high"},
            ],
        }],
        "text": {"format": {"type": "json_schema", "name": "invoice_delivery", "strict": True, "schema": schema}},
    }
    request = urllib.request.Request(
        "https://api.openai.com/v1/responses",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {OPENAI_API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
        parsed = json.loads(response_output_text(result))
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"OpenAI API: {error.code}") from error
    except (urllib.error.URLError, ValueError, json.JSONDecodeError) as error:
        raise RuntimeError("OpenAI API не повернув структуроване розпізнавання") from error

    catalog_by_name = {str(row.get("Матеріал", "")): row for row in catalog}
    items = []
    unmatched = []
    for item in parsed.get("items", []):
        material = catalog_by_name.get(str(item.get("material") or ""))
        try:
            quantity = float(item.get("quantity"))
        except (TypeError, ValueError):
            quantity = None
        if material and quantity and quantity > 0 and float(item.get("confidence", 0) or 0) >= 0.65:
            source_unit = str(item.get("unit") or "").strip()
            converted = convert_invoice_quantity(material, quantity, source_unit)
            if converted:
                items.append({"material": material, **converted})
            else:
                unmatched.append(
                    f"{item.get('raw_name') or material['Матеріал']} (не визначено товщину утеплювача)"
                )
        else:
            unmatched.append(str(item.get("raw_name") or "невідома позиція"))

    return {
        "supplier": str(parsed.get("supplier") or "").strip(),
        "invoice_number": str(parsed.get("invoice_number") or "").strip(),
        "invoice_date": str(parsed.get("invoice_date") or "").strip(),
        "items": items,
        "unmatched": unmatched,
    }


def send_material_choice(message, text, forced_operation=None):
    user = get_user(message.from_user.id, get_user_name(message))
    current_pending = user.get("pending_material") or {}
    target_worker = user.get("material_for_worker")
    context = None
    if current_pending.get("capture"):
        context = {
            "capture": dict(current_pending["capture"]),
            "shift_id": str(current_pending.get("shift_id") or ""),
        }
    elif target_worker:
        target_user_id = str(target_worker.get("telegram_user_id") or "").strip()
        if target_user_id:
            target_user = get_user(
                target_user_id,
                target_worker.get("name") or target_user_id,
            )
            context = snapshot_material_context(target_user)
    else:
        context = snapshot_material_context(user)

    if not context:
        send_material_capture_required(message, target_worker)
        return False

    capture = context["capture"]
    shift_id = context["shift_id"]
    operation = forced_operation or current_pending.get("operation") or "Видача"
    quantity = extract_material_quantity(text)
    catalog = get_material_catalog()
    candidates = []
    if quantity is not None and quantity > 0:
        candidates = find_material_candidates(text)

    ai_result = None
    if not candidates or len(candidates) > 1 or quantity is None:
        ai_result = interpret_material_with_ai(text, catalog)
        if ai_result:
            quantity = ai_result["quantity"]
            candidates = [ai_result["selected"]]

    if quantity is None or quantity <= 0:
        error_text = "Не бачу кількості."
        if target_worker:
            send_material_for_worker_prompt(message, target_worker, error_text)
        elif capture:
            send_material_issue_input_prompt(
                message,
                capture,
                error_text,
                operation=operation,
                shift_id=shift_id,
            )
        else:
            send_with_keyboard(
                message,
                f"{error_text} Напишіть, наприклад: «взяв 5 кутиків» або «клей-піна 1 балон»."
            )
        return False

    if not candidates:
        error_text = "Не знайшов матеріал у довіднику. Напишіть назву точніше."
        if target_worker:
            send_material_for_worker_prompt(message, target_worker, error_text)
        elif capture:
            send_material_issue_input_prompt(
                message,
                capture,
                error_text,
                operation=operation,
                shift_id=shift_id,
            )
        else:
            send_with_keyboard(message, error_text + " Або додамо для нього синонім.")
        return False

    user["pending_material"] = {
        "kind": "material",
        "operation": operation,
        "quantity": quantity,
        "candidates": candidates,
        "selected": None,
        "worker": target_worker,
        "capture": dict(capture),
        "shift_id": shift_id,
    }
    user["material_for_worker"] = None

    if len(candidates) == 1:
        select_material_candidate(message, candidates[0].get("Матеріал", ""))
        return True

    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for candidate in candidates:
        markup.row(KeyboardButton(str(candidate.get("Матеріал", ""))))
    markup.row(KeyboardButton(MATERIAL_CANCEL_TEXT))
    options = {"reply_markup": markup}
    thread_id = getattr(message, "message_thread_id", None)
    if thread_id is not None:
        options["message_thread_id"] = thread_id
    visible_options = "\n".join(
        f"• {candidate.get('Матеріал', '')}" for candidate in candidates
    )
    bot.send_message(
        message.chat.id,
        f"Уточніть матеріал — оберіть кнопку або надішліть точну назву:\n{visible_options}",
        **options,
    )
    return True


def select_material_candidate(message, material_name):
    user = get_user(message.from_user.id, get_user_name(message))
    pending = user.get("pending_material")
    if not pending:
        return False

    selected = next(
        (row for row in pending["candidates"] if row.get("Матеріал") == material_name),
        None,
    )
    if not selected:
        return False

    pending["selected"] = selected
    unit = selected.get("Од. виміру / примітка", "") or "од."
    worker_line = ""
    if pending.get("worker"):
        worker_line = f"\nПрацівник: {pending['worker']['name']}"
    capture_line = ""
    if pending.get("capture"):
        capture_line = f"\nЗахватка: {pending['capture']['name']}"
    if pending.get("kind") == "inventory":
        markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
        markup.row(KeyboardButton(INVENTORY_CONFIRM_TEXT), KeyboardButton(MATERIAL_CANCEL_TEXT))
        options = {"reply_markup": markup}
        thread_id = getattr(message, "message_thread_id", None)
        if thread_id is not None:
            options["message_thread_id"] = thread_id
        bot.send_message(
            message.chat.id,
            f"Інвентаризація: фактичний залишок {pending['quantity']:g} {unit}\n"
            f"Матеріал: {selected['Матеріал']}{worker_line}\n\nПідтвердити запис?",
            **options,
        )
        return True

    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(MATERIAL_CONFIRM_TEXT), KeyboardButton(MATERIAL_CANCEL_TEXT))
    options = {"reply_markup": markup}
    thread_id = getattr(message, "message_thread_id", None)
    if thread_id is not None:
        options["message_thread_id"] = thread_id
    if pending.get("worker"):
        confirmation_text = (
            f"Майстер: {pending['worker']['name']}\n"
            f"Матеріал: {selected['Матеріал']}\n"
            f"Кількість: {pending['quantity']:g} {unit}\n"
            f"Операція: {pending['operation']}{capture_line}\n\n"
            "Підтвердити запис?"
        )
    else:
        confirmation_text = (
            f"{pending['operation']}: {pending['quantity']:g} {unit}\n"
            f"Матеріал: {selected['Матеріал']}{capture_line}\n\nПідтвердити запис?"
        )
    bot.send_message(message.chat.id, confirmation_text, **options)
    return True


@serialized_material_write
def save_material_operation(message):
    user = get_user(message.from_user.id, get_user_name(message))
    pending = user.get("pending_material")
    if not pending or not pending.get("selected"):
        send_with_keyboard(message, "Немає операції матеріалу для підтвердження.")
        return

    capture = pending.get("capture")
    if not capture or not str(capture.get("name", "")).strip():
        send_material_capture_required(message, pending.get("worker"))
        return

    material = pending["selected"]
    worker = pending.get("worker") or get_worker(message.from_user.id) or {}
    shift_id = str(pending.get("shift_id") or "")
    spreadsheet = get_sheet()
    timestamp = now_dt()
    sync_daily_material_movement(
        spreadsheet,
        message,
        material,
        pending["operation"],
        pending["quantity"],
        worker,
        timestamp,
    )
    log_sheet = get_or_create_worksheet(spreadsheet, "Операції матеріалів", MATERIAL_LOG_HEADERS)
    log_sheet.append_row([
        timestamp.strftime("%d.%m.%Y"),
        pending["operation"],
        material["Матеріал"],
        pending["quantity"],
        material.get("Од. виміру / примітка", ""),
        capture.get("name", ""),
        worker.get("name") or user["full_name"],
        worker.get("role", ""),
        "",
        str(worker.get("telegram_user_id") or message.from_user.id),
        str(message.chat.id),
        format_datetime(timestamp),
        *material_log_context_values(capture, shift_id),
    ])

    user["pending_material"] = None
    capture_line = f"\nЗахватка: {capture['name']}" if capture.get("name") else ""
    send_with_keyboard(
        message,
        f"Записано: {pending['operation'].lower()} — {pending['quantity']:g} "
        f"{material.get('Од. виміру / примітка', '')}\nМатеріал: {material['Матеріал']}\n"
        f"Працівник: {worker.get('name') or user['full_name']}{capture_line}",
    )


@serialized_material_write
def save_inventory_record(message):
    user = get_user(message.from_user.id, get_user_name(message))
    pending = user.get("pending_material")
    if not pending or pending.get("kind") != "inventory" or not pending.get("selected"):
        send_with_keyboard(message, "Немає інвентаризації для підтвердження.")
        return

    capture = pending.get("capture")
    if not capture or not str(capture.get("name", "")).strip():
        send_material_capture_required(message)
        return

    material = pending["selected"]
    worker = get_worker(message.from_user.id) or {}
    shift_id = str(pending.get("shift_id") or "")
    timestamp = now_dt()
    spreadsheet = get_sheet()
    movement_sheet = spreadsheet.worksheet(DAILY_MATERIAL_SHEET)
    book_balance = get_book_material_balance(movement_sheet, material)
    actual_balance = pending["quantity"]
    adjustment = actual_balance - book_balance
    adjustment_operation = "Надходження" if adjustment > 0 else "Видача"

    if adjustment:
        sync_daily_material_movement(
            spreadsheet,
            message,
            material,
            adjustment_operation,
            abs(adjustment),
            worker,
            timestamp,
            source_name="RAHUY / інвентаризація",
            movement_label="Коригування інвентаризації",
        )

    log_sheet = get_or_create_worksheet(spreadsheet, "Операції матеріалів", MATERIAL_LOG_HEADERS)
    log_sheet.append_row([
        timestamp.strftime("%d.%m.%Y"),
        "Інвентаризація" if not adjustment else f"Інвентаризація → {adjustment_operation}",
        material["Матеріал"],
        abs(adjustment),
        material.get("Од. виміру / примітка", ""),
        capture.get("name", ""),
        worker.get("name") or user["full_name"],
        worker.get("role", ""),
        f"Облік: {book_balance:g}; фактично: {actual_balance:g}; коригування: {adjustment:+g}",
        str(message.from_user.id),
        str(message.chat.id),
        format_datetime(timestamp),
        *material_log_context_values(capture, shift_id),
    ])
    user["pending_material"] = None
    send_with_keyboard(
        message,
        f"Інвентаризацію записано: {material['Матеріал']}. "
        f"Облік {book_balance:g}, фактично {actual_balance:g}; "
        f"коригування {adjustment:+g} {material.get('Од. виміру / примітка', '')}.",
    )


def start_inventory(message, text):
    user = get_user(message.from_user.id, get_user_name(message))
    context = snapshot_material_context(user)
    if not context:
        user["pending_material"] = None
        send_material_capture_required(message)
        return
    user["pending_material"] = {
        "kind": "inventory_material",
        "candidates": [],
        "selected": None,
        "capture": context["capture"],
        "shift_id": context["shift_id"],
    }
    send_with_keyboard(message, "Вкажіть матеріал для інвентаризації, наприклад: «малярний скотч».")


def choose_inventory_material(message, text, pending):
    selected = next(
        (row for row in pending.get("candidates", []) if row.get("Матеріал") == text),
        None,
    )
    if selected:
        pending["selected"] = selected
        pending["kind"] = "inventory_quantity"
        movement_sheet = get_sheet().worksheet(DAILY_MATERIAL_SHEET)
        book_balance = get_book_material_balance(movement_sheet, selected)
        unit = selected.get("Од. виміру / примітка", "") or "од."
        send_with_keyboard(
            message,
            f"Матеріал: {selected['Матеріал']}\n"
            f"За обліком на складі: {book_balance:g} {unit}.\n"
            "Напишіть фактичну кількість.",
        )
        return True

    candidates = find_material_candidates(text)
    if not candidates:
        send_with_keyboard(message, "Не знайшов матеріал у довіднику. Напишіть назву точніше або додайте синонім.")
        return True
    pending["candidates"] = candidates
    if len(candidates) == 1:
        return choose_inventory_material(message, candidates[0].get("Матеріал", ""), pending)

    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for candidate in candidates:
        markup.row(KeyboardButton(str(candidate.get("Матеріал", ""))))
    markup.row(KeyboardButton(MATERIAL_CANCEL_TEXT))
    bot.send_message(message.chat.id, "Уточніть матеріал для інвентаризації.", reply_markup=markup)
    return True


def set_inventory_quantity(message, text, pending):
    quantity = extract_material_quantity(text)
    if quantity is None or quantity < 0:
        send_with_keyboard(message, "Не бачу кількості. Напишіть фактичний залишок числом.")
        return True
    pending["quantity"] = quantity
    pending["kind"] = "inventory"
    return select_material_candidate(message, pending["selected"].get("Матеріал", ""))


def send_defect_material_prompt(message, error_text=""):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(MATERIAL_CANCEL_TEXT))
    prefix = f"{error_text}\n\n" if error_text else ""
    send_with_markup(
        message,
        f"{prefix}Введіть дефектний матеріал і кількість.\n"
        "Наприклад: 4 кутики або клей-піна 1 балон.",
        markup,
    )


def send_defect_photo_prompt(message, pending, error_text=""):
    material = pending["selected"]
    unit = material.get("Од. виміру / примітка", "") or "од."
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(MATERIAL_CANCEL_TEXT))
    prefix = f"{error_text}\n\n" if error_text else ""
    send_with_markup(
        message,
        f"{prefix}Дефектний матеріал: {material['Матеріал']}\n"
        f"Кількість: {pending['quantity']:g} {unit}\n\n"
        "Надішліть фото дефекту. Опис причини можна додати в підписі до фото.",
        markup,
    )


def start_defect_report(message):
    user = get_user(message.from_user.id, get_user_name(message))
    context = snapshot_material_context(user)
    if not context:
        user["pending_material"] = None
        send_material_capture_required(message)
        return
    user["pending_material"] = {
        "kind": "defect_input",
        "candidates": [],
        "capture": context["capture"],
        "shift_id": context["shift_id"],
    }
    send_defect_material_prompt(message)


def select_defect_candidate(message, material_name, pending):
    selected = next(
        (row for row in pending.get("candidates", []) if row.get("Матеріал") == material_name),
        None,
    )
    if not selected:
        return False
    pending["selected"] = selected
    pending["kind"] = "defect_photo"
    send_defect_photo_prompt(message, pending)
    return True


def choose_defect_material(message, text, pending):
    if pending.get("kind") == "defect_choice":
        if select_defect_candidate(message, text, pending):
            return True

    quantity = extract_material_quantity(text)
    catalog = get_material_catalog()
    candidates = find_material_candidates(text) if quantity and quantity > 0 else []
    if not candidates or len(candidates) > 1 or quantity is None:
        ai_result = interpret_material_with_ai(text, catalog)
        if ai_result:
            quantity = ai_result["quantity"]
            candidates = [ai_result["selected"]]

    if quantity is None or quantity <= 0:
        send_defect_material_prompt(message, "Не бачу кількості.")
        return True
    if not candidates:
        send_defect_material_prompt(message, "Не знайшов матеріал у довіднику.")
        return True

    pending.update({"quantity": quantity, "candidates": candidates})
    if len(candidates) == 1:
        return select_defect_candidate(message, candidates[0].get("Матеріал", ""), pending)

    pending["kind"] = "defect_choice"
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for candidate in candidates:
        markup.row(KeyboardButton(str(candidate.get("Матеріал", ""))))
    markup.row(KeyboardButton(MATERIAL_CANCEL_TEXT))
    send_with_markup(message, "Уточніть дефектний матеріал.", markup)
    return True


def handle_defect_photo(message, pending):
    pending["photo_file_id"] = message.photo[-1].file_id
    pending["photo_message_id"] = message.message_id
    pending["description"] = str(message.caption or "").strip()
    pending["kind"] = "defect_confirm"
    material = pending["selected"]
    unit = material.get("Од. виміру / примітка", "") or "од."
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(DEFECT_CONFIRM_TEXT), KeyboardButton(MATERIAL_CANCEL_TEXT))
    description = pending["description"] or "не вказано"
    send_with_markup(
        message,
        f"Дефектний акт:\n"
        f"Матеріал: {material['Матеріал']}\n"
        f"Кількість: {pending['quantity']:g} {unit}\n"
        f"Опис: {description}\n"
        "Фото додано. Підтвердити списання дефектного матеріалу?",
        markup,
    )


@serialized_material_write
def save_defect_report(message):
    user = get_user(message.from_user.id, get_user_name(message))
    pending = user.get("pending_material")
    if not pending or pending.get("kind") != "defect_confirm":
        send_with_keyboard(message, "Немає дефектного акта для підтвердження.")
        return

    capture = pending.get("capture")
    if not capture or not str(capture.get("name", "")).strip():
        send_material_capture_required(message)
        return

    material = pending["selected"]
    quantity = pending["quantity"]
    worker = get_worker(message.from_user.id) or {}
    shift_id = str(pending.get("shift_id") or "")
    timestamp = now_dt()
    act_number = f"DEF-{timestamp:%Y%m%d-%H%M%S}-{message.from_user.id}"
    spreadsheet = get_sheet()
    sync_daily_material_movement(
        spreadsheet, message, material, "Дефект", quantity, worker, timestamp,
    )

    unit = material.get("Од. виміру / примітка", "")
    description = pending.get("description", "")
    defect_sheet = get_or_create_worksheet(spreadsheet, "Дефектні акти", DEFECT_HEADERS)
    defect_sheet.append_row([
        timestamp.strftime("%d.%m.%Y"),
        act_number,
        material["Матеріал"],
        quantity,
        unit,
        capture.get("name", ""),
        worker.get("name") or user["full_name"],
        worker.get("role", ""),
        description,
        pending.get("photo_file_id", ""),
        str(message.from_user.id),
        str(message.chat.id),
        str(pending.get("photo_message_id", "")),
        format_datetime(timestamp),
    ])
    log_sheet = get_or_create_worksheet(spreadsheet, "Операції матеріалів", MATERIAL_LOG_HEADERS)
    log_sheet.append_row([
        timestamp.strftime("%d.%m.%Y"),
        "Дефектний акт",
        material["Матеріал"],
        quantity,
        unit,
        capture.get("name", ""),
        worker.get("name") or user["full_name"],
        worker.get("role", ""),
        "; ".join(part for part in (act_number, description) if part),
        str(message.from_user.id),
        str(message.chat.id),
        format_datetime(timestamp),
        *material_log_context_values(capture, shift_id),
    ])
    user["pending_material"] = None
    send_with_keyboard(
        message,
        f"Дефектний акт {act_number} записано.\n"
        f"З придатного залишку списано: {quantity:g} {unit or 'од.'} — {material['Матеріал']}.",
    )


def start_balance_check(message):
    user = get_user(message.from_user.id, get_user_name(message))
    user["pending_material"] = {
        "kind": "balance_material",
        "candidates": [],
    }
    send_with_keyboard(message, "Напишіть назву матеріалу, залишок якого потрібно перевірити.")


def choose_balance_material(message, text, pending):
    selected = next(
        (row for row in pending.get("candidates", []) if row.get("Матеріал") == text),
        None,
    )
    if selected:
        movement_sheet = get_sheet().worksheet(DAILY_MATERIAL_SHEET)
        balance = get_book_material_balance(movement_sheet, selected)
        unit = selected.get("Од. виміру / примітка", "") or "од."
        get_user(message.from_user.id, get_user_name(message))["pending_material"] = None
        send_with_keyboard(
            message,
            f"Залишок за обліком:\n{selected['Матеріал']} — {balance:g} {unit}.",
        )
        return True

    candidates = find_material_candidates(text)
    if not candidates:
        send_with_keyboard(message, "Не знайшов матеріал у довіднику. Напишіть назву точніше або додайте синонім.")
        return True
    pending["candidates"] = candidates
    if len(candidates) == 1:
        return choose_balance_material(message, candidates[0].get("Матеріал", ""), pending)

    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for candidate in candidates:
        markup.row(KeyboardButton(str(candidate.get("Матеріал", ""))))
    markup.row(KeyboardButton(MATERIAL_CANCEL_TEXT))
    options = {"reply_markup": markup}
    thread_id = getattr(message, "message_thread_id", None)
    if thread_id is not None:
        options["message_thread_id"] = thread_id
    bot.send_message(message.chat.id, "Уточніть матеріал для перевірки залишку.", **options)
    return True


def send_invoice_preview(message, invoice):
    lines = ["Чернетка надходження з накладної:"]
    if invoice.get("supplier"):
        lines.append(f"Постачальник: {invoice['supplier']}")
    if invoice.get("invoice_number"):
        lines.append(f"Накладна: {invoice['invoice_number']}")
    if invoice.get("invoice_date"):
        lines.append(f"Дата накладної: {invoice['invoice_date']}")
    lines.append("")
    for item in invoice["items"]:
        material = item["material"]
        unit = item.get("unit") or material.get("Од. виміру / примітка", "") or "од."
        if item.get("thickness_mm"):
            lines.append(
                f"• {material['Матеріал']}: {item['source_quantity']:g} "
                f"{item['source_unit']} → {item['quantity']:g} {unit} "
                f"(товщина {item['thickness_mm']:g} мм)"
            )
        else:
            lines.append(f"• {material['Матеріал']} — {item['quantity']:g} {unit}")
    if invoice.get("unmatched"):
        lines.append("\nНе додано без уточнення: " + ", ".join(invoice["unmatched"]))
    lines.append("\nПідтвердити надходження?")

    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(INVOICE_CONFIRM_TEXT), KeyboardButton(MATERIAL_CANCEL_TEXT))
    options = {"reply_markup": markup}
    thread_id = getattr(message, "message_thread_id", None)
    if thread_id is not None:
        options["message_thread_id"] = thread_id
    bot.send_message(message.chat.id, "\n".join(lines), **options)


def handle_invoice_photo(message):
    if not is_materials_topic(message):
        return
    if not OPENAI_API_KEY:
        send_with_keyboard(message, "Розпізнавання накладних ще не налаштоване: потрібен ключ OpenAI API.")
        return

    user = get_user(message.from_user.id, get_user_name(message))
    context = snapshot_material_context(user)
    if not context:
        user["pending_material"] = None
        send_material_capture_required(message)
        return

    try:
        photo = message.photo[-1]
        file_info = bot.get_file(photo.file_id)
        image_bytes = bot.download_file(file_info.file_path)
        invoice = interpret_invoice_photo_with_ai(image_bytes, get_material_catalog())
    except Exception as error:
        print(f"Invoice recognition failed: {type(error).__name__}: {error}")
        send_with_keyboard(
            message,
            "Не вдалося обробити фото накладної. Деталь помилки є в логах Railway; перевірю її за наступним записом.",
        )
        return

    if not invoice or not invoice.get("items"):
        unmatched = ", ".join((invoice or {}).get("unmatched", []))
        send_with_keyboard(
            message,
            "Фото прочитано, але жодну позицію не вдалося зіставити з довідником матеріалів. "
            + (f"Розпізнано: {unmatched}. " if unmatched else "")
            + "Додай відповідні назви або синоніми в довідник і надішли фото ще раз.",
        )
        return

    user["pending_material"] = {
        "kind": "invoice",
        "invoice": invoice,
        "capture": context["capture"],
        "shift_id": context["shift_id"],
    }
    send_invoice_preview(message, invoice)


@serialized_material_write
def save_invoice_delivery(message):
    user = get_user(message.from_user.id, get_user_name(message))
    pending = user.get("pending_material")
    if not pending or pending.get("kind") != "invoice":
        send_with_keyboard(message, "Немає накладної для підтвердження.")
        return

    capture = pending.get("capture")
    if not capture or not str(capture.get("name", "")).strip():
        send_material_capture_required(message)
        return

    invoice = pending["invoice"]
    worker = get_worker(message.from_user.id) or {}
    shift_id = str(pending.get("shift_id") or "")
    timestamp = now_dt()
    spreadsheet = get_sheet()
    note_parts = []
    if invoice.get("supplier"):
        note_parts.append(f"Постачальник: {invoice['supplier']}")
    if invoice.get("invoice_number"):
        note_parts.append(f"Накладна: {invoice['invoice_number']}")
    if invoice.get("invoice_date"):
        note_parts.append(f"Дата: {invoice['invoice_date']}")
    note = "; ".join(note_parts)
    log_sheet = get_or_create_worksheet(spreadsheet, "Операції матеріалів", MATERIAL_LOG_HEADERS)

    for item in invoice["items"]:
        material = item["material"]
        quantity = item["quantity"]
        sync_daily_material_movement(
            spreadsheet,
            message,
            material,
            "Надходження",
            quantity,
            worker,
            timestamp,
            source_name=invoice.get("supplier") or "Постачальник",
        )
        item_note = note
        if item.get("thickness_mm"):
            conversion_note = (
                f"Перерахунок: {item['source_quantity']:g} {item['source_unit']} → "
                f"{quantity:g} м.кв.; товщина {item['thickness_mm']:g} мм"
            )
            item_note = "; ".join(part for part in (note, conversion_note) if part)
        log_sheet.append_row([
            timestamp.strftime("%d.%m.%Y"),
            "Надходження за накладною",
            material["Матеріал"],
            quantity,
            item.get("unit") or material.get("Од. виміру / примітка", ""),
            capture.get("name", ""),
            worker.get("name") or user["full_name"],
            worker.get("role", ""),
            item_note,
            str(message.from_user.id),
            str(message.chat.id),
            format_datetime(timestamp),
            *material_log_context_values(capture, shift_id),
        ])

    user["pending_material"] = None
    send_with_keyboard(
        message,
        f"Накладну записано: {len(invoice['items'])} позицій додано в «Прийнято» та «Операції матеріалів».",
    )


def cancel_material_operation(message):
    user = get_user(message.from_user.id, get_user_name(message))
    user["pending_material"] = None
    user["material_for_worker"] = None
    pending_delegate = user.get("pending_delegate") or {}
    if pending_delegate.get("kind") == "material":
        user["pending_delegate"] = None
    send_with_keyboard(message, "Операцію з матеріалом скасовано.")


def cancel_delegate(message):
    user = get_user(message.from_user.id, get_user_name(message))
    pending = user.get("pending_delegate") or {}
    if pending_delegate_matches_message(pending, message):
        user["pending_delegate"] = None
        user["material_for_worker"] = None
        send_with_keyboard(message, "Позначення за іншого працівника скасовано.")
        return
    send_with_keyboard(message, "Активного позначення в цій гілці немає.")


def send_operation_time_choice(message, worker, action, error_text=""):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(DELEGATE_NOW_TEXT))
    markup.row(KeyboardButton(DELEGATE_OTHER_TIME_TEXT))
    markup.row(KeyboardButton(DELEGATE_CANCEL_TEXT))
    prefix = f"{error_text}\n\n" if error_text else ""
    send_with_markup(
        message,
        f"{prefix}Працівник: {worker['name']}\n"
        f"Подія: {action}\n\n"
        "Оберіть поточний час або вкажіть інший фактичний час події.",
        markup,
    )


def send_operation_time_prompt(message, worker, action, error_text=""):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(DELEGATE_NOW_TEXT))
    markup.row(KeyboardButton(DELEGATE_CANCEL_TEXT))
    prefix = f"{error_text}\n\n" if error_text else ""
    send_with_markup(
        message,
        f"{prefix}Працівник: {worker['name']}\n"
        f"Подія: {action}\n\n"
        "Введіть фактичні дату й час події.\n"
        "Формати: 08.08.2026 08:00, 2026-08-08 08:00 або 08:00 для сьогодні.\n"
        "Або натисніть «Поточний час».",
        markup,
    )


def send_delegate_capture_prompt(message, pending, error_text=""):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for capture in pending["captures"]:
        markup.row(KeyboardButton(capture["name"]))
    markup.row(KeyboardButton(DELEGATE_CANCEL_TEXT))
    prefix = f"{error_text}\n\n" if error_text else ""
    send_with_markup(
        message,
        f"{prefix}Оберіть захватку для цієї зміни:",
        markup,
    )


def send_delegate_confirmation(message, pending, error_text=""):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(DELEGATE_CONFIRM_TEXT))
    markup.row(KeyboardButton(DELEGATE_CANCEL_TEXT))
    capture = pending.get("capture") or {}
    capture_line = f"\nЗахватка: {capture.get('name')}" if capture.get("name") else ""
    prefix = f"{error_text}\n\n" if error_text else ""
    send_with_markup(
        message,
        f"{prefix}Перевірте позначення:\n"
        f"Працівник: {pending['worker']['name']}\n"
        f"Подія: {pending['action']}\n"
        f"Дата й час: {format_datetime(pending['operation_time'])}"
        f"{capture_line}\n\n"
        "Підтвердьте або скасуйте позначення.",
        markup,
    )


def complete_delegate_operation(message, pending):
    action = pending["action"]
    worker = pending["worker"]
    operation_time = pending["operation_time"]
    if action == START_SHIFT_TEXT:
        start_shift(message, worker, operation_time, pending["capture"])
    elif action == END_SHIFT_TEXT:
        end_shift(message, worker, operation_time)
    elif action == START_BREAK_TEXT:
        start_break(message, worker, operation_time)
    else:
        stop_break(message, worker, operation_time)


def continue_delegate_with_time(message, actor, pending, operation_time):
    if operation_time > now_dt() + timedelta(minutes=1):
        pending["stage"] = "datetime"
        send_operation_time_prompt(
            message,
            pending["worker"],
            pending["action"],
            "Не можна вказати час у майбутньому.",
        )
        return

    pending["operation_time"] = operation_time
    if pending["action"] == END_SHIFT_TEXT:
        actor["pending_delegate"] = None
        complete_delegate_operation(message, pending)
        return
    if pending["action"] == START_SHIFT_TEXT:
        captures = get_active_captures()
        if not captures:
            actor["pending_delegate"] = None
            send_with_keyboard(message, "Немає активних захваток у таблиці «Захватки».")
            return
        pending["captures"] = captures
        pending["stage"] = "capture"
        send_delegate_capture_prompt(message, pending)
        return

    pending["stage"] = "confirm"
    send_delegate_confirmation(message, pending)


def handle_delegate_text(message, text):
    actor = get_user(message.from_user.id, get_user_name(message))
    pending = actor.get("pending_delegate")
    if not pending:
        return False

    if not pending_delegate_matches_message(pending, message):
        return False

    if text == DELEGATE_CANCEL_TEXT:
        cancel_delegate(message)
        return True

    if pending["stage"] == "worker":
        worker = find_worker_option(text, pending["workers"])
        if not worker:
            send_worker_selection(message, pending["kind"])
            return True
        pending["worker"] = worker
        if pending["kind"] == "material":
            target_user_id = str(worker.get("telegram_user_id") or "").strip()
            context = None
            if target_user_id:
                target_user = get_user(
                    target_user_id,
                    worker.get("name") or target_user_id,
                )
                context = snapshot_material_context(target_user)
            if not context:
                actor["pending_delegate"] = None
                actor["pending_material"] = None
                actor["material_for_worker"] = None
                send_material_capture_required(message, worker)
                return True
            pending["stage"] = "material"
            actor["material_for_worker"] = worker
            actor["pending_material"] = {
                "kind": "issue_input",
                "operation": "Видача",
                "capture": context["capture"],
                "shift_id": context["shift_id"],
            }
            send_material_for_worker_prompt(message, worker)
            return True

        pending["stage"] = "action"
        send_with_markup(
            message,
            f"Що потрібно позначити для {worker['name']}?",
            delegate_action_keyboard(),
        )
        return True

    if pending["kind"] == "material" and pending["stage"] == "material":
        material_started = send_material_choice(message, text, forced_operation="Видача")
        if material_started:
            actor["pending_delegate"] = None
        return True

    if pending["stage"] == "action":
        actions = {START_SHIFT_TEXT, END_SHIFT_TEXT, START_BREAK_TEXT, STOP_BREAK_TEXT}
        if text not in actions:
            send_with_markup(message, "Оберіть подію кнопкою.", delegate_action_keyboard())
            return True
        pending["action"] = text
        pending["stage"] = "time_choice"
        send_operation_time_choice(message, pending["worker"], text)
        return True

    if pending["stage"] == "time_choice":
        if text == DELEGATE_NOW_TEXT:
            continue_delegate_with_time(message, actor, pending, now_dt())
            return True
        if text == DELEGATE_OTHER_TIME_TEXT:
            pending["stage"] = "datetime"
            send_operation_time_prompt(message, pending["worker"], pending["action"])
            return True
        send_operation_time_choice(
            message,
            pending["worker"],
            pending["action"],
            "Оберіть час кнопкою.",
        )
        return True

    if pending["stage"] == "datetime":
        if text == DELEGATE_NOW_TEXT:
            operation_time = now_dt()
        else:
            try:
                operation_time = parse_operation_datetime(text)
            except ValueError:
                send_operation_time_prompt(
                    message,
                    pending["worker"],
                    pending["action"],
                    "Не вдалося розпізнати дату й час.",
                )
                return True
        continue_delegate_with_time(message, actor, pending, operation_time)
        return True

    if pending["stage"] == "capture":
        capture = next(
            (item for item in pending["captures"] if item["name"] == text),
            None,
        )
        if not capture:
            send_delegate_capture_prompt(
                message,
                pending,
                "Захватку не знайдено. Оберіть її кнопкою.",
            )
            return True
        pending["capture"] = capture
        actor["pending_delegate"] = None
        complete_delegate_operation(message, pending)
        return True

    if pending["stage"] == "confirm":
        if text != DELEGATE_CONFIRM_TEXT:
            send_delegate_confirmation(message, pending, "Оберіть дію кнопкою.")
            return True
        actor["pending_delegate"] = None
        complete_delegate_operation(message, pending)
        return True

    return False


def get_shift_subject(message, target_worker=None):
    worker = target_worker or get_worker(message.from_user.id) or {
        "telegram_user_id": str(message.from_user.id),
        "name": get_user_name(message),
        "role": "",
        "brigade": "",
    }
    user = get_user(
        worker.get("telegram_user_id") or message.from_user.id,
        worker.get("name") or get_user_name(message),
    )
    return worker, user


@serialize_shift_transition
def start_shift(message, target_worker=None, operation_time=None, capture=None):
    if is_materials_topic(message) or is_calculations_topic(message):
        send_with_keyboard(message, "Відкрийте зміну у робочій гілці, щоб вказати ціль зміни.")
        return
    worker, user = get_shift_subject(message, target_worker)

    if user["shift_started"]:
        if target_worker is None and foreman_context(message) and user.get("foreman_started_at"):
            problem = foreman_problem(user, "end")
            if problem:
                send_with_keyboard(message, problem)
            else:
                foreman_transition(message, user)
            return
        send_with_keyboard(
            message,
            f"{user['full_name']}\nЗміна вже відкрита.\nПочаток: {format_datetime(user['shift_start_time'])}",
        )
        return

    selected_capture = capture or user.get("selected_capture")
    if not selected_capture:
        send_with_keyboard(message, "Спершу оберіть захватку кнопкою «Обрати захватку».")
        return

    requested_at = now_dt()
    if operation_time and operation_time > requested_at + timedelta(minutes=1):
        send_with_keyboard(message, "Початок зміни не може бути в майбутньому.")
        return

    actor = get_user(message.from_user.id, get_user_name(message))
    chat_id, thread_id = message_context(message)
    pending = {
        "chat_id": chat_id, "thread_id": thread_id, "capture": dict(selected_capture),
        "worker": dict(worker), "subject_user_id": str(worker.get("telegram_user_id") or message.from_user.id),
        "operation_time": operation_time, "requested_date": requested_at.date(),
    }
    actor["pending_shift_start"] = pending
    send_shift_start_prompt(message, pending)


def activate_shift(message, user, worker, capture, shift_start, shift_id, *, foreman=False, notify=True):
    user["shift_started"] = True
    user["shift_start_time"] = shift_start
    user["break_active"] = False
    user["break_start_time"] = None
    user["total_break"] = timedelta()
    if not foreman:
        user["selected_capture"] = dict(capture)
    user["shift_capture"] = dict(capture)
    user["shift_worker"] = dict(worker)
    user["shift_chat_id"] = message.chat.id
    user["shift_thread_id"] = getattr(message, "message_thread_id", None)
    user["shift_id"] = shift_id
    user["pending_goal"] = None
    user["pending_shift_close"] = None
    user["dashboard_breaks"] = []
    user["dashboard_break_start"] = None
    reset_general_work(user)
    if foreman:
        user.update(shift_chat_id=WEATHER_CHAT_ID, shift_thread_id=None,
                    foreman_initial=True, foreman_started_at=shift_start, foreman_capture=dict(capture))
    if work_time_feed.enabled:
        work_time_feed.record(user, worker)

    if not notify:
        return
    if foreman:
        foreman_feedback(message, user, f"Зміну відкрито · {worker['name']}\nЗагальні роботи · Бригадир з {shift_start:%H:%M}")
        return
    send_with_keyboard(
        message,
        f"Початок зміни зафіксовано.\n"
        f"Працівник: {worker['name']}\n"
        f"Захватка: {user['shift_capture']['name']}\n"
        f"Час: {format_datetime(shift_start)}",
        reply_to=getattr(message, "message_id", None),
    )


def reset_general_work(user):
    user.update(capture_switches=[], capture_since=None, pending_capture_switch=None,
                assistance=None, assist_by_span={},
                general_work_intervals=[], general_work_started_at=None, general_work_capture=None,
                general_work_seconds=None, pending_general_work=None, foreman_intervals=[],
                foreman_started_at=None, foreman_capture=None, foreman_seconds=None,
                foreman_initial=False, foreman_resume_break=False, pending_foreman=None)


def is_general_work_capture(capture):
    return bool(capture) and (capture.get("capture_id") == GENERAL_WORK_CAPTURE_ID
                              or capture.get("name", "").strip().casefold() == GENERAL_WORK_NAME.casefold())


def foreman_context(message):
    return (message.from_user.id == FOREMAN_ID
            and message.chat.id in (FOREMAN_ID, WEATHER_CHAT_ID)
            and not getattr(message, "sender_chat", None))


def foreman_feedback(message, user, text):
    if FOREMAN_EVENTS_MENU and is_events_topic(message) and foreman_context(message):
        send_with_keyboard(message, text)
    else:
        foreman_menu(user, text)


def private_topic_panel(text, markup, *, reply=None, callback=None):
    # Never retry an ephemeral send as an ordinary group message.
    params = {"receiver_user_id": FOREMAN_ID}
    payload = {"chat_id": WEATHER_CHAT_ID, "text": text, "ephemeral_message_parameters": params}
    if reply is not None:
        payload["reply_parameters"] = {"ephemeral_message_id": reply}
    elif callback:
        params["callback_query_id"] = callback
    else:
        return None
    try:
        payload["reply_markup"] = markup.to_dict()
        request = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                                         data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=4) as response:
            return json.load(response)["result"]["ephemeral_message_id"]
    except Exception as error:
        print(f"Private topic panel unavailable: {type(error).__name__}")
        return None


def foreman_menu(user, text="", *, ephemeral=None):
    markup = goal_inline_markup([[("БРИГАДИР+", "fm:on"), ("БРИГАДИР-", "fm:off")],
                                 [("Час вручну", "fm:end" if user.get("foreman_started_at") else "fm:start")]])
    active = user.get("foreman_started_at")
    if not text:
        text = f"Бригадир · з {active:%H:%M}" if active else "Well Place 2 · Бригадир"
    if ephemeral is not None and private_topic_panel(text, markup, reply=ephemeral) is not None:
        return
    bot.send_message(FOREMAN_ID, text, reply_markup=markup, protect_content=True)


def ephemeral_id(message):
    raw = getattr(message, "json", None)
    return getattr(message, "ephemeral_message_id", None) or (raw.get("ephemeral_message_id") if isinstance(raw, dict) else None)


@bot.message_handler(commands=["brigadir"])
def foreman_command(message):
    if not foreman_context(message) or (message.chat.id != FOREMAN_ID and not is_events_topic(message)):
        return
    ephemeral = ephemeral_id(message) if is_events_topic(message) else None
    foreman_menu(users.get(str(FOREMAN_ID), {}), ephemeral=ephemeral)


def foreman_problem(user, action):
    if user.get("shift_started"):
        if (str(user.get("shift_chat_id")) != str(WEATHER_CHAT_ID)
                or str((user.get("shift_worker") or {}).get("telegram_user_id")) != str(FOREMAN_ID)):
            return "Ця зміна не належить вашому профілю Well Place."
        if user.get("auto_close_in_progress") or pending_close_for_shift(user["shift_id"])[1]:
            return "Спочатку завершіть або скасуйте закриття зміни."
        if user.get("general_work_started_at"):
            return "Спочатку завершіть звичайні загальні роботи."
    if action == "end" and not user.get("foreman_started_at"):
        return "Бригадирська робота зараз не триває."
    if action == "start" and user.get("foreman_started_at"):
        return "Бригадирська робота вже триває."
    if action == "start" and user.get("pending_shift_start"):
        return "Спочатку завершіть або скасуйте відкриття зміни."
    return ""


def foreman_prompt(user, message, text, choices, *, callback=None, **state):
    token = uuid4().hex[:12]
    markup = goal_inline_markup([[(label, f"fm:{token}:{action}") for label, action in row]
                                 for row in choices + [[("Скасувати", "cancel")]]])
    prompt_id = private_topic_panel(text, markup, callback=callback) if callback else None
    in_topic = prompt_id is not None
    if not in_topic:
        if callback:
            message = SimpleNamespace(chat=SimpleNamespace(id=FOREMAN_ID), message_thread_id=None)
        prompt_id = send_with_markup(message, text, markup).message_id
    user["pending_foreman"] = dict(state, token=token, prompt_id=prompt_id, ephemeral=in_topic,
                                    context=event_context(message), shift_id=user.get("shift_id"),
                                    day=now_dt().date(), active=user.get("foreman_started_at"))
    return in_topic


def foreman_transition(message, user, when=None):
    # On the first handover only, choose the base capture; later returns preserve it.
    if not user.get("foreman_initial"):
        if when is None:
            foreman_goal(message, user, user["shift_capture"], None)
        else:
            finish_foreman(message, user, when, user["shift_capture"])
        return
    captures = [c for c in get_active_captures() if not is_general_work_capture(c)
                and c["project"] == user["foreman_capture"]["project"]]
    preferred = (user.get("selected_capture") or {}).get("capture_id")
    captures.sort(key=lambda c: c["capture_id"] != preferred)
    rows = [[(c["name"], f"pick{i}")] for i, c in enumerate(captures)]
    rows.append([("Кінець зміни", "close")])
    foreman_prompt(user, message, "Зміна триває. Оберіть захватку для переходу або завершіть зміну.",
                   rows, phase="choose", action="end", captures=captures, when=when)


def foreman_goal(message, user, capture, when):
    chat, thread = message_context(message)
    pending = dict(chat_id=chat, thread_id=thread, subject_user_id=str(FOREMAN_ID),
                   worker=user["shift_worker"], capture=capture, requested_date=now_dt().date(),
                   operation_time=when, resume_id=user["shift_id"], foreman_start=user["foreman_started_at"])
    user["pending_foreman"] = None
    user["pending_shift_start"] = pending
    send_shift_start_prompt(message, pending)


def finish_foreman(message, user, when, capture):
    user.setdefault("foreman_intervals", []).append((user["foreman_started_at"], when))
    user.update(shift_capture=dict(capture), selected_capture=dict(capture), foreman_started_at=None,
                foreman_capture=None, foreman_initial=False, pending_foreman=None, pending_shift_start=None)
    if user.pop("foreman_resume_break", False) and not user.get("break_active"):
        begin_break(user, user["shift_worker"], when, publish=False)
    work_time_feed.record(user, user["shift_worker"])
    duration = net_window_time(user, user["foreman_intervals"])
    text = (f"Зміна триває з {user['shift_start_time']:%H:%M} · {user['shift_worker']['name']}\n"
            f"Захватка: {capture['name']} з {when:%H:%M}\nБригадир: {format_shift_report_duration(duration)}")
    text += "\nСтатус — " + ("на перерві" if user.get("break_active") else "на зміні")
    if message.chat.id == FOREMAN_ID:
        foreman_menu(user, text)
    else:
        send_with_keyboard(message, text)


def overlaps_foreman_start(when):
    # Refuse to backdate across a previously closed shift (including after restart).
    rows = get_sheet().worksheet("Зміни").get_all_values()
    for row in reversed(rows[1:]):
        if len(row) < 13 or str(row[12]).strip() != str(FOREMAN_ID) or row[0] != when.strftime("%d.%m.%Y"):
            continue
        if len(row) > 19 and str(row[19]).strip().upper() == "ВИКЛЮЧИТИ":
            continue
        end = parse_sheet_datetime(row[8])
        if end is None or end > when.timestamp():
            return True
    return False


def foreman_time(message, user, action, when, *, manual=False, direct=False):
    problem = foreman_problem(user, action)
    now = now_dt()
    if not problem and (when.date() != now.date() or when > now):
        problem = "Вкажіть час за сьогодні, не в майбутньому."
    if not problem and user.get("break_active") and (
            not user.get("break_start_time") or when < user["break_start_time"]):
        problem = "Перевірте час початку перерви."
    if not problem and action == "end" and when <= user["foreman_started_at"]:
        problem = "Кінець має бути пізніше початку."
    if not problem and action == "start" and user.get("shift_started"):
        previous = user.get("foreman_intervals", []) + user.get("general_work_intervals", [])
        if when < max([user.get("capture_since") or user["shift_start_time"]] + [end for _, end in previous]):
            problem = "Час поза зміною або перетинає вже враховану роботу."
    if problem:
        foreman_feedback(message, user, problem)
        return
    user["pending_foreman"] = None
    if action == "end":
        if direct and user.get("foreman_initial"):
            # No prior regular shift. Keep the current base unless a valid one is selected.
            base = user["shift_capture"]
            preferred = user.get("selected_capture") or {}
            if preferred and not is_general_work_capture(preferred) and preferred.get("project") == base["project"]:
                base = preferred
            finish_foreman(message, user, when, base)
        else:
            foreman_transition(message, user, when)
        return
    capture = next((c for c in get_active_captures() if c["capture_id"] == GENERAL_WORK_CAPTURE_ID), None)
    if not capture:
        foreman_feedback(message, user, "Захватка «Загальні роботи» недоступна. Час не змінено.")
        return
    if not user.get("shift_started"):
        if manual and overlaps_foreman_start(when):
            foreman_feedback(message, user, "Цей час перетинає вже закриту зміну. Оберіть пізніший початок.")
            return
        worker = get_worker(FOREMAN_ID)
        if not worker or str(worker["telegram_user_id"]) != str(FOREMAN_ID):
            foreman_feedback(message, user, "Ваш активний профіль не знайдено. Зміну не відкрито.")
            return
        activate_shift(message, user, worker, capture, when,
                       f"shift-{when:%Y%m%d%H%M%S}-{uuid4().hex[:8]}", foreman=True)
        return
    if user["shift_capture"]["project"] != capture["project"]:
        foreman_feedback(message, user, "Поточна зміна на іншому об’єкті. Час не змінено.")
        return
    user["foreman_resume_break"] = bool(user.get("break_active"))
    if user["foreman_resume_break"]:
        finish_break(user, user["shift_worker"], when, publish=False)
    user.update(foreman_started_at=when, foreman_capture=capture, pending_general_work=None, pending_capture_switch=None)
    work_time_feed.record(user, user["shift_worker"])
    foreman_feedback(message, user, f"Бригадир з {when:%H:%M} · Загальні роботи\nПопередня захватка: {user['shift_capture']['name']}")


def foreman_pending(user, message):
    pending = user.get("pending_foreman") or {}
    if (pending.get("context") == event_context(message) and pending["shift_id"] == user.get("shift_id")
            and pending["active"] == user.get("foreman_started_at") and pending["day"] == now_dt().date()):
        return pending
    return {}


def ask_foreman_time(message, user, action, callback=None):
    label = "початку" if action == "start" else "завершення"
    return foreman_prompt(user, message, f"Час {label} бригадирської роботи?",
                          [[("Зараз", "now"), ("Вказати час", "manual")]],
                          phase="time", action=action, callback=callback)


@bot.callback_query_handler(func=lambda call: str(getattr(call, "data", "")).startswith("fm:"))
@serialize_shift_transition
def foreman_callback(call):
    prompt = getattr(call, "message", None)
    if (call.from_user.id != FOREMAN_ID or not prompt
            or prompt.chat.id not in (FOREMAN_ID, WEATHER_CHAT_ID)):
        bot.answer_callback_query(call.id, "Недоступно.", show_alert=True)
        return
    message = SimpleNamespace(chat=prompt.chat, from_user=call.from_user, message_id=getattr(prompt, "message_id", 0),
                              message_thread_id=getattr(prompt, "message_thread_id", None))
    private = SimpleNamespace(chat=SimpleNamespace(id=FOREMAN_ID, type="private"), from_user=call.from_user,
                              message_thread_id=None, message_id=None)
    user = get_user(FOREMAN_ID, get_user_name(message))
    if call.data in ("fm:on", "fm:off"):
        if message.chat.id != FOREMAN_ID and not is_events_topic(message):
            bot.answer_callback_query(call.id, "Недоступно.")
            return
        bot.answer_callback_query(call.id)
        foreman_time(message, user, "start" if call.data == "fm:on" else "end", now_dt(), direct=True)
        return
    if call.data in ("fm:start", "fm:end"):
        if message.chat.id != FOREMAN_ID and not is_events_topic(message):
            bot.answer_callback_query(call.id, "Відкрийте особистий чат із ботом.")
            return
        action = call.data.split(":")[1]
        problem = foreman_problem(user, action)
        if problem:
            bot.answer_callback_query(call.id, problem, show_alert=True)
            return
        in_topic = ask_foreman_time(message, user, action,
                                     callback=call.id if message.chat.id != FOREMAN_ID else None)
        fallback = message.chat.id != FOREMAN_ID and not in_topic
        bot.answer_callback_query(call.id, "Виберіть час в особистому чаті." if fallback else None)
        return
    pending = foreman_pending(user, message)
    _, token, op = (call.data.split(":", 2) + ["", ""])[:3]
    prompt_id = ephemeral_id(prompt) if pending.get("ephemeral") else message.message_id
    if not pending or token != pending["token"] or pending["prompt_id"] != prompt_id:
        bot.answer_callback_query(call.id, "Цей запит уже закрито.", show_alert=True)
        return
    notice = "Продовження в особистому чаті." if pending.get("ephemeral") else None
    destination = private if pending.get("ephemeral") else message
    bot.answer_callback_query(call.id, notice)
    user["pending_foreman"] = None
    action = pending["action"]
    problem = foreman_problem(user, action)
    if op == "cancel" or problem:
        foreman_feedback(destination, user, "Час не змінено." if op == "cancel" else problem)
    elif pending["phase"] == "time":
        if op == "now":
            foreman_time(destination, user, action, now_dt())
        elif op == "manual":
            foreman_prompt(user, destination, "Введіть час за Києвом, наприклад 08:30.", [], phase="manual", action=action)
    elif pending["phase"] == "choose":
        if op == "close":
            end_shift(message, operation_time=pending["when"])
        elif re.fullmatch(r"pick[0-9]{1,3}", op) and int(op[4:]) < len(pending["captures"]):
            foreman_goal(message, user, pending["captures"][int(op[4:])], pending["when"])


@serialize_shift_transition
def handle_foreman_time(message, text):
    in_events = FOREMAN_EVENTS_MENU and is_events_topic(message)
    if in_events and text in FOREMAN_BUTTONS:
        if not foreman_context(message):
            return True
        user = get_user(FOREMAN_ID, get_user_name(message))
        action = FOREMAN_BUTTONS[text]
        goal_form = user.get("pending_goal") or {}
        if (goal_form.get("stage") in {"home", "review", "type", "result_list", "result_card", "result_volume", "result_photo"}
                and not goal_form.get("result_album")):
            user["pending_goal"] = None
        problem = foreman_problem(user, action)
        if problem:
            foreman_feedback(message, user, problem)
        elif user.get("pending_shift_start") or active_goal(user, message) or user.get("pending_event"):
            foreman_feedback(message, user, "Спочатку завершіть або скасуйте попередню дію.")
        else:
            foreman_time(message, user, action, now_dt(), direct=True)
        return True
    if (not in_events and message.chat.id != FOREMAN_ID) or not foreman_context(message):
        return False
    user = users.get(str(FOREMAN_ID), {})
    pending = foreman_pending(user, message)
    if in_events and pending and (
        text in (EVENTS_STATUS_TEXT, EVENTS_CAPTURE_TEXT, SHIFT_GOAL_TEXT, ADD_TASK_TEXT, END_SHIFT_TEXT)
        or user.get("pending_shift_start") or user.get("pending_shift_close")
        or user.get("pending_event") or user.get("pending_goal")
    ):
        user["pending_foreman"] = None
        return False
    if pending.get("phase") != "manual" or not re.fullmatch(r"[0-9:. -]+", text):
        return False
    if in_events:
        reply = getattr(getattr(message, "reply_to_message", None), "message_id", None)
        if reply not in (None, pending["prompt_id"], getattr(message, "message_thread_id", None)):
            return False
        if not re.fullmatch(r"[0-9]{1,2}:[0-9]{2}", text):
            send_with_keyboard(message, "Введіть час у форматі ГГ:ХХ.")
            return True
    try:
        when = parse_operation_datetime(text)
    except ValueError:
        if in_events:
            send_with_keyboard(message, "Введіть час у форматі ГГ:ХХ.")
        else:
            bot.send_message(FOREMAN_ID, "Введіть час у форматі ГГ:ХХ.")
        return True
    foreman_time(message, user, pending["action"], when, manual=True)
    return True


def general_work_menu(message, text=GENERAL_WORK_NAME):
    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton(GENERAL_WORK_BEGIN_TEXT, callback_data="gw:start"))
    markup.row(InlineKeyboardButton(GENERAL_WORK_END_TEXT, callback_data="gw:end"))
    markup.row(InlineKeyboardButton(ADD_TASK_TEXT, callback_data="gw:task"))
    send_with_markup(message, text, markup)


def general_work_prompt(message, user, action, phase="choose", error=""):
    markup = InlineKeyboardMarkup()
    label = "початку" if action == "start" else "завершення"
    if phase == "choose":
        markup.row(InlineKeyboardButton("Зараз", callback_data="gw:now"),
                   InlineKeyboardButton("Вказати час", callback_data="gw:manual"))
    markup.row(InlineKeyboardButton("Скасувати", callback_data="gw:cancel"))
    prompt = f"Час {label} загальних робіт?" if phase == "choose" else (
        f"Вкажіть час {label}: наприклад 10:20. Надішліть час у відповідь на це повідомлення."
    )
    sent = send_with_markup(message, f"{error}\n\n{prompt}" if error else prompt, markup)
    chat, thread = message_context(message)
    user["pending_general_work"] = {"action": action, "phase": phase, "shift_id": user["shift_id"],
                                    "chat_id": chat, "thread_id": thread, "prompt_id": sent.message_id}


def general_work_problem(user, action):
    if not user.get("shift_started") or str(user.get("shift_chat_id")) != str(WEATHER_CHAT_ID):
        return "Спочатку відкрийте робочу зміну в цій групі."
    if pending_close_for_shift(user["shift_id"])[1]:
        return "Зміна вже закривається. Спочатку завершіть або скасуйте її закриття."
    if user.get("foreman_started_at"):
        return "Спершу завершіть роботу бригадира."
    if is_general_work_capture(user.get("shift_capture")):
        return "Цю зміну відкрито на захватці «Загальні роботи»: перемикати нічого."
    active = user.get("general_work_started_at")
    if action == "start" and active:
        return f"Загальні роботи вже тривають з {active:%H:%M}."
    if action == "end" and not active:
        return "Зараз ви не на загальних роботах."
    return ""


def submit_general_work_time(message, user, action, when):
    problem = general_work_problem(user, action)
    if problem:
        user["pending_general_work"] = None
        general_work_menu(message, problem)
        return
    if not user["shift_start_time"] <= when <= now_dt():
        general_work_prompt(message, user, action, "manual", "Час має бути в межах відкритої зміни й не в майбутньому.")
        return
    if action == "start":
        previous = sorted(user.get("general_work_intervals", []) + user.get("foreman_intervals", []))
        if when < (user.get("capture_since") or user["shift_start_time"]):
            general_work_prompt(message, user, action, "manual", "Вкажіть час після переходу на поточну захватку.")
            return
        if previous and when < previous[-1][1]:
            general_work_prompt(message, user, action, "manual", "Початок не може перетинати попередній проміжок загальних робіт.")
            return
    elif when <= user["general_work_started_at"]:
        general_work_prompt(message, user, action, "manual", "Кінець має бути пізніше за початок загальних робіт.")
        return
    general_work_menu(message, change_general_work(user, action, when))


def change_general_work(user, action, when):
    if action == "start":
        user["general_work_started_at"] = when
        user["pending_capture_switch"] = None
        user["general_work_capture"] = dict(user["shift_capture"], name=GENERAL_WORK_NAME, capture_id=GENERAL_WORK_CAPTURE_ID)
        confirmation = (f"Загальні роботи розпочато о {when:%H:%M}.\n"
                        f"Попередня захватка: {user['shift_capture']['name']}.")
    else:
        start = user["general_work_started_at"]
        user.setdefault("general_work_intervals", []).append((start, when))
        user["general_work_started_at"] = None
        user["general_work_capture"] = None
        confirmation = (f"Загальні роботи завершено о {when:%H:%M}.\n"
                        f"Повернення на захватку «{user['shift_capture']['name']}».")
    user["pending_general_work"] = None
    work_time_feed.record(user, user["shift_worker"])
    return confirmation


@bot.callback_query_handler(func=lambda call: str(getattr(call, "data", "")).startswith("gw:"))
@serialize_shift_transition
def general_work_callback(call):
    prompt = getattr(call, "message", None)
    if prompt is None or not is_general_work_topic(prompt):
        bot.answer_callback_query(call.id, "Відкрийте гілку «Загальні роботи».", show_alert=True)
        return
    message = SimpleNamespace(chat=prompt.chat, from_user=call.from_user, message_id=prompt.message_id,
                              message_thread_id=prompt.message_thread_id)
    user = users.get(str(call.from_user.id), {})
    command = call.data.split(":", 1)[1]
    if command == "task":
        bot.answer_callback_query(call.id)
        start_work_task(message)
        return
    pending = user.get("pending_general_work") or {}
    if command not in {"start", "end"} and (
        not pending_delegate_matches_message(pending, message) or pending.get("prompt_id") != prompt.message_id
        or pending.get("shift_id") != user.get("shift_id")
    ):
        bot.answer_callback_query(call.id, "Запит уже закрито або він для іншого працівника.", show_alert=True)
        return
    bot.answer_callback_query(call.id)
    if command in {"start", "end"}:
        problem = general_work_problem(user, command)
        if problem:
            general_work_menu(message, problem)
        else:
            general_work_prompt(message, user, command)
    elif command == "now":
        submit_general_work_time(message, user, pending["action"], now_dt())
    elif command == "manual":
        general_work_prompt(message, user, pending["action"], "manual")
    elif command == "cancel":
        user["pending_general_work"] = None
        general_work_menu(message, "Час не змінено.")


@serialize_shift_transition
def handle_general_work_text(message, text):
    if not is_general_work_topic(message):
        return False
    if text in (GENERAL_WORK_BEGIN_TEXT, GENERAL_WORK_END_TEXT):
        user = get_user(message.from_user.id, get_user_name(message))
        action = "start" if text == GENERAL_WORK_BEGIN_TEXT else "end"
        problem = general_work_problem(user, action)
        if problem:
            general_work_menu(message, problem)
        else:
            general_work_prompt(message, user, action)
        return True
    user = users.get(str(message.from_user.id), {})
    pending = user.get("pending_general_work") or {}
    if pending.get("phase") != "manual" or pending.get("shift_id") != user.get("shift_id"):
        return False
    reply = getattr(getattr(message, "reply_to_message", None), "message_id", None)
    if reply != pending["prompt_id"] and not re.fullmatch(r"(?:[\d.-]+\s+)?\d{1,2}:\d{2}", text):
        return False
    try:
        when = parse_operation_datetime(text)
    except ValueError:
        general_work_prompt(message, user, pending["action"], "manual", "Не вдалося прочитати час.")
        return True
    submit_general_work_time(message, user, pending["action"], when)
    return True


def work_windows(user, kind, shift_end):
    start = user["shift_start_time"]
    intervals = list(user.get(f"{kind}_intervals", ()))
    if user.get(f"{kind}_started_at"):
        intervals.append((user[f"{kind}_started_at"], shift_end))
    return [(max(a, start), min(b, shift_end)) for a, b in intervals if max(a, start) < min(b, shift_end)]


def net_window_time(user, intervals):
    breaks = []
    for a, b in sorted(user.get("dashboard_breaks", ())):
        if breaks and a <= breaks[-1][1]:
            breaks[-1] = (breaks[-1][0], max(breaks[-1][1], b))
        elif b > a:
            breaks.append((a, b))
    active = sum((b - a for a, b in intervals), timedelta())
    overlap = sum((max(timedelta(), min(b, y) - max(a, x)) for a, b in intervals for x, y in breaks), timedelta())
    return round_up_to_minute(active - overlap)


def credited_capture_spans(user, shift_end, regular_time, general):
    # Subtract the union, not the sum: a break can fall inside general work.
    excluded = []
    for a, b in sorted(list(user.get("dashboard_breaks", ())) + list(general)):
        if excluded and a.timestamp() <= excluded[-1][1]:
            excluded[-1][1] = max(excluded[-1][1], b.timestamp())
        elif b > a:
            excluded.append([a.timestamp(), b.timestamp()])
    spans = capture_spans(user, shift_end)
    # Allocate the already rounded ledger minutes, never round up each leg.
    remaining = int(regular_time.total_seconds())
    elapsed = 0
    assigned = 0
    for span in spans[:-1]:
        _, start, end, _ = span
        overlap = sum(max(0, min(end, b) - max(start, a)) for a, b in excluded)
        elapsed += max(0, end - start - overlap)
        span[3] = min(remaining, max(0, round(elapsed / 60) * 60 - assigned))
        assigned += span[3]
        remaining -= span[3]
    spans[-1][3] = remaining
    return spans


def capture_totals(spans):
    totals = {}
    for name, _, _, seconds in spans:
        totals[name] = totals.get(name, 0) + seconds
    return [f"{name}: {format_duration(timedelta(seconds=seconds))}" for name, seconds in totals.items()]


def general_work_allocation(user, shift_end, work_time):
    # The ledger's general total already includes the foreman subset. Round the union once.
    entirely_general = is_general_work_capture(user.get("shift_capture"))
    if entirely_general:
        intervals = [(user["shift_start_time"], shift_end)]
    else:
        intervals = sorted(work_windows(user, "general_work", shift_end) + work_windows(user, "foreman", shift_end))
    if not intervals and not user.get("capture_switches"):
        return None
    general = work_time if entirely_general else min(work_time, net_window_time(user, intervals))
    return work_time - general, general, intervals


@serialize_shift_transition
def start_break(message, target_worker=None, operation_time=None):
    worker, user = get_shift_subject(message, target_worker)

    if team_close_pending(user):
        send_with_keyboard(message, "Час завершення вже вказано. Натисніть «Кінець зміни».")
        return
    if not user["shift_started"]:
        send_with_keyboard(
            message,
            "Перерва недоступна.\nСпочатку натисніть «Початок зміни».",
        )
        return

    if user["break_active"]:
        send_with_keyboard(
            message,
            f"{user['full_name']}\nПерерва вже триває.\nПочаток перерви: {format_datetime(user['break_start_time'])}",
        )
        return

    break_start = operation_time or now_dt()
    if user.get("capture_since") and break_start < user["capture_since"]:
        send_with_keyboard(message, "Перерва не може початися раніше переходу на поточну захватку.")
        return
    if break_start < user["shift_start_time"]:
        send_with_keyboard(message, "Початок перерви не може бути раніше початку зміни.")
        return
    if break_start > now_dt() + timedelta(minutes=1):
        send_with_keyboard(message, "Початок перерви не може бути в майбутньому.")
        return

    begin_break(user, worker, break_start)
    send_with_keyboard(
        message,
        f"{user['full_name']}\nПерерва почалась.\nЧас: {format_datetime(user['break_start_time'])}",
    )


def begin_break(user, worker, break_start, *, publish=True):
    user["break_active"] = True
    user["pending_capture_switch"] = None
    user["break_start_time"] = break_start
    user["dashboard_break_start"] = break_start
    if publish and work_time_feed.enabled:
        work_time_feed.record(user, worker)


@serialize_shift_transition
def stop_break(message, target_worker=None, operation_time=None):
    worker, user = get_shift_subject(message, target_worker)

    if team_close_pending(user):
        send_with_keyboard(message, "Час завершення вже вказано. Натисніть «Кінець зміни».")
        return
    if not user["shift_started"]:
        send_with_keyboard(message, "Зміна ще не розпочата.")
        return

    if not user["break_active"] or user["break_start_time"] is None:
        send_with_keyboard(message, "Активної перерви зараз немає.")
        return

    break_end = operation_time or now_dt()
    if break_end < user["break_start_time"]:
        send_with_keyboard(message, "Кінець перерви не може бути раніше її початку.")
        return
    if break_end > now_dt() + timedelta(minutes=1):
        send_with_keyboard(message, "Кінець перерви не може бути в майбутньому.")
        return
    break_duration = finish_break(user, worker, break_end)
    send_with_keyboard(
        message,
        f"{user['full_name']}\nПерерву завершено.\n"
        f"Тривалість цієї перерви: {format_duration(break_duration)}\n"
        f"Загальний час перерв: {format_duration(user['total_break'])}",
    )


def finish_break(user, worker, break_end, *, publish=True):
    break_start = user["break_start_time"]
    break_duration = break_end - break_start
    user["total_break"] += break_duration
    user["break_active"] = False
    user["break_start_time"] = None
    user.setdefault("dashboard_breaks", []).append((break_start, break_end))
    user["dashboard_break_start"] = None
    if publish and work_time_feed.enabled:
        work_time_feed.record(user, worker)

    return break_duration


def calculate_shift_duration(user, shift_end):
    if user["break_active"] and user["break_start_time"] is not None:
        if shift_end < user["break_start_time"]:
            raise ValueError("Кінець зміни не може бути раніше початку перерви.")
        user["total_break"] += shift_end - user["break_start_time"]
        user.setdefault("dashboard_breaks", []).append((user["break_start_time"], shift_end))
        user["dashboard_break_start"] = None
        user["break_active"] = False
        user["break_start_time"] = None

    total_time = round_up_to_minute(
        shift_end - user["shift_start_time"],
        minimum_one_minute=True,
    )
    user["total_break"] = round_up_to_minute(user["total_break"])
    work_time = total_time - user["total_break"]
    if work_time <= timedelta():
        work_time = timedelta(minutes=1)
    return total_time, work_time


def clear_active_shift(user):
    if (user.get("pending_shift_start") or {}).get("resume_id"):
        user["pending_shift_start"] = None
    user["shift_started"] = False
    user["shift_start_time"] = None
    user["break_active"] = False
    user["break_start_time"] = None
    user["total_break"] = timedelta()
    user["shift_capture"] = None
    user["shift_worker"] = None
    user["shift_chat_id"] = None
    user["shift_thread_id"] = None
    user["shift_id"] = None
    user["pending_goal"] = None
    user["pending_shift_close"] = None
    user["auto_close_in_progress"] = False
    reset_general_work(user)


def shift_close_snapshot(user):
    return dict(user, dashboard_breaks=list(user.get("dashboard_breaks", ())),
                assist_by_span=dict(user.get("assist_by_span", {})),
                capture_switches=list(user.get("capture_switches", ())),
                foreman_intervals=list(user.get("foreman_intervals", ())),
                general_work_intervals=list(user.get("general_work_intervals", ())))


def shift_question(context, question):
    limit = 3600
    while len(escape(context[:limit])) > 3600:
        limit = limit * 4 // 5
    return escape(plan_preview(context, limit)) + f"\n\n<b>{escape(question)}</b>"


def send_shift_report_prompt(message, pending, error_text=""):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    if pending["fact_indexes"]:
        markup.row(KeyboardButton(SHIFT_AS_PLANNED_TEXT))
    markup.row(KeyboardButton(SKIP_SHIFT_REPORT_TEXT), KeyboardButton(CANCEL_SHIFT_CLOSE_TEXT))
    lines = [error_text] if error_text else []
    shared = any(len(goal.get("participant_ids", ())) > 1 for goal in pending["goals"])
    question = "Що особисто ви зробили за зміну?" if shared else "Що зробили за зміну?"
    lines.append(f"Працівник: {pending['worker']['name']}")
    for goal in pending["goals"][:6]:
        quantity = f" · {format_goal_number(goal['target'])} {goal['unit']}" if goal["target"] else ""
        label = "Спільний план" if len(goal.get("participant_ids", ())) > 1 else "План"
        lines.append(f"{label}: {goal['subprocess']}{quantity}")
    send_with_markup(message, shift_question("\n".join(lines), question), markup, parse_mode="HTML")


def plan_preview(text, limit):
    if len(text) <= limit:
        return text
    return text[:limit] + "…\nПовний план у «Мій статус»."


def send_shift_goal_fact_prompt(message, pending, error_text=""):
    goal = pending["goals"][pending["fact_indexes"][pending["fact_position"]]]
    prefix = f"{error_text}\n\n" if error_text else ""
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(SKIP_SHIFT_FACT_TEXT), KeyboardButton(CANCEL_SHIFT_CLOSE_TEXT))
    send_with_markup(
        message,
        shift_question(f"{prefix}Факт виконання\n"
                       f"{plan_preview(goal['subprocess'], 3200)}\n"
                       f"План: {format_goal_number(goal['target'])} {goal['unit']}",
                       "Введіть фактичний обсяг числом:"),
        markup, parse_mode="HTML",
    )


def send_shift_goal_answers_prompt(message, pending, error_text=""):
    position = pending["goal_position"]
    while position in pending["goal_answers"]:
        position += 1
    pending["goal_position"] = position
    if position >= len(pending["goals"]):
        dismiss_shift_goal_answers(message, pending)
        send_shift_photo_prompt(message, pending)
        return
    goal = pending["goals"][position]
    token = uuid4().hex[:12]
    phase = pending["stage"]
    rows = [
        [(GOAL_ANSWER_LABELS["done"], "done"), (GOAL_ANSWER_LABELS["partial"], "partial")],
        [(GOAL_ANSWER_LABELS["no"], "no"), ("Додати коментар", "note")],
    ] if phase == "goals" else [[("Назад до відповіді", "back")]]
    rows += [[("Закрити без решти відповідей" if position else "Закрити без відповідей", "skip")],
             [(CANCEL_SHIFT_CLOSE_TEXT, "cancel")]]
    markup = goal_inline_markup([[(label, f"gr:{token}:{action}") for label, action in row] for row in rows])
    lines = [error_text] if error_text else []
    lines.extend([f"Звіт за зміну · {pending['worker']['name']}",
                  f"Пункт {position + 1} з {len(pending['goals'])}",
                  f"#{position + 1:02d} {plan_preview(goal['subprocess'], 1800)}"])
    mark = pending.get("team_marks", {}).get(goal["goal_id"])
    if mark:
        lines.append(coordinator_label(mark) + ". Ваша відповідь окрема.")
    if phase == "goal_note":
        if pending.get("goal_note"):
            lines.append(f"Поточний коментар: {pending['goal_note']}")
    elif pending.get("goal_note"):
        lines.append(f"Коментар: {pending['goal_note']}")
    question = "Напишіть, що фактично зроблено." if phase == "goal_note" else "Який результат за цією ціллю?"
    text = shift_question("\n\n".join(lines), question)
    message_id = pending.get("goal_answer_message")
    if message_id is not None:
        try:
            bot.edit_message_text(text, chat_id=message.chat.id, message_id=message_id, reply_markup=markup,
                                  parse_mode="HTML")
        except Exception:
            message_id = None
    if message_id is None:
        message_id = send_with_markup(message, text, markup, parse_mode="HTML").message_id
    pending.update(goal_answer_message=message_id, goal_answer_token=token)


def dismiss_shift_goal_answers(message, pending):
    message_id = pending.get("goal_answer_message")
    if message_id is not None:
        try:
            bot.edit_message_reply_markup(chat_id=message.chat.id, message_id=message_id, reply_markup=None)
        except Exception:
            pass  # The former token is also rejected by stage and shift ID.
    pending["goal_answer_token"] = None


@bot.callback_query_handler(func=lambda call: str(getattr(call, "data", "")).startswith("gr:"))
@serialize_shift_transition
def handle_shift_goal_answer_callback(call):
    prompt = getattr(call, "message", None)
    if prompt is None:
        bot.answer_callback_query(call.id, "Меню вже недоступне.")
        return
    message = SimpleNamespace(chat=prompt.chat, from_user=call.from_user, message_id=prompt.message_id,
                              message_thread_id=getattr(prompt, "message_thread_id", None))
    _, pending = current_shift_close(message)
    _, _, token_action = call.data.partition(":")
    token, _, action = token_action.partition(":")
    if (not pending or pending["stage"] not in {"goals", "goal_note"}
            or pending.get("goal_answer_token") != token or pending.get("goal_answer_message") != prompt.message_id):
        bot.answer_callback_query(call.id, "Це не ваш звіт або пункт уже закрито.")
        return
    bot.answer_callback_query(call.id)
    if action == "cancel":
        dismiss_shift_goal_answers(message, pending)
        handle_shift_close_text(message, CANCEL_SHIFT_CLOSE_TEXT)
    elif action == "skip":
        dismiss_shift_goal_answers(message, pending)
        send_cleanup_prompt(message, pending)
    elif action == "note" and pending["stage"] == "goals":
        pending["stage"] = "goal_note"
        send_shift_goal_answers_prompt(message, pending)
    elif action == "back" and pending["stage"] == "goal_note":
        pending["stage"] = "goals"
        send_shift_goal_answers_prompt(message, pending)
    elif pending["stage"] == "goals" and action in {"done", "partial", "no"}:
        index = pending["goal_position"]
        note = pending.get("goal_note", "")
        goal = pending["goals"][index]
        worker_id = pending["subject_user_id"]
        # An explicit quantity can update the existing personal fact, never a partner's plan.
        if (note and action in {"done", "partial"} and goal.get("target", 0) > 0
                and not goal_is_recorded(goal) and goal.get("responsible_id") == worker_id
                and goal.get("shift_id") == pending["shift_id"] and len(goal.get("participant_ids", ())) <= 1):
            amount = single_shift_measure(note)
            if amount and amount[1] == goal["unit"]:
                try:
                    update_goal_actual(goal, amount[0])
                except Exception as error:
                    print(f"Tagged goal fact saving failed: {type(error).__name__}")
                    send_shift_goal_answers_prompt(message, pending, "Не вдалося записати обсяг. Спробуйте ще раз.")
                    return
        pending["goal_answers"][index] = {"status": action, "note": note}
        pending.pop("goal_note", None)
        pending["goal_position"] += 1
        send_shift_goal_answers_prompt(message, pending)


def send_cleanup_prompt(message, pending):
    pending["stage"] = "cleanup"
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(CLEANUP_YES_TEXT), KeyboardButton(CLEANUP_NO_TEXT))
    send_with_markup(message, "Робоче місце прибрано?", markup)


def shift_report_figures(goals):
    return [
        f"{goal['subprocess'][:140]}: {format_goal_number(goal['actual'])} із "
        f"{format_goal_number(goal['target'])} {goal['unit']} · {format_goal_number(goal['percentage'])}%"
        for goal in goals if goal.get("percentage") is not None
    ]


def coordinator_label(mark):
    return "Оцінка координатора — " + GOAL_ANSWER_LABELS[mark["status"]]


def completed_goal_answers(pending):
    marks = pending.get("team_marks", {})
    if "goal_answers" not in pending and not marks:
        return []
    return [
        {"goal_id": goal.get("goal_id", ""), "position": index + 1,
         **({"coordinator": marks[goal["goal_id"]]} if goal.get("goal_id") in marks else {}),
         **pending.get("goal_answers", {}).get(index, {"status": "skipped", "note": ""})}
        for index, goal in enumerate(pending["goals"])
    ]


def send_shift_photo_prompt(message, pending, *, waiting=False):
    pending["stage"] = "photo_wait" if waiting else "photo"
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    if waiting:
        markup.row(KeyboardButton(SKIP_SHIFT_PHOTO_TEXT))
    else:
        markup.row(KeyboardButton(ATTACH_SHIFT_PHOTO_TEXT), KeyboardButton(SKIP_SHIFT_PHOTO_TEXT))
    send_with_markup(message, "\n".join([
        *shift_report_figures(pending["goals"])[:6],
        "Надішліть фото або альбом через скріпку Telegram." if waiting else "Додати фотозвіт виконаної роботи?",
    ]), markup)


def team_close_pending(user):
    pending = user.get("pending_shift_close") or {}
    return pending.get("team_request") and pending.get("shift_id") == user.get("shift_id")


def current_shift_close(message):
    actor = users.get(str(message.from_user.id), {})
    pending = actor.get("pending_shift_close")
    if not pending or not pending_delegate_matches_message(pending, message):
        return None, None
    subject = users.get(pending["subject_user_id"], {})
    if not subject.get("shift_started") or subject.get("shift_id") != pending["shift_id"]:
        actor["pending_shift_close"] = None
        return None, None
    return actor, pending


def pending_close_for_shift(shift_id):
    if shift_id:
        for actor in list(users.values()):
            pending = actor.get("pending_shift_close")
            if pending and pending["shift_id"] == shift_id:
                return actor, pending
    return None, None


def resume_shift_close_prompt(message, pending):
    if pending["stage"] == "team_wait":
        pending["stage"] = "goals" if "goal_answers" in pending else "report"
    stage = pending["stage"]
    if stage == "report":
        send_shift_report_prompt(message, pending)
    elif stage in {"goals", "goal_note"}:
        send_shift_goal_answers_prompt(message, pending)
    elif stage == "fact":
        send_shift_goal_fact_prompt(message, pending)
    elif stage == "cleanup":
        send_cleanup_prompt(message, pending)
    else:
        send_shift_photo_prompt(message, pending, waiting=stage == "photo_wait")


@serialize_shift_transition
def finish_shift_photo_album(message, pending, photo_count):
    _, current = current_shift_close(message)
    if current is pending and pending["stage"] == "photo_wait" and len(pending["photos"]) == photo_count:
        send_cleanup_prompt(message, pending)


@serialize_shift_transition
def handle_shift_report_photo(message):
    _, pending = current_shift_close(message)
    if not pending or not getattr(message, "photo", None):
        return False
    group_id = getattr(message, "media_group_id", None)
    stage = pending["stage"]
    sibling = stage == "cleanup" and group_id and group_id == pending.get("photo_album")
    if stage not in {"photo", "photo_wait"} and not sibling:
        return False
    if message.message_id in pending["photos"]:
        return True
    pending["photos"].append(message.message_id)
    if sibling:
        return True
    pending["photo_album"] = group_id
    if group_id:
        # Telegram delivers an album as a burst of individual photo messages.
        pending["stage"] = "photo_wait"
        timer = threading.Timer(0.9, finish_shift_photo_album, args=(message, pending, len(pending["photos"])))
        timer.daemon = True
        timer.start()
    else:
        send_cleanup_prompt(message, pending)
    return True


def save_shift_report(subject, pending):
    spreadsheet = get_sheet()
    try:
        worksheet = spreadsheet.worksheet(SHIFT_REPORT_SHEET)
    except gspread.WorksheetNotFound:
        worksheet = get_or_create_worksheet(spreadsheet, SHIFT_REPORT_SHEET, SHIFT_REPORT_HEADERS)
    answers = completed_goal_answers(pending)
    headers = worksheet.row_values(1)
    extended = SHIFT_REPORT_HEADERS + [SHIFT_REPORT_ANSWERS]
    if headers == SHIFT_REPORT_HEADERS and answers:
        if worksheet.col_count < len(extended):
            worksheet.add_cols(len(extended) - worksheet.col_count)
        worksheet.update(range_name="M1:M1", values=[[SHIFT_REPORT_ANSWERS]])
        headers = extended
    if headers not in (SHIFT_REPORT_HEADERS, extended):
        raise ValueError("Структура вкладки звітів змінилась.")
    chat_id = pending["chat_id"]
    ledger_chat = str(subject["shift_chat_id"]) if subject.get("foreman_started_at") or subject.get("foreman_intervals") else chat_id
    photos = pending["photos"]
    links = [f"https://t.me/c/{chat_id[4:]}/{mid}" for mid in photos] if chat_id.startswith("-100") else []
    cleanup = pending.get("cleanup")
    figures = [] if answers else shift_report_figures(pending["goals"])
    for answer, goal in zip(answers, pending["goals"]):
        note = f" · {answer['note']}" if answer["note"] else ""
        measure = (f" · {format_goal_number(goal['actual'])} із {format_goal_number(goal['target'])} {goal['unit']}"
                   if goal.get("percentage") is not None and not (goal.get("completion") or {}).get("at") else "")
        if answer.get("coordinator"):
            note += " · " + coordinator_label(answer["coordinator"])
        figures.append(f"#{answer['position']:02d} {goal_tag_line(goal['subprocess'])}: "
                       f"{GOAL_ANSWER_LABELS[answer['status']]}{measure}{note}")
    row = [
        pending["shift_id"], pending["shift_end"].strftime("%d.%m.%Y"), pending["subject_user_id"],
        pending["worker"]["name"], subject["shift_capture"]["name"], ledger_chat,
        format_datetime(pending["shift_end"]), pending["report"], "\n".join(figures),
        "Не підтверджено" if cleanup is None else ("Так" if cleanup else "Ні"),
        ";".join(map(str, photos)), "\n".join(links),
    ]
    if headers == extended:
        row.append(json.dumps(answers, ensure_ascii=False, separators=(",", ":")) if answers else "")
    worksheet.append_row(row, value_input_option="RAW")


def link_ledger_goal_shifts(spreadsheet, chat_id, days, plans, details, shift_days):
    missing = {}
    participants = set()
    for row, goal in plans:
        if goal["date"] not in days:
            continue
        if len(goal["participant_ids"]) > 1:
            participants.update(goal["participant_ids"])
        start = parse_sheet_datetime(row.get("початок зміни"))
        if goal["responsible_id"] and start is not None and goal["shift_id"] and goal["shift_id"] not in details:
            missing.setdefault((goal["responsible_id"], start), set()).add(goal["shift_id"])
    if not missing and not participants:
        return {}
    try:
        ledger = spreadsheet.worksheet("Зміни").get_all_values()
    except gspread.WorksheetNotFound:
        return {}

    closed = {}
    for item in details.values():
        if item["end"] is not None:
            closed.setdefault((item["worker_id"], item["end"], item["capture"]), []).append(item)
    candidates = {}
    for row in ledger[1:]:
        if (len(row) < 14 or row[0] not in days or row[13].strip() != chat_id
                or (len(row) > 19 and row[19].strip().upper() == "ВИКЛЮЧИТИ")):
            continue
        uid, start, end = row[12].strip(), parse_sheet_datetime(row[7]), parse_sheet_datetime(row[8])
        if uid and start is not None and end is not None and start <= end and (
                uid in participants or (uid, start) in missing):
            candidates.setdefault((uid, start), set()).add((end, row[4][:240], row[0]))
    aliases = {}
    for (uid, start), matches in candidates.items():
        if len(matches) != 1:
            continue
        (end, capture, day), = matches
        recorded = closed.get((uid, end, capture), [])
        if len(recorded) > 1:
            continue
        exact = missing.get((uid, start), set())
        if recorded:
            item = recorded[0]
            if item.get("start", start) != start:
                continue
            item["start"] = start
        else:
            # A shift can be in the official ledger without a separate checkout report.
            if len(exact) == 1:
                shift_id, = exact
            elif uid in participants and re.fullmatch(r"[0-9]{1,20}", uid):
                shift_id = f"ledger-{uid}-{int(start)}-{int(end)}"
            else:
                continue
            item = {"id": shift_id, "worker_id": uid, "capture": capture, "start": start,
                    "end": end, "report": "", "photos": [], "goals": []}
            details[shift_id] = item
            shift_days[shift_id] = day
        if len(exact) == 1:
            aliases[next(iter(exact))] = item
    return aliases


def select_shared_goal_shift(matches, owner, goal, assigned_at, shift_answers):
    def score(item):
        start, end = item.get("start"), item["end"]
        answer = shift_answers.get(item["id"], {}).get(goal["goal_id"], {})
        answered = answer.get("status") in {"done", "partial", "no"}
        completion = goal.get("completion") or {}
        recorded_here = completion.get("at") and completion.get("shift") == item["id"]
        overlaps = start is not None and assigned_at is not None and start <= assigned_at and (
            end is None or assigned_at <= end)
        anchor = owner.get("start", assigned_at)
        distance = abs(anchor - start) if anchor is not None and start is not None else float("inf")
        return (not recorded_here, not answered, not overlaps, item["capture"] != goal["capture"], distance, item["id"])

    return min(matches, key=score, default=None)


def read_work_time_details(*, include_archive=False):
    chat_id = work_time_feed.chat_id
    if not chat_id:
        return ([], {}) if include_archive else []
    active = {}
    shift_days = {}
    for worker_id, user in list(users.items()):
        if user.get("shift_started") and user.get("shift_id") and str(user.get("shift_chat_id")) == chat_id:
            capture = user.get("shift_capture") or {}
            active[user["shift_id"]] = {
                "id": user["shift_id"], "worker_id": str(worker_id), "capture": capture.get("name", "")[:240],
                "end": None, "report": "", "photos": [], "goals": [],
            }
            if user.get("shift_start_time"):
                active[user["shift_id"]]["start"] = user["shift_start_time"].timestamp()
                shift_days[user["shift_id"]] = user["shift_start_time"].strftime("%d.%m.%Y")

    spreadsheet = get_sheet()

    def read_tab(title):
        try:
            worksheet = spreadsheet.worksheet(title)
        except gspread.WorksheetNotFound:
            return []
        return get_all_records_preserving_formatted_values(worksheet)

    today = now_dt().date()
    recent_days = {day.strftime("%d.%m.%Y") for day in (today, today - timedelta(days=1))}
    days = set(recent_days)
    plans = [(row, goal_record(row)) for row in read_tab(SHIFT_GOALS_SHEET)]
    plans = [(row, goal) for row, goal in plans if goal["subprocess"]
             and goal["status"].casefold() not in {"скасовано", "видалено"}]
    if include_archive:
        # Only plan dates need historical linkage. A shift can close the next day.
        for day in {goal["date"] for _, goal in plans}:
            try:
                start_day = datetime.strptime(day, "%d.%m.%Y").date()
            except ValueError:
                continue
            if start_day > today or start_day.year < 2000:
                continue
            for date in (start_day, start_day + timedelta(days=1)):
                if date <= today:
                    days.add(date.strftime("%d.%m.%Y"))
    details = active
    shift_answers = {}
    for row in read_tab(SHIFT_REPORT_SHEET):
        if row.get("дата") not in days or row.get("telegram_chat_id") != chat_id:
            continue
        shift_id, worker_id = row.get("shift_id"), row.get("telegram_user_id")
        end = parse_sheet_datetime(row.get("кінець зміни"))
        if not shift_id or not worker_id or end is None:
            continue
        recent = row["дата"] in recent_days
        links = [url for url in row.get("посилання на фото", "").splitlines()
                 if recent and chat_id.startswith("-100") and re.fullmatch(rf"https://t\.me/c/{chat_id[4:]}/[0-9]+", url)]
        shift_days[shift_id] = row["дата"]
        details[shift_id] = {
            "id": shift_id, "worker_id": worker_id, "capture": row.get("захватка", "")[:240],
            "end": end, "report": row.get("що зроблено", "")[:700] if recent else "", "photos": links[:12], "goals": [],
        }
        try:
            answers = json.loads(row.get(SHIFT_REPORT_ANSWERS) or "[]")
        except (ValueError, TypeError):
            answers = []
        if isinstance(answers, list):
            shift_answers[shift_id] = {
                item["goal_id"]: {"status": item["status"], "note": item["note"][:GOAL_ANSWER_NOTE_LIMIT] if recent else ""}
                for item in answers if isinstance(item, dict)
                and isinstance(item.get("goal_id"), str) and item["goal_id"]
                and isinstance(item.get("status"), str) and item["status"] in GOAL_ANSWER_LABELS
                and isinstance(item.get("note"), str)
            }
    aliases = link_ledger_goal_shifts(spreadsheet, chat_id, days, plans, details, shift_days)
    if not details:
        return ([], {}) if include_archive else []
    worker_days = {}
    for item in details.values():
        dates = {shift_days.get(item["id"])}
        if item.get("start") is not None:
            dates.add(datetime.fromtimestamp(item["start"], KYIV_TZ).strftime("%d.%m.%Y"))
        for day in dates - {None}:
            worker_days.setdefault((item["worker_id"], day), []).append(item)
    seen = set()
    for row, goal in plans:
        owner = details.get(goal["shift_id"]) or aliases.get(goal["shift_id"])
        if owner is None:
            continue
        gid = goal["goal_id"]
        if gid and gid in seen:
            continue
        seen.add(gid)
        recipients = [owner]
        # One plan is shown once per participant, even when they have several shifts.
        if gid and goal["date"]:
            assigned_at = parse_sheet_datetime(row.get("створено")) or parse_sheet_datetime(row.get("початок зміни"))
            for uid in goal["participant_ids"] - {owner["worker_id"]}:
                target = select_shared_goal_shift(worker_days.get((uid, goal["date"]), []),
                                                  owner, goal, assigned_at, shift_answers)
                if target is not None:
                    recipients.append(target)
        for item in recipients:
            if len(item["goals"]) >= 20:
                continue
            detail = {
                "goal_id": gid[:80], "process": goal["process"][:100],
                "shared": len(goal["participant_ids"]) > 1,
                "title": goal["subprocess"][:700], "unit": goal["unit"][:40],
                "plan": goal["target"] if goal["target"] > 0 else None,
                "actual": goal["actual"], "percentage": goal["percentage"],
            }
            if item is not owner and detail["shared"]:
                detail.update(actual=None, percentage=None)
            completion = goal["completion"] or {}
            if completion and chat_id.startswith("-100") and (
                    item["end"] is None or shift_days.get(item["id"]) in recent_days):
                detail["completion"] = {
                    "status": goal_completion_status(goal) if completion.get("at") else None,
                    "photos": [url for url in completion["photos"] if url.startswith(f"https://t.me/c/{chat_id[4:]}/")],
                }
            answer = shift_answers.get(item["id"], {}).get(gid)
            if answer:
                detail["answer"] = answer
            item["goals"].append(detail)
    items = [item for item in details.values() if item["goals"] or not item["id"].startswith("ledger-")]
    if not include_archive:
        return items
    recent = [item for item in items if item["end"] is None or shift_days.get(item["id"]) in recent_days]
    archive = {}
    for item in items:
        if item["end"] is None or not item["goals"]:
            continue
        day = datetime.fromtimestamp(item["end"], KYIV_TZ).date().isoformat()
        titles = archive.setdefault(day, {}).setdefault(item["worker_id"], {})
        for goal in item["goals"]:
            title = goal["title"].strip()
            if title and len(titles) < 20:
                titles.setdefault(title, None)
    return recent, {day: [{"worker_id": uid, "titles": list(titles)} for uid, titles in sorted(people.items()) if titles]
                    for day, people in archive.items()}


def add_saved_shift_report_to_summary(snapshot, pending, summary):
    try:
        save_shift_report(snapshot, pending)
    except Exception as error:
        print(f"Shift report saving failed: {error}")
        return summary + "\nГодини записано. Не вдалося зберегти звіт; його можна звірити в цій гілці."
    if pending["report"]:
        summary += "\n<b>Звіт:</b> " + escape(pending["report"])
    if "goal_answers" in pending:
        summary += f"\nВідповіді за цілями: {len(pending['goal_answers'])} з {len(pending['goals'])}."
    if pending["photos"]:
        summary += f"\nФотозвіт додано: {len(pending['photos'])}."
    return summary


def closed_daily_work(spreadsheet, day, chat_id):
    """Match reports to the ledger without writing or relying on duplicate legacy headers."""
    try:
        records = get_all_records_preserving_formatted_values(spreadsheet.worksheet(SHIFT_REPORT_SHEET))
    except gspread.WorksheetNotFound:
        records = []
    reports = {}
    for row in records:
        if row.get("дата") == day and row.get("telegram_chat_id") == chat_id:
            key = row.get("shift_id") or (row.get("telegram_user_id"), row.get("кінець зміни"))
            reports[key] = row

    # Auto-closed shifts and failed report saves may have only a ledger row.
    try:
        ledger = spreadsheet.worksheet("Зміни").get_all_values()
    except gspread.WorksheetNotFound:
        ledger = []
    by_end = {(r.get("telegram_user_id"), r.get("кінець зміни")): key for key, r in reports.items()}
    for cells in ledger[1:]:
        if len(cells) < 14 or cells[0] != day or str(cells[13]).strip() != chat_id:
            continue
        worker_id, end = str(cells[12]).strip(), cells[8]
        if not worker_id or not end:
            continue
        key = by_end.get((worker_id, end), (worker_id, end))
        if len(cells) > 19 and str(cells[19]).strip().upper() == "ВИКЛЮЧИТИ":
            reports.pop(key, None)
            continue
        entry = reports.setdefault(key, {
            "telegram_user_id": worker_id, "працівник": cells[1], "захватка": cells[4], "кінець зміни": end,
        })
        entry["чистий час"] = cells[3]
        entry["початок зміни"] = cells[7]
        if len(cells) > 22 and cells[22]:
            try:
                timeline = json.loads(cells[22])
            except (ValueError, TypeError):
                continue
            worked = parse_duration(cells[3])
            if worked is not None and isinstance(timeline, dict) and valid_capture_spans(
                    timeline.get("captures"), worked, timeline.get("general_seconds")):
                entry["capture_totals"] = capture_totals(timeline["captures"])
                if timeline["general_seconds"]:
                    general = format_duration(timedelta(seconds=timeline["general_seconds"]))
                    entry["capture_totals"].append(f"{GENERAL_WORK_NAME}: {general}")
    return list(reports.values())


def daily_text_fragments(text):
    # Keep Telegram entities intact and leave room for the worker and section headings.
    text = text.strip()
    collapse = len(text) > 320 or text.count("\n") >= 5
    while text:
        end = min(len(text), 2400)
        while len(escape(text[:end], quote=False)) > 2400:
            end //= 2
        if end < len(text):
            boundary = max(text.rfind("\n", end // 2, end), text.rfind(" ", end // 2, end))
            if boundary > 0:
                end = boundary
        chunk, text = escape(text[:end], quote=False), text[end:].lstrip()
        yield f"<blockquote expandable>{chunk}</blockquote>" if collapse else chunk


def daily_work_lines(row, chat_id):
    capture = "Чистий час" if row.get("capture_totals") else (row.get("захватка") or "Без захватки")[:200]
    duration = row.get("чистий час", "")
    heading = escape(capture) + (f" · {escape(duration[:12])}" if duration else "")
    yield f"<i>{heading}</i>"
    for line in row.get("capture_totals", ()):
        yield escape(line)
    note = row.get("що зроблено", "").strip()
    figures = row.get("цілі", "").strip()
    if not note and not figures:
        yield "Звіт не подано"
    for value in (note, figures):
        yield from daily_text_fragments(value)
    links = [url for url in row.get("посилання на фото", "").splitlines()
             if chat_id.startswith("-100") and re.fullmatch(rf"https://t\.me/c/{chat_id[4:]}/[0-9]+", url)]
    details = []
    if links:
        details.append(f'<a href="{links[0]}">Фотозвіт ({len(links)})</a>')
    if row.get("прибирання"):
        details.append("Прибрано: " + escape(row["прибирання"][:50]))
    if details:
        yield " · ".join(details)


def daily_plans(spreadsheet, date_label, shift_workers, ledger_starts):
    # Goals have no chat column. Only include shifts already scoped to this report.
    try:
        rows = get_all_records_preserving_formatted_values(spreadsheet.worksheet(SHIFT_GOALS_SHEET))
    except gspread.WorksheetNotFound:
        return {}
    plans = {}
    seen = set()
    for row in rows:
        if row.get("дата") != date_label:
            continue
        if row.get("shift_id") not in shift_workers and (
                row.get("responsible_id"), row.get("початок зміни")) not in ledger_starts:
            continue
        goal = goal_record(row)
        if not goal["subprocess"] or goal["goal_id"] in seen:
            continue
        if goal["goal_id"]:
            seen.add(goal["goal_id"])
        # Older rows may identify the worker only through the original shift.
        participants = goal["participant_ids"] or {
            goal["responsible_id"] or shift_workers.get(goal["shift_id"]) or goal["creator_id"]
        }
        title = goal["capture"]
        if len(participants) > 1:
            title = " · ".join(filter(None, ("Спільний план", goal["participants"], title)))
        plan = goal["subprocess"]
        if goal["target"] > 0 and goal["process"]:
            plan += f" · {format_goal_number(goal['target'])} {goal['unit']}"
        lines = [f"<i>{escape(title[:350], quote=False)}</i>"] if title else []
        lines.extend(daily_text_fragments(plan))
        for worker_id in participants:
            plans.setdefault(worker_id, []).append(lines)
    return plans


def daily_worker_blocks(name, plans, entries):
    heading = f"\n\n────────────\n<b>{escape(name[:120])}</b>"
    block = heading
    for label, groups in (("Заплановано", plans), ("Фактично виконано", entries)):
        section = f"\n\n<b>{label}:</b>"
        prefix = section
        for lines in groups:
            for line in lines:
                if len(block) + len(prefix) + len(line) + 1 > 3800:
                    yield block
                    block, prefix = heading, section
                block += prefix + "\n" + line
                prefix = ""
            prefix = "\n"
    yield block


def daily_shift_report_parts(chat_id, day, *, include_open=False):
    chat_id = str(chat_id)
    date_label = day.strftime("%d.%m.%Y")
    spreadsheet = get_sheet()
    closed = closed_daily_work(spreadsheet, date_label, chat_id)
    shift_workers = {}
    ledger_starts = {(row["telegram_user_id"], row["початок зміни"]) for row in closed
                     if not row.get("shift_id") and row.get("telegram_user_id") and row.get("початок зміни")}
    people = {}
    submitted = 0
    for row in sorted(closed, key=lambda r: r.get("кінець зміни", "")):
        if row.get("що зроблено", "").strip() or row.get("цілі", "").strip():
            submitted += 1
        name = row.get("працівник") or "Працівник"
        worker_id = str(row.get("telegram_user_id") or name)
        if row.get("shift_id"):
            shift_workers[row["shift_id"]] = worker_id
        person = people.setdefault(worker_id, (name, []))
        person[1].append(list(daily_work_lines(row, chat_id)))
    if include_open:
        for worker_id, user in list(users.items()):
            start = user.get("shift_start_time")
            if (not user.get("shift_started") or str(user.get("shift_chat_id")) != chat_id
                    or not start or start.date() != day):
                continue
            name = (user.get("shift_worker") or {}).get("name") or user["full_name"]
            capture = (current_work_capture(user) or {}).get("name") or "Без захватки"
            if user.get("shift_id"):
                shift_workers[user["shift_id"]] = str(worker_id)
            status = "на перерві" if user.get("break_active") else "ще на зміні"
            if team_close_pending(user):
                status = f"очікується звіт · кінець о {user['pending_shift_close']['shift_end']:%H:%M}"
            people.setdefault(str(worker_id), (name, []))[1].append([f"{escape(capture[:200])} · {status}"])

    title = f"<b>Звіт за {date_label}</b>"
    if not people:
        return [title + "\nЗа цей день змін немає."]
    try:
        plans = daily_plans(spreadsheet, date_label, shift_workers, ledger_starts)
    except Exception as error:
        print(f"Daily plans unavailable: {type(error).__name__}")
        plans = None

    parts = []
    totals = (f"\nПрацівників: {len(people)} · Закрито змін: {len(closed)}\n"
              f"Зі звітом: {submitted} · Без звіту: {len(closed) - submitted}")
    digest = title + totals
    for worker_id, (name, entries) in sorted(people.items(), key=lambda item: item[1][0].casefold()):
        worker_plans = (plans.get(worker_id) or [["Ціль не вказано"]]) if plans is not None else [
            ["Плани тимчасово недоступні."]]
        for block in daily_worker_blocks(name, worker_plans, entries):
            if len(digest) + len(block) > 3900:
                parts.append(digest)
                digest = title
            digest += block
    return parts + [digest]


def show_daily_shift_report(message):
    try:
        parts = daily_shift_report_parts(message.chat.id, now_dt().date(), include_open=True)
    except Exception as error:
        print(f"Daily shift report loading failed: {error}")
        send_with_keyboard(message, "Не вдалося прочитати звіт за день.")
        return
    for part in parts:
        send_with_keyboard(message, part, parse_mode="HTML")


def format_shift_report_duration(duration):
    hours, minutes = divmod(int(duration.total_seconds()) // 60, 60)
    if not hours:
        return f"{minutes} хв"
    if not minutes:
        return f"{hours} год"
    return f"{hours} год {minutes} хв"


def shift_close_summary(user, shift_end, total_time, work_time, *, cleanup=None, goals=(), automatic=False):
    shift_start = user["shift_start_time"]
    status = "Зміну закрито автоматично" if automatic else "Зміну закрито"
    cleanup_text = "не підтверджено" if cleanup is None else ("так" if cleanup else "ні")
    capture = escape((user.get("shift_capture") or {}).get("name") or "не вказано")
    lines = [
        f"<b>{escape(user['full_name'])} · {status}</b>",
        f"<b>Відпрацьовано: {format_shift_report_duration(work_time)}</b>",
        "",
    ]
    if shift_start.date() == shift_end.date():
        lines.append(f"<b>Дата:</b> {shift_start:%d.%m.%Y}")
        shift_range = f"{shift_start:%H:%M}–{shift_end:%H:%M}"
    else:
        shift_range = f"{shift_start:%d.%m.%Y %H:%M} – {shift_end:%d.%m.%Y %H:%M}"
    if user.get("capture_spans"):
        breakdown = "\n".join(capture_totals(user["capture_spans"]))
        for team, span in zip(assist_labels(user, user["capture_spans"]), user["capture_spans"]):
            if team and span[3]:
                breakdown += f"\nЗ них допомога команді {team}: {format_duration(timedelta(seconds=span[3]))}"
        lines.append("<b>Захватки:</b>\n" + escape(breakdown if len(breakdown) <= 650 else breakdown[:650] + "…"))
    else:
        lines.append(f"<b>Захватка:</b> {capture}")
    lines.extend([
        f"<b>Зміна:</b> {shift_range} ({format_shift_report_duration(total_time)})",
        f"<b>Перерви:</b> {format_shift_report_duration(user['total_break'])}",
        f"<b>Робоче місце прибрано:</b> {cleanup_text}",
    ])
    allocation = general_work_allocation(user, shift_end, work_time)
    if allocation is not None:
        capture_time, general_time, _ = allocation
        if not user.get("capture_spans") and not is_general_work_capture(user.get("shift_capture")):
            lines.append(f"<b>Час на захватці:</b> {format_shift_report_duration(capture_time)}")
        foreman = work_windows(user, "foreman", shift_end)
        if foreman:
            duty = min(general_time, net_window_time(user, foreman))
            lines.append(f"<b>Бригадир:</b> {format_shift_report_duration(duty)}")
            general_time -= duty
        if general_time or not user.get("capture_spans"):
            lines.append(f"<b>Загальні роботи:</b> {format_shift_report_duration(general_time)}")
    if automatic:
        lines.extend(["", f"Зміну не закрили до {AUTO_SHIFT_RUN_HOUR:02d}:00."])
    if goals:
        lines.extend(["", "<b>Цілі:</b>"])
        plans = "\n".join(format_goal_progress(goal) for goal in goals)
        lines.append(escape(plan_preview(plans, 1800)))
    return "\n".join(lines)


@serialize_shift_transition
def complete_shift_close(message, actor, pending):
    subject = users.get(str(pending["subject_user_id"]))
    if not subject or not subject.get("shift_started") or (
        pending.get("shift_id") and pending["shift_id"] != subject.get("shift_id")
    ):
        actor["pending_shift_close"] = None
        send_with_keyboard(message, "Активну зміну вже завершено.")
        return
    work_time = None
    try:
        snapshot = pending.get("snapshot")
        if snapshot is None:
            snapshot = shift_close_snapshot(subject)
            total_time, work_time = calculate_shift_duration(snapshot, pending["shift_end"])
        else:
            total_time, work_time = pending["durations"]
        save_shift_to_sheet(
            message,
            snapshot,
            pending["shift_end"],
            total_time,
            work_time,
            pending["worker"],
            team_checkout=bool(pending.get("team_request")),
        )
    except ShiftLedgerConflict as error:
        send_with_markup(message, str(error), None)
        return
    except Exception as error:
        print(f"Shift closing failed: {error}")
        if work_time is not None and general_work_allocation(snapshot, pending["shift_end"], work_time) is not None:
            send_with_keyboard(message, "Зміну ще не закрито: не вдалося записати розподіл часу в таблицю.")
        send_cleanup_prompt(message, pending)
        return

    work_time_feed.record(
        snapshot, pending["worker"], end=pending["shift_end"], total=total_time, work=work_time,
    )
    summary = shift_close_summary(
        snapshot, pending["shift_end"], total_time, work_time,
        cleanup=pending["cleanup"], goals=pending["goals"],
    )
    clear_active_shift(subject)
    actor["pending_shift_close"] = None
    if pending.get("shift_id"):
        summary = add_saved_shift_report_to_summary(snapshot, pending, summary)
    send_with_keyboard(message, summary, parse_mode="HTML")


@serialize_shift_transition
def handle_shift_close_text(message, text):
    subject = users.get(str(message.from_user.id), {})
    if team_close_pending(subject) and subject["pending_shift_close"]["stage"] == "team_wait":
        # A group end freezes the time but must not turn ordinary chat into a report.
        item = subject["pending_shift_close"]
        if text != END_SHIFT_TEXT or str(message.chat.id) != item["chat_id"]:
            return False
        item["thread_id"] = message_context(message)[1]
    actor, pending = current_shift_close(message)
    if not pending:
        return False

    if text == END_SHIFT_TEXT:
        if pending.get("team_marks"):
            labels = [f"#{i:02d} {plan_preview(g['subprocess'], 100)} · {coordinator_label(mark)}"
                      for i, g in enumerate(pending["goals"], 1)
                      if (mark := pending["team_marks"].get(g["goal_id"]))]
            send_plan_text(message, "\n".join(labels))
        resume_shift_close_prompt(message, pending)
        return True

    if text == CANCEL_SHIFT_CLOSE_TEXT:
        if pending["stage"] in {"goals", "goal_note"}:
            dismiss_shift_goal_answers(message, pending)
        actor["pending_shift_close"] = None
        if pending.get("team_request"):
            work_time_feed.record(actor, pending["worker"])
        send_with_keyboard(message, "Завершення зміни скасовано. Зміна залишається відкритою.")
        return True

    if pending["stage"] in {"report", "fact", "goals", "goal_note"} and text == SKIP_SHIFT_REPORT_TEXT:
        if pending["stage"] in {"goals", "goal_note"}:
            dismiss_shift_goal_answers(message, pending)
        pending["report"] = ""
        send_cleanup_prompt(message, pending)
        return True

    if pending["stage"] == "goals":
        return False  # Answer buttons do not consume the rest of the topic's chat.

    if pending["stage"] == "goal_note":
        reply = getattr(getattr(message, "reply_to_message", None), "message_id", None)
        if (reply not in (None, pending.get("goal_answer_message"), getattr(message, "message_thread_id", None))
                or text in {STATUS_TEXT, SELECT_CAPTURE_TEXT, WHO_ON_SHIFT_TEXT, SHIFT_REPORT_TEXT,
                            START_SHIFT_TEXT, START_BREAK_TEXT, STOP_BREAK_TEXT, *FOREMAN_BUTTONS}):
            return False
        if not text or len(text) > GOAL_ANSWER_NOTE_LIMIT:
            send_shift_goal_answers_prompt(message, pending, f"До {GOAL_ANSWER_NOTE_LIMIT} символів у коментарі.")
        else:
            pending.update(stage="goals", goal_note=text)
            send_shift_goal_answers_prompt(message, pending)
        return True

    if pending["stage"] == "fact" and text == SKIP_SHIFT_FACT_TEXT:
        pending["fact_position"] += 1
        if pending["fact_position"] < len(pending["fact_indexes"]):
            send_shift_goal_fact_prompt(message, pending)
        else:
            send_shift_photo_prompt(message, pending)
        return True

    if pending["stage"] == "report":
        if not text or len(text) > 700:
            send_shift_report_prompt(message, pending, "Напишіть результат (до 700 символів).")
            return True
        indexes = pending["fact_indexes"]
        if text == SHIFT_AS_PLANNED_TEXT and indexes:
            pending["report"] = SHIFT_AS_PLANNED_TEXT
            try:
                for index in indexes:
                    goal = pending["goals"][index]
                    if goal["actual"] is None:
                        update_goal_actual(goal, goal["target"])
            except Exception as error:
                print(f"Goal actual saving failed: {error}")
                send_shift_report_prompt(message, pending, "Не вдалося зберегти факт. Спробуйте ще раз.")
                return True
        else:
            pending["report"] = text
            if len(indexes) > 1:
                pending["stage"] = "fact"
                send_shift_goal_fact_prompt(message, pending)
                return True
            if len(indexes) == 1:
                goal = pending["goals"][indexes[0]]
                measure = single_shift_measure(text)
                actual = measure[0] if measure and measure[1] == goal["unit"] else None
                if actual is None and re.fullmatch(r"\d{1,9}(?:[.,]\d{1,6})?", text):
                    actual = parse_goal_actual(text)
                if actual is None:
                    pending["stage"] = "fact"
                    send_shift_goal_fact_prompt(message, pending)
                    return True
                try:
                    update_goal_actual(goal, actual)
                except Exception as error:
                    print(f"Goal actual saving failed: {error}")
                    send_shift_report_prompt(message, pending, "Не вдалося зберегти факт. Спробуйте ще раз.")
                    return True
        send_shift_photo_prompt(message, pending)
        return True

    if pending.get("stage") == "fact":
        try:
            actual = parse_goal_actual(text)
        except ValueError as error:
            send_shift_goal_fact_prompt(message, pending, str(error))
            return True
        goal_index = pending["fact_indexes"][pending["fact_position"]]
        goal = pending["goals"][goal_index]
        try:
            update_goal_actual(goal, actual)
        except Exception as error:
            print(f"Goal actual saving failed: {error}")
            send_shift_goal_fact_prompt(message, pending, f"Не вдалося зберегти факт: {error}")
            return True
        pending["fact_position"] += 1
        if pending["fact_position"] < len(pending["fact_indexes"]):
            send_shift_goal_fact_prompt(message, pending)
        else:
            send_shift_photo_prompt(message, pending)
        return True

    if pending["stage"] in {"photo", "photo_wait"}:
        if text == SKIP_SHIFT_PHOTO_TEXT:
            send_cleanup_prompt(message, pending)
        else:
            waiting = text == ATTACH_SHIFT_PHOTO_TEXT or pending["stage"] == "photo_wait"
            send_shift_photo_prompt(message, pending, waiting=waiting)
        return True

    if pending.get("stage") == "cleanup":
        if text not in {CLEANUP_YES_TEXT, CLEANUP_NO_TEXT}:
            send_cleanup_prompt(message, pending)
            return True
        pending["cleanup"] = text == CLEANUP_YES_TEXT
        complete_shift_close(message, actor, pending)
        return True

    return False


@serialize_shift_transition
def end_shift(message, target_worker=None, operation_time=None):
    worker, subject = get_shift_subject(message, target_worker)

    if not subject["shift_started"] or subject["shift_start_time"] is None:
        send_with_keyboard(message, "Немає активної зміни для завершення.")
        return
    if subject.get("auto_close_in_progress"):
        send_with_keyboard(message, "Зміна вже закривається автоматично. Зачекайте кілька секунд.")
        return

    shift_end = operation_time or now_dt()
    if operation_time and (subject.get("foreman_started_at") or subject.get("foreman_intervals") or subject.get("capture_since")):
        last = [b for _, b in subject.get("foreman_intervals", []) + subject.get("general_work_intervals", [])]
        if subject.get("capture_since"):
            last.append(subject["capture_since"])
        last.extend(b for _, b in subject.get("dashboard_breaks", []))
        last.extend(t for t in (subject.get("foreman_started_at"), subject.get("general_work_started_at")) if t)
        if last and shift_end < max(last):
            send_with_keyboard(message, "Кінець зміни не може бути раніше за вже враховану роботу.")
            return
    if shift_end < subject["shift_start_time"]:
        send_with_keyboard(message, "Кінець зміни не може бути раніше її початку.")
        return
    if shift_end > now_dt() + timedelta(minutes=1):
        send_with_keyboard(message, "Кінець зміни не може бути в майбутньому.")
        return

    worker_id = str(worker.get("telegram_user_id") or message.from_user.id)
    actor = get_user(message.from_user.id, get_user_name(message))
    _, existing = current_shift_close(message)
    if existing is not None:
        resume_shift_close_prompt(message, existing)
        return
    if actor.get("pending_shift_close"):
        previous = actor["pending_shift_close"]
        previous_subject = users.get(previous["subject_user_id"], {})
        if previous_subject.get("shift_started") and previous_subject.get("shift_id") == previous["shift_id"]:
            send_with_keyboard(message, "Ви вже завершуєте зміну в іншій гілці.")
            return
        actor["pending_shift_close"] = None
    _, pending_for_subject = pending_close_for_shift(subject.get("shift_id"))
    if pending_for_subject:
        send_with_keyboard(message, "Цю зміну вже завершує інший працівник.")
        return
    shift_id = ensure_shift_id(subject)
    snapshot = shift_close_snapshot(subject)
    try:
        durations = calculate_shift_duration(snapshot, shift_end)
    except ValueError as error:
        send_with_keyboard(message, str(error))
        return
    try:
        goals = goals_for_active_shift(subject, worker_id)
    except Exception as error:
        print(f"Shift goals loading failed: {error}")
        goals = []

    pending = build_shift_close(message, snapshot, worker, worker_id, shift_end, durations, goals)
    subject["pending_goal"] = None
    subject["pending_capture_switch"] = None
    actor["pending_shift_close"] = pending
    resume_shift_close_prompt(message, pending)


def build_shift_close(message, snapshot, worker, worker_id, shift_end, durations, goals):
    chat_id, thread_id = message_context(message)
    shift_id = snapshot["shift_id"]
    answers = {}
    for index, goal in enumerate(goals):
        completion = goal.get("completion") or {}
        if completion.get("at") and completion["by"] == worker_id and completion["shift"] == shift_id:
            answers[index] = {"status": goal_completion_status(goal), "note": goal_actual_note(goal)}
        # The same shared result is not copied into each partner's report.
        if len(goal.get("participant_ids", ())) > 1 and (
                goal.get("responsible_id") != worker_id or goal.get("shift_id") != shift_id):
            goals[index] = dict(goal, actual=None, percentage=None, responsible_id="")
    tagged = bool(answers) or any((goal.get("goal_id") or "").startswith(GOAL_TAG_PREFIX) for goal in goals)
    pending = {
        "stage": "goals" if tagged else "report",
        "shift_id": shift_id,
        "chat_id": chat_id,
        "thread_id": thread_id,
        "subject_user_id": worker_id,
        "worker": dict(worker),
        "shift_end": shift_end,
        "durations": durations,
        "snapshot": snapshot,
        "report": "",
        "photos": [],
        "goals": goals,
        "fact_indexes": [
            index
            for index, goal in enumerate(goals)
            if goal["target"] > 0 and not goal_is_recorded(goal) and goal.get("responsible_id") == worker_id
        ],
        "fact_position": 0,
    }
    if tagged:
        pending.update(goal_position=0, goal_answers=answers)
    return pending


@serialize_shift_transition
def auto_close_overdue_shift(user_id, user):
    shift_start = user.get("shift_start_time")
    if not user.get("shift_started") or shift_start is None or user.get("auto_close_in_progress"):
        return
    due_at = (shift_start + timedelta(days=1)).replace(
        hour=AUTO_SHIFT_RUN_HOUR, minute=0, second=0, microsecond=0,
    )
    if now_dt() < due_at:
        return
    scheduled_end = shift_start.replace(
        hour=AUTO_SHIFT_END_HOUR,
        minute=0,
        second=0,
        microsecond=0,
    )
    actor, pending = pending_close_for_shift(user.get("shift_id"))
    shift_end = pending["shift_end"] if pending else max(scheduled_end, shift_start)
    worker = user.get("shift_worker") or {
        "telegram_user_id": str(user_id),
        "name": user.get("full_name", str(user_id)),
        "role": "",
        "brigade": "",
    }
    if pending:
        chat_id = int(pending["chat_id"])
        thread_id = int(pending["thread_id"]) if pending["thread_id"] else None
    else:
        chat_id = user.get("shift_chat_id")
        thread_id = user.get("shift_thread_id")

    user["auto_close_in_progress"] = True
    try:
        if pending:
            snapshot = pending["snapshot"]
            total_time, work_time = pending["durations"]
        else:
            snapshot = shift_close_snapshot(user)
            if (snapshot.get("break_active") and snapshot.get("break_start_time") is not None
                    and snapshot["break_start_time"] > shift_end):
                snapshot["break_active"] = False
                snapshot["break_start_time"] = None
                snapshot["dashboard_break_start"] = None
            total_time, work_time = calculate_shift_duration(snapshot, shift_end)
        save_shift_to_sheet(
            None,
            snapshot,
            shift_end,
            total_time,
            work_time,
            worker,
            chat_id,
            team_checkout=bool(pending and pending.get("team_request")),
        )
    except Exception:
        user["auto_close_in_progress"] = False
        raise

    work_time_feed.record(snapshot, worker, end=shift_end, total=total_time, work=work_time)
    if pending:
        summary = shift_close_summary(
            snapshot, shift_end, total_time, work_time, cleanup=pending.get("cleanup"), goals=pending["goals"],
        )
        summary += f"\nЗвіт не завершено до {AUTO_SHIFT_RUN_HOUR:02d}:00. Час закриття збережено."
    else:
        summary = shift_close_summary(snapshot, shift_end, total_time, work_time, automatic=True)
    clear_active_shift(user)
    if pending:
        actor["pending_shift_close"] = None
        summary = add_saved_shift_report_to_summary(snapshot, pending, summary)

    if chat_id is not None:
        options = {"parse_mode": "HTML"}
        if not TEAM_ACTIONS_ENABLED or str(chat_id) != str(WEATHER_CHAT_ID):
            options["reply_markup"] = main_keyboard()
        if thread_id is not None:
            options["message_thread_id"] = thread_id
        try:
            bot.send_message(chat_id, summary, **options)
        except Exception as error:
            print(f"Automatic shift closure notification failed for {user_id}: {error}")


def automatic_shift_closure_scheduler():
    """Check for previous-day shifts due for automatic closure."""
    while True:
        current = now_dt()
        for user_id, user in list(users.items()):
            shift_start = user.get("shift_start_time")
            if (
                not user.get("shift_started")
                or shift_start is None
                or shift_start.date() >= current.date()
                or user.get("auto_close_in_progress")
            ):
                continue
            try:
                auto_close_overdue_shift(user_id, user)
            except Exception as error:
                print(f"Automatic shift closure failed for {user_id}: {error}")
        time.sleep(30)


def format_money(value):
    return f"{float(value):,.2f}".replace(",", " ").replace(".", ",")


def calculation_context_matches(pending, message):
    chat_id, thread_id = message_context(message)
    return (
        str(pending.get("chat_id", "")) == chat_id
        and str(pending.get("thread_id", "")) == thread_id
    )


def calculation_cancel_keyboard():
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(CALC_CANCEL_TEXT))
    return markup


def calculation_worker_button(worker):
    if worker.get("telegram_user_id"):
        return f"{worker['name']} | {worker['telegram_user_id']}"
    return worker["name"]


def find_calculation_worker(text, workers):
    normalized = str(text or "").strip().casefold()
    for worker in workers:
        options = {worker["name"].casefold(), calculation_worker_button(worker).casefold()}
        if worker.get("telegram_user_id"):
            options.add(str(worker["telegram_user_id"]).casefold())
        if normalized in options:
            return worker
    return None


def send_calculation_worker_prompt(message, pending, error_text=""):
    workers = pending["workers"]
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for worker in workers:
        markup.row(KeyboardButton(calculation_worker_button(worker)))
    markup.row(KeyboardButton(CALC_CANCEL_TEXT))
    prefix = f"{error_text}\n\n" if error_text else ""
    send_with_markup(message, f"{prefix}Оберіть працівника:", markup)


def send_sasha_receipt_kind_prompt(message, error_text=""):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(
        KeyboardButton(CALC_SASHA_ADVANCE_TEXT),
        KeyboardButton(CALC_SASHA_SETTLEMENT_TEXT),
    )
    markup.row(KeyboardButton(CALC_CANCEL_TEXT))
    prefix = f"{error_text}\n\n" if error_text else ""
    send_with_markup(message, f"{prefix}Що передав Саша?", markup)


def send_calculation_object_prompt(message, pending, error_text=""):
    objects = pending["objects"]
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for item in objects:
        markup.row(KeyboardButton(item["name"]))
    markup.row(KeyboardButton(CALC_CANCEL_TEXT))
    prefix = f"{error_text}\n\n" if error_text else ""
    send_with_markup(message, f"{prefix}Оберіть активний об’єкт:", markup)


def send_calculation_capture_prompt(message, pending, error_text=""):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for capture in pending["captures"]:
        markup.row(KeyboardButton(capture["name"]))
    markup.row(KeyboardButton(CALC_CANCEL_TEXT))
    prefix = f"{error_text}\n\n" if error_text else ""
    send_with_markup(
        message,
        f"{prefix}Об’єкт: {pending['object']['name']}\nОберіть активну захватку:",
        markup,
    )


def send_calculation_amount_prompt(message, pending, error_text=""):
    prefix = f"{error_text}\n\n" if error_text else ""
    sign_hint = (
        "Для коригування використовуйте знак: наприклад, +500 або -300."
        if pending["operation_type"] == "Коригування"
        else "Введіть додатну суму, наприклад: 2500."
    )
    if pending.get("action") == CALC_SASHA_GAVE_TEXT:
        context = (
            f"Саша дав: {pending['receipt_kind']}\n"
            f"Об’єкт: {pending['object']['name']}\n"
            f"Захватка: {pending['capture']['name']}"
        )
    else:
        context = (
            f"Працівник: {pending['worker']['name']}\n"
            f"Об’єкт: {pending['object']['name']}\n"
            f"Захватка: {pending['capture']['name']}"
        )
    send_with_markup(
        message,
        f"{prefix}{context}\n\n{sign_hint}",
        calculation_cancel_keyboard(),
    )


def send_calculation_comment_prompt(message, pending):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(CALC_SKIP_COMMENT_TEXT))
    markup.row(KeyboardButton(CALC_CANCEL_TEXT))
    send_with_markup(message, "Додайте коментар або натисніть «Пропустити»:", markup)


def calculation_confirmation_text(pending):
    if pending.get("action") == CALC_SASHA_GAVE_TEXT:
        lines = [
            "Операція: Саша дав",
            f"Тип: {pending['receipt_kind']}",
            f"Об’єкт: {pending['object']['name']}",
            f"Захватка: {pending['capture']['name']}",
        ]
    else:
        lines = [
            f"Операція: {pending['operation_type']}",
            f"Працівник: {pending['worker']['name']}",
            f"Об’єкт: {pending['object']['name']}",
            f"Захватка: {pending['capture']['name']}",
        ]
    if pending["operation_type"] != "Закриття захватки":
        lines.append(f"Сума: {format_money(pending['amount'])} грн")
    if pending.get("action") != CALC_SASHA_GAVE_TEXT:
        lines.append(f"Коментар: {pending.get('comment') or '—'}")
    return "\n".join(lines) + "\n\nПідтвердити операцію?"


def send_calculation_confirmation(message, pending):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.row(KeyboardButton(CALC_CONFIRM_TEXT), KeyboardButton(CALC_CANCEL_TEXT))
    send_with_markup(message, calculation_confirmation_text(pending), markup)


def start_calculation_flow(message, action):
    user = get_user(message.from_user.id, get_user_name(message))
    chat_id, thread_id = message_context(message)
    pending = {"action": action, "chat_id": chat_id, "thread_id": thread_id}

    if action == CALC_SASHA_GAVE_TEXT:
        if not can_record_sasha_receipt(message.from_user.id):
            send_with_keyboard(
                message,
                "Кнопка «Саша дав» доступна тільки Андрію Резуненку та Майбі Павлу.",
            )
            return
        pending.update({
            "stage": "sasha_kind",
            "source": "Саша",
        })
        user["pending_calculation"] = pending
        send_sasha_receipt_kind_prompt(message)
        return

    if action == CALC_CLOSE_CAPTURE_TEXT:
        worker = get_worker(message.from_user.id)
        if not worker:
            send_with_keyboard(
                message,
                "Закрити захватку може зареєстрований активний працівник із Telegram ID.",
            )
            return
        objects = get_active_objects(create_if_missing=False)
        if not objects:
            send_with_keyboard(message, "У таблиці немає активних об’єктів.")
            return
        pending.update({
            "stage": "object",
            "worker": worker,
            "operation_type": "Закриття захватки",
            "objects": objects,
            "amount": 0.0,
            "comment": "Захватку закрито через бот.",
        })
        user["pending_calculation"] = pending
        send_calculation_object_prompt(message, pending)
        return

    workers = get_active_payment_workers()
    if not workers:
        send_with_keyboard(message, "У вкладці «Працівники» немає активних працівників.")
        return
    pending.update({"stage": "worker", "workers": workers})
    if action == CALC_ADVANCE_TEXT:
        pending["operation_type"] = "Аванс"
    elif action == CALC_FULL_PAYMENT_TEXT:
        pending["operation_type"] = "Повний розрахунок"
    elif action == CALC_ADJUSTMENT_TEXT:
        pending["operation_type"] = "Коригування"
    user["pending_calculation"] = pending
    send_calculation_worker_prompt(message, pending)


def show_worker_balance(message, worker):
    legacy_notice = ""
    if DAILY_PAYMENTS_ENABLED:
        spreadsheet = get_sheet()
        day = now_dt().date()
        try:
            advance, settlement, balance = daily_payments.ensure_day(
                spreadsheet, get_active_payment_workers(spreadsheet), worker, day,
            )
        except daily_payments.NoWorkerBlock:
            legacy_notice = "Окремого денного блоку ще немає. Нижче залишок за попереднім обліком.\n\n"
        else:
            send_with_keyboard(message, f"Баланс · {worker['name']} · {day:%d.%m.%Y}\n"
                               f"Аванс: {format_money(advance)} грн\n"
                               f"Розрахунок: {format_money(settlement)} грн\n"
                               f"Баланс: {format_money(balance)} грн")
            return
    summary = get_worker_financial_summary(worker)
    send_with_keyboard(
        message,
        legacy_notice + f"Баланс працівника: {worker['name']}\n\n"
        f"Початковий баланс: {format_money(summary['initial_balance'])} грн\n"
        f"Відпрацьовано: {summary['hours']:g} год\n"
        f"Ставка: {format_money(summary['rate'])} грн/год\n"
        f"Нараховано: {format_money(summary['accrued'])} грн\n"
        f"Виплачено: {format_money(summary['paid'])} грн\n"
        f"Коригування: {format_money(summary['adjustment'])} грн\n"
        f"Поточний баланс: {format_money(summary['balance'])} грн",
    )


def show_worker_payment_history(message, worker):
    if DAILY_PAYMENTS_ENABLED:
        spreadsheet = get_sheet()
        dates = daily_payments.history(spreadsheet, get_active_payment_workers(spreadsheet), worker, now_dt().date())
        if dates is not None:
            lines = [f"Історія виплат · {worker['name']}"]
            for day, entries, balance in dates:
                lines.append("")
                lines.extend(f"{day:%d.%m.%Y} · {kind} · {format_money(amount)} грн" for kind, amount in entries)
                if balance is not None:
                    lines.append(f"{day:%d.%m.%Y} · Баланс · {format_money(balance)} грн")
            if not dates:
                lines.append("Операцій і денних балансів ще немає.")
            send_plan_text(message, "\n".join(lines), keyboard=True)
            return
    summary = get_worker_financial_summary(worker)
    records = summary["payments"][-10:]
    if not records:
        send_with_keyboard(message, f"Для працівника {worker['name']} виплат ще немає.")
        return
    lines = [f"Останні операції: {worker['name']}"]
    for row in reversed(records):
        operation_type = str(get_record_value(row, {"тип операції"}) or "Операція").strip()
        paid = sheet_number(get_record_value(row, {"виплачено, грн"}))
        adjustment = sheet_number(get_record_value(row, {"коригування, грн"}))
        amount = adjustment if operation_type == "Коригування" else paid
        date = str(get_record_value(row, {"дата"}) or "—").strip()
        capture = str(get_record_value(row, {"захватка"}) or "—").strip()
        lines.append(f"• {date} | {operation_type} | {format_money(amount)} грн | {capture}")
    send_with_keyboard(message, "\n".join(lines))


def parse_calculation_amount(text, operation_type):
    normalized = str(text or "").strip().replace("\u00a0", "").replace(" ", "")
    normalized = normalized.replace("грн", "").replace("₴", "").replace(",", ".")
    if not re.fullmatch(r"[+-]?\d+(?:\.\d{1,2})?", normalized):
        raise ValueError("Введіть суму числом, не більше двох знаків після коми.")
    amount = float(normalized)
    if operation_type == "Коригування":
        if amount == 0:
            raise ValueError("Коригування не може дорівнювати нулю.")
    elif amount <= 0:
        raise ValueError("Сума повинна бути більшою за нуль.")
    return amount


def serialize_calculation(function):
    @wraps(function)
    def locked(*args, **kwargs):
        with daily_payments.LOCK:
            return function(*args, **kwargs)
    return locked


@serialize_calculation
def handle_calculations_text(message, text):
    user = get_user(message.from_user.id, get_user_name(message))
    pending = user.get("pending_calculation") or {}
    if pending and not calculation_context_matches(pending, message):
        pending = {}
    if text == CALC_LEGACY_FULL_PAYMENT_TEXT:
        text = CALC_FULL_PAYMENT_TEXT

    if text == CALC_CANCEL_TEXT:
        if pending:
            user["pending_calculation"] = None
            send_with_keyboard(message, "Операцію скасовано.")
        else:
            send_with_keyboard(message, "Активної операції немає.")
        return True

    actions = {
        CALC_ADVANCE_TEXT,
        CALC_FULL_PAYMENT_TEXT,
        CALC_ADJUSTMENT_TEXT,
        CALC_BALANCE_TEXT,
        CALC_HISTORY_TEXT,
        CALC_CLOSE_CAPTURE_TEXT,
        CALC_SASHA_GAVE_TEXT,
    }
    choosing_sasha_kind = pending.get("stage") == "sasha_kind" and text == CALC_SASHA_SETTLEMENT_TEXT
    if text in actions and not choosing_sasha_kind:
        try:
            start_calculation_flow(message, text)
        except Exception as error:
            print(f"Calculation flow start failed: {error}")
            send_with_keyboard(message, f"Не вдалося почати операцію. {error}")
        return True

    if not pending:
        send_with_keyboard(message, "Оберіть дію в меню «Розрахунки».")
        return True

    if (
        pending.get("action") == CALC_SASHA_GAVE_TEXT
        and not can_record_sasha_receipt(message.from_user.id)
    ):
        user["pending_calculation"] = None
        send_with_keyboard(
            message,
            "Кнопка «Саша дав» доступна тільки Андрію Резуненку та Майбі Павлу.",
        )
        return True

    if pending["stage"] == "sasha_kind":
        if text not in {CALC_SASHA_ADVANCE_TEXT, CALC_SASHA_SETTLEMENT_TEXT}:
            send_sasha_receipt_kind_prompt(message, "Оберіть «Аванс» або «Розрахунок».")
            return True
        objects = get_active_objects(create_if_missing=False)
        if not objects:
            user["pending_calculation"] = None
            send_with_keyboard(message, "У таблиці немає активних об’єктів.")
            return True
        pending.update({
            "stage": "object",
            "receipt_kind": text,
            "operation_type": f"Саша дав — {text}",
            "objects": objects,
        })
        send_calculation_object_prompt(message, pending)
        return True

    if pending["stage"] == "worker":
        worker = find_calculation_worker(text, pending["workers"])
        if not worker:
            send_calculation_worker_prompt(message, pending, "Працівника не знайдено.")
            return True
        pending["worker"] = worker
        if pending["action"] == CALC_BALANCE_TEXT:
            user["pending_calculation"] = None
            try:
                show_worker_balance(message, worker)
            except Exception as error:
                print(f"Worker balance failed: {error}")
                send_with_keyboard(message, f"Не вдалося розрахувати баланс. {error}")
            return True
        if pending["action"] == CALC_HISTORY_TEXT:
            user["pending_calculation"] = None
            try:
                show_worker_payment_history(message, worker)
            except Exception as error:
                print(f"Worker payment history failed: {error}")
                send_with_keyboard(message, f"Не вдалося отримати історію. {error}")
            return True
        objects = get_active_objects(create_if_missing=False)
        if not objects:
            user["pending_calculation"] = None
            send_with_keyboard(message, "У таблиці немає активних об’єктів.")
            return True
        pending.update({"stage": "object", "objects": objects})
        send_calculation_object_prompt(message, pending)
        return True

    if pending["stage"] == "object":
        selected = next(
            (item for item in pending["objects"] if item["name"].casefold() == text.casefold()),
            None,
        )
        if not selected:
            send_calculation_object_prompt(message, pending, "Об’єкт не знайдено.")
            return True
        captures = get_active_captures_for_object(selected["name"])
        if not captures:
            send_calculation_object_prompt(
                message,
                pending,
                f"Для об’єкта «{selected['name']}» немає активних захваток.",
            )
            return True
        pending.update({"stage": "capture", "object": selected, "captures": captures})
        send_calculation_capture_prompt(message, pending)
        return True

    if pending["stage"] == "capture":
        capture = next(
            (item for item in pending["captures"] if item["name"].casefold() == text.casefold()),
            None,
        )
        if not capture:
            send_calculation_capture_prompt(message, pending, "Захватку не знайдено.")
            return True
        pending["capture"] = capture
        if pending["operation_type"] == "Закриття захватки":
            pending["stage"] = "confirm"
            send_calculation_confirmation(message, pending)
        else:
            pending["stage"] = "amount"
            send_calculation_amount_prompt(message, pending)
        return True

    if pending["stage"] == "amount":
        try:
            pending["amount"] = parse_calculation_amount(text, pending["operation_type"])
        except ValueError as error:
            send_calculation_amount_prompt(message, pending, str(error))
            return True
        if pending.get("action") == CALC_SASHA_GAVE_TEXT:
            pending["comment"] = ""
            pending["stage"] = "confirm"
            send_calculation_confirmation(message, pending)
        else:
            pending["stage"] = "comment"
            send_calculation_comment_prompt(message, pending)
        return True

    if pending["stage"] == "comment":
        pending["comment"] = "" if text == CALC_SKIP_COMMENT_TEXT else text
        pending["stage"] = "confirm"
        send_calculation_confirmation(message, pending)
        return True

    if pending["stage"] == "confirm":
        if text != CALC_CONFIRM_TEXT:
            send_calculation_confirmation(message, pending)
            return True
        try:
            operation = {
                "worker": pending.get("worker"),
                "amount": pending.get("amount", 0.0),
                "comment": pending.get("comment", ""),
                "type": pending["operation_type"],
                "source": pending.get("source", ""),
                "object": pending["object"],
                "capture": pending["capture"],
                "capture_status": (
                    "Закрита"
                    if pending["operation_type"] == "Закриття захватки"
                    else (
                        "Не застосовується"
                        if pending.get("action") == CALC_SASHA_GAVE_TEXT
                        else "Відкрита"
                    )
                ),
            }
            if DAILY_PAYMENTS_ENABLED and not operation["source"] and operation["type"] in {"Аванс", "Повний розрахунок"}:
                operation["daily_day"] = pending.setdefault("daily_day", now_dt().date())
                operation["daily_id"] = pending.setdefault("daily_id", uuid4())
            if pending["operation_type"] == "Закриття захватки":
                if not pending.get("payment_saved"):
                    append_payment_operation(message, operation)
                    pending["payment_saved"] = True
                deactivate_capture(pending["capture"])
            else:
                append_payment_operation(message, operation)
        except Exception as error:
            print(f"Calculation operation saving failed: {error}")
            send_with_markup(
                message,
                f"Не вдалося записати операцію. {error}",
                calculation_cancel_keyboard(),
            )
            return True
        user["pending_calculation"] = None
        amount_line = (
            ""
            if pending["operation_type"] == "Закриття захватки"
            else f"\nСума: {format_money(pending['amount'])} грн"
        )
        if pending.get("action") == CALC_SASHA_GAVE_TEXT:
            result_text = (
                f"Записано: Саша дав — {pending['receipt_kind']}\n"
                f"Об’єкт: {pending['object']['name']}\n"
                f"Захватка: {pending['capture']['name']}{amount_line}"
            )
        else:
            display_type = "Розрахунок" if pending["operation_type"] == "Повний розрахунок" else pending["operation_type"]
            result_text = (
                f"Записано: {display_type}\n"
                f"Працівник: {pending['worker']['name']}\n"
                f"Об’єкт: {pending['object']['name']}\n"
                f"Захватка: {pending['capture']['name']}{amount_line}"
            )
        if operation.get("daily_linked") is False:
            result_text += "\nЗапис лише в «Виплати»: у працівника ще немає денного блоку."
        send_with_keyboard(message, result_text)
        return True

    return True


@bot.message_handler(commands=["calculations", "rozrahunky"])
def calculations_command(message):
    user = get_user(message.from_user.id, get_user_name(message))
    chat_id, thread_id = message_context(message)
    user["calculations_context"] = {"chat_id": chat_id, "thread_id": thread_id}
    user["pending_calculation"] = None
    send_with_markup(
        message,
        "Меню «Розрахунки» активовано в цій гілці.",
        calculations_keyboard(message.from_user.id),
    )


def add_worker_link(message):
    if not DAILY_PAYMENTS_ENABLED or not is_bot_topic(message) or not foreman_context(message):
        return
    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton(ADD_WORKER_TEXT, url=f"https://t.me/{BOT_USERNAME}?start=add_worker"))
    send_with_markup(message, "Анкета відкриється в особистому чаті.", markup)


def send_worker_setup(message, prompt, choices=()):
    markup = ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    for choice in choices:
        markup.row(KeyboardButton(choice))
    markup.row(KeyboardButton(ADD_WORKER_CANCEL))
    send_with_markup(message, prompt, markup)


def start_worker_setup(message):
    if not DAILY_PAYMENTS_ENABLED or message.chat.type != "private" or not foreman_context(message):
        return
    owner = get_user(message.from_user.id, get_user_name(message))
    owner["worker_setup"] = {"stage": "identity", "expires": now_dt() + timedelta(minutes=20)}
    send_worker_setup(message, "Введіть ім’я працівника й Telegram ID: Ім’я | 123456789")


@serialize_calculation
def handle_worker_setup(message, text):
    if not DAILY_PAYMENTS_ENABLED or message.chat.type != "private" or not foreman_context(message):
        return False
    owner = users.get(str(message.from_user.id), {})
    draft = owner.get("worker_setup")
    if not draft:
        return False
    if text == ADD_WORKER_CANCEL or now_dt() >= draft["expires"]:
        owner.pop("worker_setup", None)
        send_with_keyboard(message, "Працівника не додано.")
        return True
    stage = draft["stage"]
    if stage == "identity":
        name, separator, uid = (part.strip() for part in text.partition("|"))
        if not separator or not re.fullmatch(r"[^\d\n\r|=+@<>]{2,80}", name) or not re.fullmatch(r"[1-9][0-9]{0,19}", uid):
            send_worker_setup(message, "Введіть ім’я і числовий Telegram ID через |.")
            return True
        draft.update(name=name, telegram_user_id=uid, stage="role")
        send_worker_setup(message, "Оберіть статус працівника.", daily_payments.ROLES)
        return True
    if stage == "role":
        if text not in daily_payments.ROLES:
            send_worker_setup(message, "Оберіть статус працівника кнопкою.", daily_payments.ROLES)
            return True
        draft["role"] = text
        if text == "Підсобник":
            draft["stage"] = "rate"
            send_worker_setup(message, "Введіть тариф підсобника у грн/год.")
            return True
        if text == "Молодший майстер":
            draft["stage"] = "shares"
            send_worker_setup(message, "Введіть два відсотки: частка майстра, потім фонд інструментів. Наприклад: 70 10.")
            return True
    elif stage == "rate":
        try:
            rate = parse_calculation_amount(text, "Аванс")
            if rate > 100_000:
                raise ValueError("Перевірте тариф.")
            draft["rate"] = rate
        except ValueError:
            send_worker_setup(message, "Введіть додатний тариф у грн/год.")
            return True
    elif stage == "shares":
        match = re.fullmatch(r"([0-9]{1,3}(?:[.,][0-9]{1,2})?)\s+([0-9]{1,3}(?:[.,][0-9]{1,2})?)", text)
        share, fund = (float(part.replace(",", ".")) for part in match.groups()) if match else (0, 0)
        if not share or round(share * 100) + round(fund * 100) > 10_000:
            send_worker_setup(message, "Введіть частку та фонд через пробіл. Разом не більше 100%.")
            return True
        draft.update(share=share, fund=fund)
    elif stage == "confirm":
        if text != ADD_WORKER_CONFIRM:
            send_worker_setup(message, "Підтвердьте додавання або скасуйте.", [ADD_WORKER_CONFIRM])
            return True
        try:
            daily_payments.add_worker(get_sheet(), draft, now_dt().date())
        except ValueError as error:
            send_worker_setup(message, str(error), [ADD_WORKER_CONFIRM])
            return True
        except Exception as error:
            print(f"Worker onboarding not confirmed: {type(error).__name__}")
            send_worker_setup(message, "Не вдалося підтвердити запис. Звірте довідник перед повтором.", [ADD_WORKER_CONFIRM])
            return True
        owner.pop("worker_setup", None)
        send_with_keyboard(message, f"Додано: {draft['name']} · {draft['role']}. Блок розрахунків створено.")
        return True
    draft["stage"] = "confirm"
    details = f"{draft['name']} · {draft['role']}"
    if "rate" in draft:
        details += f"\nТариф: {format_money(draft['rate'])} грн/год"
    if "share" in draft:
        details += f"\nЧастка: {draft['share']:g}% · Фонд інструментів: {draft['fund']:g}%"
    send_worker_setup(message, details + "\n\nЗберегти працівника й створити його блок?", [ADD_WORKER_CONFIRM])
    return True


@bot.message_handler(commands=["start"])
def start_command(message):
    if is_general_work_topic(message):
        general_work_menu(message)
        return
    command = (message.text or "").split(maxsplit=1)
    if len(command) > 1 and command[1] == "add_worker":
        start_worker_setup(message)
        return
    if len(command) > 1 and command[1] == "brigadir":
        foreman_command(message)
        return
    if len(command) > 1 and command[1] == "work_time" and message.chat.type == "private":
        work_time_dashboard_command(message)
        return

    if is_calculations_topic(message):
        send_with_keyboard(message, "Ви у гілці «Розрахунки». Оберіть потрібну дію.")
        return
    if is_materials_topic(message):
        send_with_keyboard(
            message,
            "Ви у гілці «Матеріали». Напишіть матеріал і кількість, наприклад: «5 кутиків». "
            "Будь-який такий запис означає видачу матеріалу.",
        )
        return

    full_name = get_user_name(message)
    get_user(message.from_user.id, full_name)

    send_with_keyboard(
        message,
        f"Вітаю, {full_name}.\n\n"
        "Використовуйте кнопки нижче або команди:\n"
        "/work - початок зміни\n"
        "/break - почати перерву\n"
        "/stop_break - завершити перерву\n"
        "/stop - кінець зміни\n"
        "/status - мій статус",
    )


@bot.message_handler(commands=["dashboard"])
def work_time_dashboard_command(message):
    if message.chat.type != "private":
        if is_bot_topic(message):
            send_work_time_dashboard_shortcut(message)
        return
    if not work_time_feed.enabled or str(message.from_user.id) not in manager_ids():
        send_with_keyboard(message, "Доступ до дашборда не налаштовано для цього акаунта.")
        return
    try:
        link = work_time_feed.manager_link(message.from_user.id)
    except Exception as error:
        print(f"Work-time login unavailable: {type(error).__name__}")
        link = None
    if not link:
        send_with_keyboard(message, "Дашборд тимчасово недоступний.")
        return
    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton(WORK_TIME_TEXT, url=link))
    send_with_markup(message, "Посилання для входу діє 5 хвилин і відкривається один раз.", markup)


def send_work_time_dashboard_shortcut(message):
    if not work_time_feed.public_url.startswith("https://"):
        send_with_keyboard(message, "Дашборд поки недоступний.")
        return
    url = f"{work_time_feed.public_url}/work-time"
    share_token = os.getenv("WORK_TIME_SHARE_TOKEN", "")
    if token_shape(share_token):
        url += f"#share={share_token}"
    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton("Відкрити дашборд", url=url))
    send_with_markup(message, "Робочий час · Well Place 2", markup)


@bot.message_handler(commands=["work"])
def work_command(message):
    if is_materials_topic(message):
        handle_materials_text(message, MATERIALS_TEXT)
        return
    start_shift(message)


@bot.message_handler(commands=["general_work"])
def general_work_command(message):
    if is_general_work_topic(message):
        general_work_menu(message)
    else:
        send_with_keyboard(message, "Відкрийте гілку «Загальні роботи».")


@bot.message_handler(commands=["break"])
def break_command(message):
    if is_materials_topic(message):
        handle_materials_text(message, MATERIALS_TEXT)
        return
    start_break(message)


@bot.message_handler(commands=["stop_break"])
def stop_break_command(message):
    if is_materials_topic(message):
        handle_materials_text(message, MATERIALS_TEXT)
        return
    stop_break(message)


@bot.message_handler(commands=["stop"])
def stop_command(message):
    if is_materials_topic(message):
        handle_materials_text(message, MATERIALS_TEXT)
        return
    end_shift(message)


@bot.message_handler(commands=["status"])
def status_command(message):
    if is_materials_topic(message):
        handle_materials_text(message, MATERIALS_TEXT)
        return
    show_status(message)


@bot.message_handler(content_types=["photo"])
def handle_photo(message):
    if is_materials_topic(message):
        user = get_user(message.from_user.id, get_user_name(message))
        pending = user.get("pending_material") or {}
        if pending.get("kind") == "defect_photo":
            handle_defect_photo(message, pending)
            return
        if pending.get("kind") in {"defect_input", "defect_choice"}:
            send_defect_material_prompt(message, "Спочатку введіть матеріал і кількість.")
            return
        if pending.get("kind") == "defect_confirm":
            send_with_keyboard(message, "Фото вже додано. Підтвердьте дефектний акт кнопкою або скасуйте його.")
            return
    elif handle_goal_completion_photo(message) or handle_shift_report_photo(message):
        return
    handle_invoice_photo(message)


def team_work_topic(message):
    return (message.chat.id == WEATHER_CHAT_ID and getattr(message, "message_thread_id", None) is not None
            and not any(check(message) for check in (is_events_topic, is_bot_topic, is_materials_topic,
                                                     is_calculations_topic, is_general_work_topic)))


def team_allowed(message):
    return (TEAM_ACTIONS_ENABLED and team_work_topic(message) and foreman_context(message)
            and not getattr(message.from_user, "is_bot", False))


def team_context(message):
    return (str(message.from_user.id), *message_context(message))


def team_directory(message, now):
    workers = get_active_workers()
    by_id = {str(w["telegram_user_id"]): w for w in workers}
    if len(workers) != len(by_id) or str(message.from_user.id) not in by_id:
        raise ValueError("Перевірте довідник працівників")
    menu = team_menu.TeamMenu(team_context(message), team_allowed(message), workers,
                              team_menu.weekly_changes(now.date()), get_active_captures(), now)
    return menu, by_id


def team_subjects(form, now, *, check_start=False):
    subjects = {}
    saved = None
    for name in form.selected:
        uid = form.ids.get(name)
        if not uid:
            continue
        subject = dict(users.get(uid, {}))
        switch = subject.get("pending_capture_switch")
        if switch and switch.get("expires") and switch["expires"] <= now:
            subject["pending_capture_switch"] = None
        goal = subject.get("pending_goal") or {}
        if goal.get("stage") in {"home", "review", "result_list", "result_card"} or (
                goal.get("expires") and goal["expires"] <= now and not goal.get("result_album")):
            subject["pending_goal"] = None  # Opening or reviewing a saved goal is not unfinished work.
        # A delegate can hold the start/close request in their own conversation.
        if (pending_close_for_shift(subject.get("shift_id"))[1] or
                any((actor.get("pending_shift_start") or {}).get("subject_user_id") == uid
                    for actor in list(users.values()))):
            subject["pending_shift_close"] = True
        if (form.action == "start" and not form.target and not subject.get("selected_capture")
                and not subject.get("shift_started")):
            if saved is None:
                saved = get_sheet().worksheet("Працівники").get_all_values()
            subject["selected_capture"] = worker_capture(worker_sheet_row(saved, uid)[1])
        subjects[uid] = subject
    if form.action == "start" and check_start:
        values = get_sheet().worksheet("Зміни").get_all_values()
        form.last_closed = team_menu.last_closures(values, subjects, now, parse_sheet_datetime)
    return subjects


def team_goal_review(message, closings, records):
    """Keep team assessments separate from individual answers and measurements."""
    actor = str(message.from_user.id)
    counts = {}
    for row in records:
        gid = row["goal_id"]
        counts[gid] = counts.get(gid, 0) + 1
    grouped = {}
    for uid, pending in closings.items():
        for goal in pending["goals"]:
            gid = goal["goal_id"]
            if (gid and counts[gid] == 1 and len(goal["participant_ids"]) > 1
                    and uid in goal["participant_ids"]):
                grouped.setdefault(gid, []).append((uid, pending, goal))
    questions = []
    for gid, members in grouped.items():
        goal = members[0][2]
        completion = goal.get("completion")
        if completion is None:
            continue
        if goal_is_recorded(goal):
            # Only carry forward a verified mark from this coordinator's shift.
            if (completion.get("by") == actor and actor in goal["participant_ids"]
                    and completion.get("shift") == users.get(actor, {}).get("shift_id")
                    and goal["status"] in (GOAL_ANSWER_LABELS["done"], GOAL_ANSWER_LABELS["partial"])):
                for _, pending, _ in members:
                    pending.setdefault("team_marks", {})[gid] = dict(
                        by=actor, at=completion["at"], status=goal_completion_status(goal), source="completion")
            continue
        questions.append((gid, goal["subprocess"], tuple(
            (uid, pending["shift_id"], pending["worker"]["name"]) for uid, pending, _ in members)))
    if questions:
        review = dict(context=team_context(message), questions=questions, created=now_dt(),
                      request=next(iter(closings.values()))["team_request"])
        for pending in closings.values():
            pending["team_review"] = review
        return review


def show_team_goal(message, review):
    gid, title, members = review["questions"][0]
    token = uuid4().hex[:16]
    names = ", ".join(name for _, _, name in members)
    text = (f"Спільна ціль · {plan_preview(title, 900)}\nУчасники: {names[:1600]}\n"
            "Оцінка координатора для цих учасників. Особисті відповіді залишаються окремими.")
    rows = [[(GOAL_ANSWER_LABELS[k], f"tgmark:{token}:{k}") for k in ("done", "partial")],
            [(GOAL_ANSWER_LABELS["no"], f"tgmark:{token}:no"), ("Пропустити", f"tgmark:{token}:skip")]]
    sent = send_with_markup(message, text, goal_inline_markup(rows))
    review.update(token=token, prompt=sent.message_id)


@bot.callback_query_handler(func=lambda call: str(getattr(call, "data", "")).startswith("tgmark:"))
@serialize_shift_transition
def mark_team_goal(call):
    prompt = getattr(call, "message", None)
    parts = call.data.split(":")
    if not prompt or len(parts) != 3 or parts[2] not in ("done", "partial", "no", "skip"):
        bot.answer_callback_query(call.id, "Недоступно.")
        return
    _, token, status = parts
    message = SimpleNamespace(chat=prompt.chat, from_user=call.from_user, message_id=prompt.message_id,
                              message_thread_id=getattr(prompt, "message_thread_id", None))
    review = next((r for u in list(users.values())
                   if (r := (u.get("pending_shift_close") or {}).get("team_review"))
                   and r.get("token") == token), None)
    if (not review or not team_allowed(message) or review["context"] != team_context(message)
            or review["prompt"] != prompt.message_id or now_dt() - review["created"] >= timedelta(minutes=10)):
        bot.answer_callback_query(call.id, "Недоступна або застаріла кнопка.")
        return
    gid, title, members = review["questions"][0]
    targets = []
    for uid, sid, _ in members:
        u = users.get(uid, {})
        item = u.get("pending_shift_close") or {}
        if (item.get("team_review") is review and item.get("team_request") == review["request"]
                and u.get("shift_id") == item.get("shift_id") == sid and item["stage"] == "team_wait"):
            targets.append(item)
    if status == "skip":
        notice = "Пропущено без оцінки."
    elif len(targets) != len(members):
        notice = "Хтось уже почав звіт або змінив стан. Оцінку не застосовано нікому."
    else:
        mark = dict(by=str(call.from_user.id), at=format_datetime(now_dt()), status=status, source="team_end")
        for item in targets:
            item.setdefault("team_marks", {})[gid] = mark.copy()
        notice = f"Оцінка координатора — {GOAL_ANSWER_LABELS[status]} · {len(targets)} учасн."
    review.pop("token")
    review["questions"].pop(0)
    bot.answer_callback_query(call.id, notice)
    try:
        bot.edit_message_text(f"{plan_preview(title, 900)}\n{notice}", chat_id=message.chat.id,
                              message_id=prompt.message_id, reply_markup=None)
    finally:
        if review["questions"]:
            show_team_goal(message, review)


def team_apply(message, draft, workers):
    action, when = draft.action, draft.when
    ids = [uid for uid, _, _ in draft.eligible]
    shift_ids = {uid: sid or f"shift-{when:%Y%m%d%H%M%S}-{uuid4().hex[:8]}" for uid, sid, _ in draft.eligible}
    if len(ids) != len(set(ids)) or len(set(shift_ids.values())) != len(ids):
        raise ValueError("Повторний запис працівника або зміни")
    subjects = {uid: get_user(uid, workers[uid]["name"], restore=False) for uid in ids}
    closings = {}
    if action == "end":
        # Prepare all snapshots before attaching any of them to an individual.
        records = load_shift_goal_records()[1]
        for uid in ids:
            snapshot = shift_close_snapshot(subjects[uid])
            durations = calculate_shift_duration(snapshot, when)
            goals = goals_for_active_shift(subjects[uid], uid, records)
            item = build_shift_close(message, snapshot, workers[uid], uid, when, durations, goals)
            item.update(stage="team_wait", team_request=draft.request_id)
            closings[uid] = item
        review = team_goal_review(message, closings, records)

    goal_payload = None
    if draft.goal:
        # Expand only the goal audience. The execution loop still uses draft.eligible.
        ids = ids + list(draft.goal_existing)
        if len(set(ids)) != len(ids):
            raise ValueError("Повторний учасник цілі")
        for uid in draft.goal_existing:
            subjects[uid] = users[uid]
            shift_ids[uid] = users[uid]["shift_id"]
        actor_id = str(message.from_user.id)
        lead = actor_id if actor_id in ids else ids[0]
        start = when if action == "start" and lead not in draft.goal_existing else subjects[lead]["shift_start_time"]
        if action != "start" and any(subjects[uid]["shift_start_time"].date() != start.date() for uid in ids):
            raise ValueError("Різні дати зміни")
        captures = [area if action == "start" else current_work_capture(subjects[uid])
                    for uid, _, area in draft.eligible]
        captures.extend(current_work_capture(subjects[uid]) for uid in draft.goal_existing)
        projects = {(c or {}).get("project", "") for c in captures}
        capture = (captures[0] or {}) if all(c == captures[0] for c in captures) else (
            {"project": next(iter(projects))} if len(projects) == 1 else {}
        )
        goal_payload = {
            "shift_id": shift_ids[lead], "shift_start": start, "capture": capture,
            "creator_id": actor_id, "creator_name": workers[actor_id]["name"],
            "goal_type": "team" if len(ids) > 1 else "personal",
            "responsible_id": lead, "responsible_name": workers[lead]["name"],
            "selected_participant_ids": set(ids), "team_candidates": [workers[uid] for uid in ids],
            "process": "", "category": "", "subprocess": draft.goal, "target": "", "unit": "", "tagged": True,
        }
        append_shift_goal(message, goal_payload, value_input_option="RAW")

    applied, skipped = [], list(draft.skipped)
    for uid, _, area in draft.eligible:
        user, worker = subjects[uid], workers[uid]
        name = worker["name"]
        if action == "start":
            activate_shift(message, user, worker, area, when, shift_ids[uid], notify=False)
        elif action == "end":
            user["pending_shift_close"] = closings[uid]
            work_time_feed.record(user, worker)
        elif action == "pause":
            begin_break(user, worker, when)
        elif action == "resume":
            finish_break(user, worker, when)
        elif action in ("capture", "return"):
            problem = capture_switch_problem(user, area)
            if problem:
                skipped.append((name, problem))
                continue
            if not draft.help_team and action != "return":
                try:
                    persist_selected_capture(uid, area)
                except Exception as error:
                    print(f"Team capture save failed: {type(error).__name__}")
                    skipped.append((name, "перехід не виконано, перевірте збережену захватку"))
                    continue
                user.update(selected_capture=dict(area), selected_capture_loaded=True)
            switch_active_capture(user, area, when, help_team=draft.help_team)
            if action == "return":
                user["selected_capture"] = dict(area)
        elif action in ("general", "back"):
            mode = "start" if action == "general" else "end"
            problem = general_work_problem(user, mode)
            if problem:
                skipped.append((name, problem))
                continue
            change_general_work(user, mode, when)
        elif action != "goal":
            raise ValueError("Невідома дія")
        label = current_work_capture(user)["name"] if action in ("start", "capture", "return", "back") else ""
        applied.append(f"{name} · {label}" if label else name)
    title = "Час завершення зафіксовано" if action == "end" else team_menu.ACTIONS[action]
    if draft.help_team:
        title = "Допомога команді " + draft.help_team
    lines = [f"{title} · {when:%H:%M} · {len(applied)} з {len(applied) + len(skipped)}", *applied]
    if draft.goal:
        lines.append(f"Ціль збережено: {plan_preview(draft.goal, 320)}\nУчасників цілі — {len(ids)}")
    if action == "end":
        if review:
            try:
                show_team_goal(message, review)
                lines.append("Координатор може оцінити спільні цілі протягом 10 хв до початку особистих звітів.")
            except Exception:
                lines.append("Меню оцінок недоступне. Час зафіксовано, особисті звіти доступні.")
        lines.append("Кожен натискає «Кінець зміни» й здає свій звіт. Час не зміниться.")
    if skipped:
        lines.append("\nБез повторного старту:" if action == "start" and draft.goal_existing else "\nПропущено:")
        lines.extend(f"{name}: {reason}" for name, reason in skipped)
    if goal_payload:
        actor = get_user(message.from_user.id, workers[actor_id]["name"], restore=False)
        try:
            pending = actor.get("pending_goal") or {}
            if not pending or pending.get("stage") in {"review", "home", "result_list", "result_card"}:
                continue_goal_list(message, actor, goal_payload)
        except Exception as error:
            print(f"Team goal list display failed: {type(error).__name__}")
    return "\n".join(lines)


def team_render(message, form, text, *, fresh=False):
    markup = form.markup(telebot.types) if form.stage != "done" else None
    heading, sep, body = text.partition("\n")
    formatted = f"<b>{escape(heading)}</b>" + sep + escape(body)
    question = form.question()
    if question:
        formatted += f"\n\n<b>{escape(question)}</b>"
    old_id = form.prompt_id
    if old_id and not fresh:
        try:
            bot.edit_message_text(formatted, chat_id=message.chat.id, message_id=old_id, reply_markup=markup,
                                  parse_mode="HTML")
            return
        except Exception as error:
            print(f"Team prompt edit failed: {type(error).__name__}")
    form.prompt_id = send_with_markup(message, formatted, markup, parse_mode="HTML").message_id
    if old_id:
        try:
            bot.edit_message_reply_markup(chat_id=message.chat.id, message_id=old_id, reply_markup=None)
        except Exception:
            pass  # The previous ID is no longer accepted.


def expire_team_form(message, form, now):
    if now.date() == form.created.date() and now - form.created < timedelta(minutes=10):
        return False
    team_forms.pop(form.context, None)
    form.stage = "done"
    team_render(message, form, "Час вибору минув. Натисніть «ЗА КОМАНДУ» ще раз.")
    return True


def team_step(message, form, *, callback=None, reply=None):
    now = now_dt()
    context = team_context(message)
    if (not team_allowed(message) or context != form.context
            or team_forms.get(context) is not form):
        return
    if expire_team_form(message, form, now):
        return
    previous = form.stage
    commit = callback == form.key + "now" or (callback or "").startswith(form.key + "help") or (reply is not None and (
        previous == "manual" or previous == "text" and form.action == "goal"))
    try:
        subjects = team_subjects(form, now, check_start=commit) if previous in ("text", "manual", "time") else {}
        if commit:
            current, workers = team_directory(message, now)
            if (current.groups != form.groups or current.ids != form.ids or current.primary != form.primary
                    or current.captures != form.captures
                    or team_menu.selection_state(form, subjects, form.last_closed) != form.intent):
                team_forms.pop(context)
                form.stage = "done"
                team_render(message, form, "Склад, захватки або стан зміни змінилися. Оберіть команду повторно.")
                return
        try:
            draft = form.handle(context, True, now, subjects, form.last_closed, callback=callback, reply=reply)
        except ValueError as error:
            send_with_markup(message, str(error), None)
            return
        if form.stage == "done":
            # Consume the nonce before any external write, even if delivery later fails.
            team_forms.pop(context)
            if draft is None:
                result = "Командну дію скасовано."
            elif now_dt().date() != now.date() or now_dt() - form.created >= timedelta(minutes=10):
                result = "Час вибору минув. Відкрийте нове меню."
            else:
                result = team_apply(message, draft, workers)
        else:
            if form.stage == "people":
                form.return_available = any(users.get(form.ids.get(n), {}).get("assistance") for n in form.selected)
            if form.stage in ("time", "manual", "text"):
                subjects = team_subjects(form, now, check_start=previous == "area")
                form.intent = team_menu.selection_state(form, subjects, form.last_closed)
            result = form.prompt(now, subjects, form.last_closed)
            if draft is not None:
                result = "Не застосовано:\n" + "\n".join(f"{n}: {r}" for n, r in draft.skipped) + "\n\n" + result
    except Exception as error:
        print(f"Team operation stopped: {type(error).__name__}")
        team_forms.pop(context, None)
        form.stage = "done"
        result = "Не вдалося підтвердити командну дію. Перевірте «Хто на зміні» та цілі перед повтором."
    team_render(message, form, result, fresh=form.stage in ("manual", "text") and form.stage != previous)


@bot.callback_query_handler(func=lambda call: str(getattr(call, "data", "")).startswith("tm:"))
@serialize_shift_transition
def team_callback(call):
    prompt = getattr(call, "message", None)
    if not prompt or not getattr(prompt, "chat", None):
        bot.answer_callback_query(call.id, "Меню недоступне.")
        return
    message = SimpleNamespace(chat=prompt.chat, from_user=call.from_user, message_id=prompt.message_id,
                              message_thread_id=getattr(prompt, "message_thread_id", None))
    form = team_forms.get(team_context(message))
    if (not team_allowed(message) or not form or form.prompt_id != prompt.message_id
            or not call.data.startswith(form.key)):
        bot.answer_callback_query(call.id, "Це не ваше меню або кнопка вже неактивна.", show_alert=True)
        return
    bot.answer_callback_query(call.id)
    team_step(message, form, callback=call.data)


TEAM_KEYBOARD_ACTIONS = {
    START_SHIFT_TEXT: "start", END_SHIFT_TEXT: "end",
    START_BREAK_TEXT: "pause", STOP_BREAK_TEXT: "resume",
    SELECT_CAPTURE_TEXT: "capture", SHIFT_GOAL_TEXT: "goal",
}


@serialize_shift_transition
def team_text(message, text):
    if not team_work_topic(message):
        return False
    context = team_context(message)
    parent = getattr(message, "reply_to_message", None)
    parent_id = getattr(parent, "message_id", None)
    form = team_forms.get(context)
    if text != team_menu.BUTTON and form and form.prompt_id and team_allowed(message):
        action = TEAM_KEYBOARD_ACTIONS.get(text)
        if action:
            # The lower keyboard sends personal labels even while the inline team menu is open.
            if form.stage == "people" and form.selected:
                team_step(message, form, callback=form.key + action)
            elif not expire_team_form(message, form, now_dt()):
                if form.action == action and form.stage in ("time", "manual", "text", "area"):
                    hint = "За команду: " + (form.question() or "Оберіть захватку в командному меню.")
                elif form.stage in ("team", "people"):
                    hint = "Оберіть людей у меню «ЗА КОМАНДУ» або скасуйте його для особистої дії."
                else:
                    hint = "Завершіть поточну командну дію або натисніть «Назад» чи «Скасувати» в її меню."
                send_with_markup(message, hint, None)
            return True
        direct_reply = parent_id == form.prompt_id
        plain = parent_id in (None, getattr(message, "message_thread_id", None))
        if form.stage == "text" and (direct_reply or plain):
            if text.startswith("/") or text in {
                STATUS_TEXT, MARK_FOR_MASTER_TEXT, ADD_TASK_TEXT, WHO_ON_SHIFT_TEXT,
                SHIFT_REPORT_TEXT, WEATHER_FORECAST_TEXT, WORK_TIME_TEXT, GENERAL_WORK_BEGIN_TEXT,
                GENERAL_WORK_END_TEXT, EVENT_CANCEL_TEXT, *FOREMAN_BUTTONS,
            }:
                team_forms.pop(context, None)
                form.stage = "done"
                team_render(message, form, "Введення цілі скасовано.")
                return text == EVENT_CANCEL_TEXT
            if not direct_reply:
                if getattr(message, "message_id", 0) <= form.prompt_id:
                    return False
                now = now_dt()
                if now.date() != form.created.date() or now - form.created >= timedelta(minutes=10):
                    team_forms.pop(context, None)
                    return False
            team_step(message, form, reply=text)
            return True
        if direct_reply:
            if form.stage == "manual":
                team_step(message, form, reply=text)
            return True
    if (getattr(getattr(parent, "from_user", None), "id", None) == BOT_ID
            and (getattr(parent, "text", None) or "").startswith(team_menu.INPUT_PREFIX)
            and text != team_menu.BUTTON):
        # A reply to an old team prompt is not an answer to a personal report.
        return True
    if text == team_menu.BUTTON:
        if not team_allowed(message):
            send_with_markup(message, "Позначати за команду може лише бригадир.", None)
            return True
        team_forms.pop(context, None)
        now = now_dt()
        try:
            form, _ = team_directory(message, now)
        except Exception as error:
            print(f"Team directory failed: {type(error).__name__}")
            send_with_markup(message, "Не вдалося звірити склад команд. Скористайтеся особистими кнопками.", None)
            return True
        team_render(message, form, form.prompt(now, {}, {}))
        team_forms[context] = form
        return True
    return False


@bot.message_handler(content_types=["text"])
def handle_text(message):
    text = (message.text or "").strip()
    if is_bot_topic(message) and text == ADD_WORKER_TEXT:
        add_worker_link(message)
        return
    if handle_worker_setup(message, text):
        return
    if getattr(message, "reply_to_message", None) and handle_goal_completion_text(message, text):
        return
    if (TEAM_ACTIONS_ENABLED and (text == team_menu.BUTTON or team_forms or getattr(message, "reply_to_message", None))
            and team_text(message, text)):
        return
    if text in {MARK_FOR_MASTER_TEXT, SHIFT_GOAL_TEXT, ADD_TASK_TEXT, GENERAL_WORK_BEGIN_TEXT, GENERAL_WORK_END_TEXT,
                START_SHIFT_TEXT, END_SHIFT_TEXT, *FOREMAN_BUTTONS}:
        user = users.get(str(message.from_user.id), {})
        if pending_capture_switch(message, user):
            user["pending_capture_switch"] = None
    if text == EVENTS_DASHBOARD_TEXT and is_events_topic(message):
        send_work_time_dashboard_shortcut(message)
        return

    if handle_foreman_time(message, text):
        return

    if handle_capture_switch_time(message, text):
        return

    if text == ADD_TASK_TEXT and not is_events_topic(message):
        if is_materials_topic(message) or is_calculations_topic(message):
            send_with_keyboard(message, "Відкрийте «Додати задачу» в робочій гілці.")
        else:
            start_work_task(message)
        return

    actor = users.get(str(message.from_user.id), {})
    task = actor.get("pending_event") or {}
    if task.get("kind") == "task" and task["context"] == event_context(message):
        if task.get("expires") and any(
            pending_delegate_matches_message(actor.get(key) or {}, message)
            for key in ("pending_shift_start", "pending_shift_close", "pending_general_work")
        ):
            actor["pending_event"] = None
        elif not is_events_topic(message) and handle_event_reply(message, text, actor):
            return

    if handle_general_work_text(message, text):
        return

    if text == WORK_TIME_TEXT and is_bot_topic(message):
        send_work_time_dashboard_shortcut(message)
        return

    if is_calculations_topic(message):
        try:
            handle_calculations_text(message, text)
        except Exception as error:
            print(f"Calculation handler failed: {error}")
            send_with_keyboard(message, f"Не вдалося виконати операцію. {error}")
        return

    if is_materials_topic(message):
        handle_materials_text(message, text)
        return

    if is_events_topic(message) and handle_events_text(message, text):
        return

    if is_events_topic(message) and handle_goal_text(message, text):
        return

    if handle_shift_close_text(message, text):
        return

    if is_bot_topic(message) and text == WHO_ON_SHIFT_TEXT:
        show_who_is_on_shift(message)
        return

    if is_bot_topic(message) and text == SHIFT_REPORT_TEXT:
        show_daily_shift_report(message)
        return

    if is_bot_topic(message) and text == WEATHER_FORECAST_TEXT:
        show_remaining_weather_forecast(message)
        return

    if text == STATUS_TEXT:
        user = get_user(message.from_user.id, get_user_name(message))
        pending_delegate = user.get("pending_delegate") or {}
        if pending_delegate_matches_message(pending_delegate, message):
            user["pending_delegate"] = None
            user["material_for_worker"] = None
        show_status(message)
        return

    if handle_delegate_text(message, text):
        return

    if text == DELEGATE_CANCEL_TEXT:
        cancel_delegate(message)
        return

    commands_map = {
        START_SHIFT_TEXT: start_shift,
        START_BREAK_TEXT: start_break,
        STOP_BREAK_TEXT: stop_break,
        END_SHIFT_TEXT: end_shift,
        STATUS_TEXT: show_status,
        SELECT_CAPTURE_TEXT: choose_capture,
        MARK_FOR_MASTER_TEXT: lambda current_message: send_worker_selection(current_message, "shift"),
    }

    handler = commands_map.get(text)

    if handler:
        handler(message)
        return

    if text == "Скасувати вибір":
        send_with_keyboard(message, "Вибір захватки скасовано.")
        return

    if handle_shift_start_text(message, text):
        return

    if not is_events_topic(message) and handle_goal_text(message, text):
        return

    if select_capture(message, text):
        return

    if is_direct_message_to_bot(message):
        handle_dialog_message(message)
        return

    if message.chat.type == "private":
        send_with_keyboard(
            message,
            "Команда не розпізнана. Будь ласка, скористайтеся кнопками меню.",
        )


def handle_materials_text(message, text):
    if handle_delegate_text(message, text):
        return

    if text == DELEGATE_CANCEL_TEXT:
        cancel_delegate(message)
        return

    if text == MATERIAL_OTHER_MASTER_TEXT:
        send_worker_selection(message, "material")
        return

    if text == BALANCE_TEXT:
        start_balance_check(message)
        return

    if text == MATERIAL_ORDER_TEXT:
        start_material_issue(message, operation="Замовлення")
        return

    if text == INVENTORY_TEXT:
        start_inventory(message, text)
        return

    if text == DEFECT_TEXT:
        start_defect_report(message)
        return

    if text in {MATERIALS_TEXT, "Взяти матеріал"}:
        start_material_issue(message)
        return

    if text == MATERIAL_RETURN_TEXT:
        user = get_user(message.from_user.id, get_user_name(message))
        context = snapshot_material_context(user)
        if not context:
            user["pending_material"] = None
            send_material_capture_required(message)
            return
        user["pending_material"] = {
            "kind": "return_input",
            "capture": context["capture"],
            "shift_id": context["shift_id"],
        }
        send_with_keyboard(
            message,
            "Напишіть матеріал і кількість, які повертаєте на склад. "
            "Наприклад: «3 кутики» або «клей-піна 1 балон».",
        )
        return

    if text == MATERIAL_CANCEL_TEXT:
        cancel_material_operation(message)
        return

    if text == MATERIAL_CONFIRM_TEXT:
        save_material_operation(message)
        return

    if text == INVENTORY_CONFIRM_TEXT:
        save_inventory_record(message)
        return

    if text == INVOICE_CONFIRM_TEXT:
        save_invoice_delivery(message)
        return


    if text == DEFECT_CONFIRM_TEXT:
        save_defect_report(message)
        return

    user = get_user(message.from_user.id, get_user_name(message))
    pending = user.get("pending_material")
    if pending and pending.get("kind") == "issue_capture":
        operation = pending.get("operation") or "Видача"
        capture = next(
            (item for item in pending.get("captures", []) if item.get("name") == text),
            None,
        )
        if not capture:
            start_material_issue(
                message,
                "Захватку не знайдено. Оберіть її кнопкою.",
                operation=operation,
            )
            return
        send_material_issue_input_prompt(
            message,
            capture,
            operation=operation,
            shift_id=pending.get("shift_id"),
        )
        return
    if pending and pending.get("kind") == "issue_input":
        send_material_choice(
            message,
            text,
            forced_operation=pending.get("operation") or "Видача",
        )
        return
    if pending and pending.get("kind") in {"defect_input", "defect_choice"}:
        choose_defect_material(message, text, pending)
        return
    if pending and pending.get("kind") == "defect_photo":
        send_defect_photo_prompt(message, pending, "Очікую фото дефекту, а не текст.")
        return
    if pending and pending.get("kind") == "defect_confirm":
        send_with_keyboard(message, "Підтвердьте дефектний акт кнопкою або скасуйте його.")
        return
    if pending and pending.get("kind") == "return_input":
        send_material_choice(message, text, forced_operation="Повернення")
        return
    if pending and pending.get("kind") == "inventory_material":
        choose_inventory_material(message, text, pending)
        return
    if pending and pending.get("kind") == "inventory_quantity":
        set_inventory_quantity(message, text, pending)
        return
    if pending and pending.get("kind") == "balance_material":
        choose_balance_material(message, text, pending)
        return
    if pending and select_material_candidate(message, text):
        return

    send_material_choice(
        message,
        text,
        forced_operation=(pending or {}).get("operation") or "Видача",
    )


def main():
    print("Bot is running...")
    if work_time_feed.enabled:
        threading.Thread(target=work_time_feed.run, daemon=True).start()
        threading.Thread(target=work_time_feed.sync_history, args=(read_history,), daemon=True).start()
        threading.Thread(target=work_time_feed.sync_goal_details,
                         args=(lambda: read_work_time_details(include_archive=True),), daemon=True).start()
    threading.Thread(target=weather_scheduler, daemon=True).start()
    threading.Thread(target=morning_report_scheduler, daemon=True).start()
    threading.Thread(target=automatic_shift_closure_scheduler, daemon=True).start()
    threading.Thread(target=weekly_summary_scheduler, daemon=True).start()
    bot.infinity_polling(skip_pending=True)


if __name__ == "__main__":
    main()
