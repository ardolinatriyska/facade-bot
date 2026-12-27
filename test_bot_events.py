from copy import deepcopy
import importlib.util
import json
import os
import re
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


class FakeWorksheetNotFound(Exception):
    pass


class FakeButton:
    def __init__(self, text, callback_data=None, url=None):
        self.text = text
        self.callback_data = callback_data
        self.url = url


class FakeMarkup:
    def __init__(self, **kwargs):
        self.options = kwargs
        self.selective = kwargs.get("selective")
        self.rows = []
        self.button_rows = []

    def row(self, *buttons):
        self.rows.append([button.text for button in buttons])
        self.button_rows.append(buttons)


class FakeTeleBot:
    def __init__(self, token, **kwargs):
        self.token = token
        self.sent = []
        self.edited = []
        self.answered_callbacks = []
        self.next_message_id = 1000

    def get_me(self):
        return types.SimpleNamespace(username="test_bot", id=99)

    def message_handler(self, **kwargs):
        return lambda function: function

    def callback_query_handler(self, **kwargs):
        return lambda function: function

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))
        self.next_message_id += 1
        return types.SimpleNamespace(message_id=self.next_message_id)

    def edit_message_text(self, text, **kwargs):
        self.edited.append((text, kwargs))

    def edit_message_reply_markup(self, **kwargs):
        self.edited.append((None, kwargs))

    def answer_callback_query(self, callback_query_id, text=None, **kwargs):
        self.answered_callbacks.append((callback_query_id, text, kwargs))

    def infinity_polling(self, **kwargs):
        return None


def load_bot_module():
    os.environ["BOT_TOKEN"] = "test-token"
    os.environ["SASHA_RECEIPT_ALLOWED_USER_IDS"] = "1890913278,5665169791"

    telebot_module = types.ModuleType("telebot")
    telebot_module.TeleBot = FakeTeleBot
    telebot_types = types.ModuleType("telebot.types")
    telebot_types.KeyboardButton = FakeButton
    telebot_types.ReplyKeyboardMarkup = FakeMarkup
    telebot_types.InlineKeyboardButton = FakeButton
    telebot_types.InlineKeyboardMarkup = FakeMarkup
    telebot_types.ReplyParameters = types.SimpleNamespace
    telebot_module.types = telebot_types

    gspread_module = types.ModuleType("gspread")
    gspread_module.WorksheetNotFound = FakeWorksheetNotFound
    gspread_module.authorize = lambda credentials: None

    credentials_module = types.ModuleType("google.oauth2.service_account")

    class FakeCredentials:
        @classmethod
        def from_service_account_file(cls, *args, **kwargs):
            return cls()

        @classmethod
        def from_service_account_info(cls, *args, **kwargs):
            return cls()

    credentials_module.Credentials = FakeCredentials

    google_module = types.ModuleType("google")
    oauth2_module = types.ModuleType("google.oauth2")
    oauth2_module.service_account = credentials_module
    google_module.oauth2 = oauth2_module

    dotenv_module = types.ModuleType("dotenv")
    dotenv_module.load_dotenv = lambda: None

    fake_modules = {
        "telebot": telebot_module,
        "telebot.types": telebot_types,
        "gspread": gspread_module,
        "google": google_module,
        "google.oauth2": oauth2_module,
        "google.oauth2.service_account": credentials_module,
        "dotenv": dotenv_module,
    }
    previous = {name: sys.modules.get(name) for name in fake_modules}
    sys.modules.update(fake_modules)
    try:
        module_path = Path(__file__).with_name("bot.py")
        spec = importlib.util.spec_from_file_location("production_bot_for_tests", module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, old_module in previous.items():
            if old_module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_module


def press_goal_answer(bot, message, action, *, token=None, sender=None):
    pending = bot.users[str(message.from_user.id)]["pending_shift_close"]
    call = types.SimpleNamespace(
        id="answer", data=f"gr:{token or pending['goal_answer_token']}:{action}",
        from_user=sender or message.from_user,
        message=types.SimpleNamespace(chat=message.chat, message_id=pending["goal_answer_message"],
                                      message_thread_id=message.message_thread_id),
    )
    bot.handle_shift_goal_answer_callback(call)


class FakeWorksheet:
    def __init__(self, title, headers=None, records=None):
        self.title = title
        self.headers = list(headers or [])
        self.records = list(records or [])
        self.updated = []
        self.appended = []
        self.cell_updates = []
        self.col_count = len(self.headers)

    def row_values(self, row):
        return list(self.headers) if row == 1 else []

    def get_all_records(self):
        return list(self.records)

    def get_all_values(self):
        return [list(self.headers)] + [
            [str(record.get(header, "")) for header in self.headers]
            for record in self.records
        ]

    def get(self, range_name, **kwargs):
        if range_name == "U1:W":
            return [row[20:23] for row in self.get_all_values()]
        raise AssertionError(f"Unexpected read {range_name}")

    def update(self, cell=None, values=None, range_name=None):
        cell = range_name or cell
        self.updated.append((cell, values))
        if cell == "A1":
            self.headers = list(values[0])
            self.records = [dict(zip(self.headers, row)) for row in values[1:]]
            self.col_count = max(self.col_count, len(self.headers))
            return

        match = re.fullmatch(r"([A-Z]+)(\d+):([A-Z]+)(\d+)", cell)
        if not match:
            return

        def column_number(label):
            result = 0
            for character in label:
                result = result * 26 + ord(character) - ord("A") + 1
            return result

        start_column = column_number(match.group(1))
        start_row = int(match.group(2))
        if start_row == 1:
            end_column = start_column + len(values[0]) - 1
            self.headers.extend([""] * max(0, end_column - len(self.headers)))
            self.headers[start_column - 1:end_column] = values[0]
            self.col_count = max(self.col_count, end_column)
            return
        for row_offset, row_values in enumerate(values):
            record_index = start_row - 2 + row_offset
            while len(self.records) <= record_index:
                self.records.append({})
            for column_offset, value in enumerate(row_values):
                header_index = start_column - 1 + column_offset
                if header_index < len(self.headers):
                    self.records[record_index][self.headers[header_index]] = value

    def add_cols(self, count):
        self.col_count += count

    def batch_update(self, data, *, value_input_option):
        if value_input_option != "RAW":
            raise AssertionError("Goal results must be stored as literal values")
        for entry in data:
            self.update(range_name=entry["range"], values=entry["values"])

    def append_row(self, values, **kwargs):
        self.appended.append((list(values), kwargs))
        self.records.append(dict(zip(self.headers, values)))

    def update_cell(self, row, column, value):
        self.cell_updates.append((row, column, value))
        self.records[row - 2][self.headers[column - 1]] = value


class FakeSpreadsheet:
    def __init__(self, worksheets=None):
        self.sheets = {worksheet.title: worksheet for worksheet in worksheets or []}
        self.created = []

    def worksheet(self, title):
        try:
            return self.sheets[title]
        except KeyError as error:
            raise FakeWorksheetNotFound(title) from error

    def worksheets(self):
        return list(self.sheets.values())

    def add_worksheet(self, title, rows, cols):
        worksheet = FakeWorksheet(title)
        self.sheets[title] = worksheet
        self.created.append((title, rows, cols))
        return worksheet


class FakeWeeklySummaryWorksheet:
    def __init__(self, last_template_start, last_visible_start, row_count=1000):
        self.title = "Підсумок захваток"
        self.id = 70051214
        self.row_count = row_count
        self.last_template_start = last_template_start
        self.last_visible_start = last_visible_start

    def get(self, range_name, value_render_option=None):
        last_row = (
            self.last_template_start
            if value_render_option == "FORMULA"
            else self.last_visible_start
        )
        values = [[] for _ in range(max(0, last_row - 4 + 1))]
        for row_number in range(4, last_row + 1, 18):
            values[row_number - 4] = [
                "=IF($X$1+INT((ROW()-4)/18)*7>TODAY();\"\";\"week\")"
                if value_render_option == "FORMULA"
                else "21.09.2026 — 27.09.2026"
            ]
        return values


class FakeWeeklySummarySpreadsheet(FakeSpreadsheet):
    def __init__(self, worksheet):
        super().__init__([worksheet])
        self.batch_updates = []

    def batch_update(self, body):
        self.batch_updates.append(body)


class BotEventsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_bot_module()

    def setUp(self):
        self.module.users.clear()
        self.module.WEEKLY_SUMMARY_LAST_CHECK_DATE = None
        self.module.bot.sent.clear()
        self.module.bot.edited.clear()
        self.module.bot.answered_callbacks.clear()

    def message(self, text=""):
        return types.SimpleNamespace(
            text=text,
            message_id=321,
            message_thread_id=int(self.module.EVENTS_THREAD_ID),
            chat=types.SimpleNamespace(id=int(self.module.EVENTS_CHAT_ID), type="supergroup"),
            from_user=types.SimpleNamespace(
                id=123,
                first_name="Іван",
                last_name="Петренко",
                username="ivan",
            ),
            reply_to_message=None,
        )

    def test_team_button_only_replaces_status_in_targeted_work_menu(self):
        from team_menu import BUTTON
        b = self.module
        original = b.main_keyboard().rows
        self.assertEqual(b.main_keyboard(team_button=BUTTON).rows, [[BUTTON if text == b.STATUS_TEXT else text for text in row]
                                                  for row in original])
        self.assertEqual(b.main_keyboard().rows,original)
        self.assertIn(b.STATUS_TEXT, b.bot_topic_keyboard().rows[0])
        self.assertIn(b.EVENTS_STATUS_TEXT, b.events_keyboard().rows[0])
        self.assertFalse(b.bot.sent)

    def bot_topic_message(self, text=""):
        message = self.message(text)
        message.message_thread_id = int(self.module.BOT_TOPIC_THREAD_ID)
        message.chat.id = int(self.module.BOT_TOPIC_CHAT_ID)
        return message

    def materials_topic_message(self, text=""):
        self.module.MATERIALS_CHAT_ID = "-100555000111"
        self.module.MATERIALS_THREAD_ID = "77"
        message = self.message(text)
        message.message_thread_id = int(self.module.MATERIALS_THREAD_ID)
        message.chat.id = int(self.module.MATERIALS_CHAT_ID)
        return message

    def calculations_topic_message(self, text=""):
        self.module.CALCULATIONS_CHAT_ID = "-100555000111"
        self.module.CALCULATIONS_THREAD_ID = "88"
        message = self.message(text)
        message.message_thread_id = int(self.module.CALCULATIONS_THREAD_ID)
        message.chat.id = int(self.module.CALCULATIONS_CHAT_ID)
        return message

    def sasha_receipt_message(self, text="", user_id=1890913278):
        message = self.calculations_topic_message(text)
        message.from_user.id = user_id
        message.from_user.first_name = "Андрій" if user_id == 1890913278 else "Павло"
        message.from_user.last_name = "Резуненко" if user_id == 1890913278 else "Майба"
        return message

    def calculation_sheets(self, payment_records=None, daily_records=None):
        workers = FakeWorksheet(
            "Працівники",
            headers=[
                "telegram_user_id", "ПІБ", "роль", "бригада", "active", "примітка",
                "ставка, грн/год", "початковий баланс, грн",
            ],
            records=[{
                "telegram_user_id": "123",
                "ПІБ": "Іван Петренко",
                "роль": "Бригадир",
                "бригада": "Резуненко",
                "active": "TRUE",
                "ставка, грн/год": 200,
                "початковий баланс, грн": -300,
            }, {
                "telegram_user_id": "5101350452",
                "ПІБ": "Коваль Роман",
                "роль": "Майстер",
                "бригада": "Резуненко",
                "active": "TRUE",
                "ставка, грн/год": 250,
                "початковий баланс, грн": 100,
            }],
        )
        objects = FakeWorksheet(
            "Об’єкти",
            headers=["об’єкт", "active"],
            records=[{"об’єкт": "Well Place", "active": "TRUE"}],
        )
        captures = FakeWorksheet(
            "Захватки",
            headers=["capture_id", "назва", "обʼєкт", "active", "примітка"],
            records=[
                {
                    "capture_id": "capture-2",
                    "назва": "2 низ",
                    "обʼєкт": "Well Place",
                    "active": "TRUE",
                },
                {
                    "capture_id": "other",
                    "назва": "Інший об’єкт",
                    "обʼєкт": "Кротошин",
                    "active": "TRUE",
                },
            ],
        )
        payments = FakeWorksheet(
            "Виплати",
            headers=list(self.module.PAYMENT_HEADERS),
            records=list(payment_records or []),
        )
        daily = FakeWorksheet(
            "Денні дані",
            headers=["Дата", "Працівник", "Роль", "Години"],
            records=list(daily_records or []),
        )
        return FakeSpreadsheet([workers, objects, captures, payments, daily])

    def callback(self, message, data):
        callback_message = types.SimpleNamespace(
            message_id=1001,
            message_thread_id=message.message_thread_id,
            chat=message.chat,
            text="",
        )
        return types.SimpleNamespace(
            id=f"callback-{data}",
            data=data,
            from_user=message.from_user,
            message=callback_message,
        )

    def active_shift_user(self, message, capture=None):
        capture = capture or {
            "capture_id": "capture-2",
            "name": "2 секція",
            "project": "Well Place 2",
        }
        user = self.module.get_user(message.from_user.id, "Іван Петренко")
        user.update({
            "shift_started": True,
            "shift_start_time": self.module.datetime(
                2026, 9, 26, 8, 0, tzinfo=self.module.KYIV_TZ
            ),
            "shift_capture": dict(capture),
            "selected_capture": dict(capture),
            "shift_id": "shift-test-123",
            "shift_worker": {
                "telegram_user_id": "123",
                "name": "Іван Петренко",
                "role": "Майстер",
                "brigade": "Резуненко",
            },
        })
        return user

    def goal_sheet(self, records=None):
        return FakeWorksheet(
            self.module.SHIFT_GOALS_SHEET,
            headers=list(self.module.SHIFT_GOAL_HEADERS),
            records=list(records or []),
        )

    def selected_capture_spreadsheet(self, capture=None):
        if capture is None:
            capture = {
                "capture_id": "capture-2",
                "name": "2 секція",
                "project": "Well Place 2",
            }
        workers = FakeWorksheet(
            "Працівники",
            headers=[
                "telegram_user_id", "ПІБ", "роль", "бригада", "active", "примітка",
                "ставка, грн/год", "початковий баланс, грн", "capture_id",
                "обрана захватка", "обʼєкт захватки",
            ],
            records=[{
                "telegram_user_id": "123",
                "ПІБ": "Іван Петренко",
                "роль": "Майстер",
                "бригада": "Резуненко",
                "active": "TRUE",
                "capture_id": capture.get("capture_id", ""),
                "обрана захватка": capture.get("name", ""),
                "обʼєкт захватки": capture.get("project", ""),
            }],
        )
        captures = FakeWorksheet(
            "Захватки",
            headers=["capture_id", "назва", "обʼєкт", "active"],
            records=[{
                "capture_id": capture.get("capture_id", ""),
                "назва": capture.get("name", ""),
                "обʼєкт": capture.get("project", ""),
                "active": "TRUE",
            }],
        )
        return FakeSpreadsheet([workers, captures])

    def goal_click(self, message, data, *, from_user=None, token=None):
        b = self.module
        pending = b.users[str(message.from_user.id)]["pending_goal"]
        if data.startswith("result:"):
            data = "r:" + (token or pending["result_token"]) + ":" + data[7:]
        call = self.callback(message, "g:" + data)
        call.message.message_id = pending["goal_message_id"]
        if from_user is not None:
            call.from_user = from_user
        b.handle_goal_callback(call)

    def goal_flow(self, *, open_new=True):
        b = self.module
        msg = self.message(b.SHIFT_GOAL_TEXT)
        user = self.active_shift_user(msg)
        user["shift_chat_id"] = msg.chat.id
        goals = self.goal_sheet()
        workers = FakeWorksheet("Працівники", ["telegram_user_id", "ПІБ", "active"], [
            {"telegram_user_id": str(worker_id), "ПІБ": name, "active": "TRUE"}
            for worker_id, name in [(123, "Іван"), (456, "Роман"), (789, "Марко"), (789, "Марко")]
        ])
        spreadsheet = FakeSpreadsheet([goals, workers])
        for name, result in (("get_sheet", spreadsheet), ("now_dt", user["shift_start_time"].replace(hour=9))):
            stub = patch.object(b, name, return_value=result)
            stub.start()
            self.addCleanup(stub.stop)
        b.handle_text(msg)

        def click(data):
            self.goal_click(msg, data)

        if open_new:
            click("new")
        return msg, user, goals, click

    def test_events_keyboard_contains_only_approved_operational_buttons(self):
        rows = self.module.events_keyboard().rows
        self.assertEqual(
            rows,
            [
                ["🎯 Ціль зміни", "📊 Мій статус"],
                ["📍 Обрати захватку", "🌦 Прогноз погоди"],
                ["Звіт за день", "Дашборд"],
            ],
        )

    def test_general_topic_without_thread_id_is_detected_as_events(self):
        message = self.message("/start")
        message.message_thread_id = None

        self.assertTrue(self.module.is_events_topic(message))

        self.module.start_command(message)

        self.assertEqual(
            self.module.bot.sent[-1][2]["reply_markup"].rows,
            self.module.events_keyboard().rows,
        )

    def test_missing_thread_id_in_another_chat_is_not_events(self):
        message = self.message()
        message.message_thread_id = None
        message.chat.id = -1009999999999

        self.assertFalse(self.module.is_events_topic(message))

    def test_events_menu_does_not_move_time_controls_from_work_menu(self):
        event_buttons = [button for row in self.module.events_keyboard().rows for button in row]
        work_buttons = [button for row in self.module.main_keyboard().rows for button in row]
        for button in (
            self.module.START_SHIFT_TEXT,
            self.module.START_BREAK_TEXT,
            self.module.STOP_BREAK_TEXT,
            self.module.END_SHIFT_TEXT,
        ):
            self.assertNotIn(button, event_buttons)
            self.assertIn(button, work_buttons)

    def test_all_four_events_buttons_route_in_events_topic(self):
        message = self.message()
        user = self.active_shift_user(message)
        calls = []
        original_choose = self.module.choose_capture
        original_weather = self.module.show_remaining_weather_forecast
        original_status = self.module.show_status
        self.module.choose_capture = lambda current: calls.append("capture")
        self.module.show_remaining_weather_forecast = lambda current: calls.append("weather")
        self.module.show_status = lambda current: calls.append("status")
        try:
            for text in (
                self.module.EVENTS_STATUS_TEXT,
                self.module.EVENTS_CAPTURE_TEXT,
                self.module.EVENTS_WEATHER_TEXT,
            ):
                self.assertTrue(self.module.handle_events_text(message, text))
            self.assertTrue(
                self.module.handle_events_text(message, self.module.SHIFT_GOAL_TEXT)
            )
        finally:
            self.module.choose_capture = original_choose
            self.module.show_remaining_weather_forecast = original_weather
            self.module.show_status = original_status

        self.assertEqual(calls, ["status", "capture", "weather"])
        self.assertEqual(user["pending_goal"]["stage"], "home")

    def test_goal_requires_active_shift_and_reuses_capture_selector_when_missing(self):
        message = self.message(self.module.SHIFT_GOAL_TEXT)
        self.module.start_shift_goal(message)
        self.assertIn("Спочатку відкрийте зміну", self.module.bot.sent[-1][1])

        user = self.module.get_user(message.from_user.id, "Іван Петренко")
        user.update({
            "shift_started": True,
            "shift_start_time": self.module.datetime(
                2026, 9, 26, 8, 0, tzinfo=self.module.KYIV_TZ
            ),
        })
        calls = []
        original_choose = self.module.choose_capture
        self.module.choose_capture = lambda current: calls.append(current)
        try:
            self.module.start_shift_goal(message)
        finally:
            self.module.choose_capture = original_choose
        self.assertEqual(calls, [message])
        self.assertEqual(user["pending_goal"]["stage"], "waiting_capture")

    def test_selected_capture_is_saved_in_worker_columns_and_restored_after_restart(self):
        message = self.message()
        capture = {
            "capture_id": "capture-7",
            "name": "7 верх",
            "project": "Well Place 2",
        }
        spreadsheet = self.selected_capture_spreadsheet({})
        worker_sheet = spreadsheet.sheets["Працівники"]
        worker_sheet.headers[0] = ""
        worker_sheet.records[0][""] = worker_sheet.records[0].pop("telegram_user_id")
        captures = spreadsheet.sheets["Захватки"]
        captures.records = [{
            "capture_id": capture["capture_id"],
            "назва": capture["name"],
            "обʼєкт": capture["project"],
            "active": "TRUE",
        }]
        original_get_sheet = self.module.get_sheet
        original_sheet_id = self.module.SHEET_ID
        self.module.get_sheet = lambda: spreadsheet
        self.module.SHEET_ID = "test-sheet"
        try:
            self.assertTrue(self.module.select_capture(message, capture["name"]))
            self.assertEqual(
                worker_sheet.updated,
                [(
                    "I2:K2",
                    [[capture["capture_id"], capture["name"], capture["project"]]],
                )],
            )

            self.module.users.clear()
            restored = self.module.get_user(message.from_user.id, "Іван Петренко")
        finally:
            self.module.get_sheet = original_get_sheet
            self.module.SHEET_ID = original_sheet_id

        self.assertEqual(restored["selected_capture"], capture)

    def test_selected_capture_save_error_keeps_previous_in_memory_selection(self):
        message = self.message()
        previous_capture = {
            "capture_id": "capture-old",
            "name": "Стара",
            "project": "Well Place 2",
        }
        next_capture = {
            "capture_id": "capture-new",
            "name": "Нова",
            "project": "Well Place 2",
        }
        user = self.module.get_user(message.from_user.id, "Іван Петренко")
        user["selected_capture"] = dict(previous_capture)
        original_get_captures = self.module.get_active_captures
        original_persist = self.module.persist_selected_capture
        self.module.get_active_captures = lambda: [next_capture]

        def fail_to_persist(user_id, capture):
            raise RuntimeError("write failed")

        self.module.persist_selected_capture = fail_to_persist
        try:
            self.assertTrue(self.module.select_capture(message, next_capture["name"]))
        finally:
            self.module.get_active_captures = original_get_captures
            self.module.persist_selected_capture = original_persist

        self.assertEqual(user["selected_capture"], previous_capture)
        self.assertIn("Не вдалося зберегти захватку", self.module.bot.sent[-1][1])

    def switch_setup(self):
        b = self.module
        msg = self.message()
        msg.message_thread_id = None
        user = self.active_shift_user(msg, {"name": "АТБ", "capture_id": "a", "project": "Well Place 2"})
        user["shift_chat_id"] = msg.chat.id
        sheet = self.selected_capture_spreadsheet(user["shift_capture"])
        sheet.sheets["Зміни"] = FakeWorksheet("Зміни", [*b.SHIFT_HEADERS, "P","Q","R","S","T", *b.GENERAL_WORK_SHEET_HEADERS])
        sheet.sheets["Захватки"].records.append({
            "capture_id": "b", "назва": "Стіна 5", "обʼєкт": "Well Place 2", "active": "TRUE",
        })
        clock = Mock(return_value=user["shift_start_time"].replace(hour=12))
        for obj, name, value in ((b, "get_sheet", lambda: sheet), (b, "now_dt", clock),
                                 (b.work_time_feed, "enabled", True), (b.work_time_feed, "pending", {}),
                                 (b.work_time_feed, "chat_id", str(msg.chat.id))):
            stub = patch.object(obj, name, value)
            stub.start()
            self.addCleanup(stub.stop)

        def click(data, sender=123):
            call = self.callback(msg, "cs:" + data)
            call.from_user = types.SimpleNamespace(id=sender)
            call.message.message_id = user["pending_capture_switch"]["prompt_id"]
            b.capture_switch_callback(call)
            return call

        return msg, user, sheet, clock, click

    def test_switch_twice_keeps_one_shift_breaks_roles_and_individual_report(self):
        b = self.module
        msg, user, sheet, now, click = self.switch_setup()
        start, shift_id = user["shift_start_time"], user["shift_id"]
        at = lambda hour, minute=0: start.replace(hour=hour, minute=minute)
        user.update(dashboard_breaks=[(at(9), at(9,30))], total_break=b.timedelta(minutes=30),
                    general_work_intervals=[(at(9), at(10))])
        msg.text = b.EVENTS_CAPTURE_TEXT
        b.handle_text(msg)
        msg.text = "Стіна 5"
        b.handle_text(msg)
        self.assertEqual(user["shift_capture"]["name"], "АТБ")
        self.assertFalse(sheet.worksheet("Працівники").updated)
        click("now", sender=456)
        self.assertEqual(user["shift_capture"]["name"], "АТБ")
        click("manual")
        for invalid in ("07:59", "09:35", "12:01", "26:10"):
            msg.text = invalid
            b.handle_text(msg)
            self.assertEqual(user["shift_capture"]["name"], "АТБ")
        msg.text = "10:30"
        b.handle_text(msg)
        self.assertEqual(user["shift_capture"]["name"], "Стіна 5")
        self.assertEqual(b.snapshot_material_context(user)["capture"]["name"], "Стіна 5")
        self.assertEqual(b.current_goal_capture(user)["name"], "Стіна 5")
        self.assertEqual(user["capture_since"], at(10,30))
        self.assertEqual(b.work_time_feed.pending[shift_id]["capture_spans"][-1][0], "Стіна 5")
        msg.text = b.EVENTS_STATUS_TEXT
        b.handle_text(msg)
        self.assertIn("Захватка: Стіна 5", b.bot.sent[-1][1])
        b.show_who_is_on_shift(msg)
        self.assertIn("Стіна 5", b.bot.sent[-1][1])
        user["foreman_intervals"] = [(at(11), at(11,30))]
        b.select_capture(msg, "АТБ")
        replay = click("now")
        b.capture_switch_callback(replay)
        self.assertEqual(len(user["capture_switches"]), 2)
        self.assertEqual((user["shift_start_time"], user["shift_id"]), (start, shift_id))
        self.assertFalse(sheet.worksheet("Зміни").appended)
        b.end_shift(msg, operation_time=at(11,50))
        self.assertIsNone(user["pending_shift_close"])
        now.return_value = at(14)
        b.end_shift(msg)
        for answer in ["Завершив монтаж", b.SKIP_SHIFT_PHOTO_TEXT, b.CLEANUP_YES_TEXT]:
            b.handle_shift_close_text(msg, answer)
        self.assertFalse(user["shift_started"])
        self.assertIn("Дата:</b> 26.09.2026", b.bot.sent[-1][1])
        self.assertEqual(len(sheet.worksheet("Зміни").appended), 1)
        row = sheet.worksheet("Зміни").appended[0][0]
        self.assertEqual((row[3], row[11], row[20], row[21]), ("05:30:00", 5.5, 4.5, 1.0))
        timeline = json.loads(row[22])
        self.assertEqual([span[3] for span in timeline["captures"]], [5400,3600,7200])
        self.assertEqual(timeline["foreman_seconds"], 1800)
        self.assertEqual(b.work_time_feed.pending[shift_id]["capture_spans"], timeline["captures"])
        daily = "\n".join(b.daily_shift_report_parts(msg.chat.id, start.date()))
        for part in ("АТБ: 03:30:00", "Стіна 5: 01:00:00", "Загальні роботи: 01:00:00",
                     "Завершив монтаж", "Закрито змін: 1"):
            self.assertEqual(daily.count(part), 1)

    def test_capture_rounding_preserves_original_minutes_and_auto_close_cutoff(self):
        b = self.module
        _, user, _, _, _ = self.switch_setup()
        start = user["shift_start_time"]
        user["capture_switches"] = [(start + b.timedelta(seconds=i*25), str(i)) for i in range(1, 8)]
        for seconds in (1, 25, 36, 59, 60, 61, 150, 179, 180, 181, 3629):
            with self.subTest(seconds=seconds):
                end = start + b.timedelta(seconds=seconds)
                _, net = b.calculate_shift_duration(b.shift_close_snapshot(user), end)
                spans = b.credited_capture_spans(user, end, net, [])
                self.assertEqual(sum(item[3] for item in spans), net.total_seconds())
                self.assertEqual(spans[-1][2], end.timestamp())
                self.assertTrue(b.valid_capture_spans(spans, int(net.total_seconds())))

    def test_switch_guard_failure_cancel_next_and_old_requests(self):
        b = self.module
        msg, user, sheet, now, click = self.switch_setup()
        b.select_capture(msg, "Стіна 5")
        stale = click("cancel")
        b.select_capture(msg, "Стіна 5")
        stale.data = "cs:now"
        b.capture_switch_callback(stale)
        with patch.object(b, "persist_selected_capture", side_effect=RuntimeError("offline")):
            click("now")
        self.assertEqual(user["shift_capture"]["name"], "АТБ")
        self.assertEqual(user["selected_capture"]["name"], "АТБ")
        user["break_active"] = True
        click("now")
        self.assertIn("перерву", b.bot.sent[-1][1])
        user["break_active"] = False
        b.select_capture(msg, "Стіна 5")
        click("next")
        self.assertEqual(user["selected_capture"]["name"], "Стіна 5")
        self.assertEqual(user["shift_capture"]["name"], "АТБ")
        b.select_capture(msg, "Стіна 5")
        click("manual")
        other = deepcopy(msg)
        other.message_thread_id = 777
        self.assertFalse(b.handle_capture_switch_time(other, "11:00"))
        now.return_value += b.GOAL_INPUT_TIMEOUT
        self.assertFalse(b.handle_capture_switch_time(msg, "11:00"))
        self.assertEqual(len(sheet.worksheet("Працівники").updated), 1)
        self.assertFalse(user.get("capture_switches"))

    def test_delegated_end_goes_straight_to_report_without_closing_early(self):
        b = self.module
        msg, worker, sheet, now, _ = self.switch_setup()
        msg.from_user.id = 456
        actor = b.get_user(456, "Бригадир")
        chat_id, thread_id = b.message_context(msg)
        actor["pending_delegate"] = dict(kind="shift", stage="time_choice", worker=worker["shift_worker"],
                                         action=b.END_SHIFT_TEXT, chat_id=chat_id, thread_id=thread_id)
        self.assertTrue(b.handle_delegate_text(msg, b.DELEGATE_NOW_TEXT))
        self.assertIsNone(actor["pending_delegate"])
        self.assertEqual(actor["pending_shift_close"]["stage"], "report")
        self.assertIn("Що зробили за зміну?", b.bot.sent[-1][1])
        self.assertEqual(actor["pending_shift_close"]["shift_end"], now.return_value)
        self.assertTrue(worker["shift_started"])
        b.handle_shift_close_text(msg, b.CANCEL_SHIFT_CLOSE_TEXT)
        self.assertTrue(worker["shift_started"])
        self.assertFalse(sheet.worksheet("Зміни").appended)

    def test_start_shift_uses_capture_restored_from_worker_row(self):
        message = self.message()
        capture = {
            "capture_id": "capture-4",
            "name": "4 низ",
            "project": "Well Place 2",
        }
        spreadsheet = self.selected_capture_spreadsheet(capture)
        original_get_sheet = self.module.get_sheet
        original_sheet_id = self.module.SHEET_ID
        self.module.get_sheet = lambda: spreadsheet
        self.module.SHEET_ID = "test-sheet"
        try:
            self.module.start_shift(message)
            user = self.module.users[str(message.from_user.id)]
            self.assertFalse(user["shift_started"])
            self.assertEqual(user["pending_shift_start"]["capture"], capture)
            self.module.handle_shift_start_text(message, self.module.SKIP_SHIFT_GOAL_TEXT)
        finally:
            self.module.get_sheet = original_get_sheet
            self.module.SHEET_ID = original_sheet_id

        self.assertTrue(user["shift_started"])
        self.assertEqual(user["selected_capture"], capture)
        self.assertEqual(user["shift_capture"], capture)
        self.assertIn("Захватка: 4 низ", self.module.bot.sent[-1][1])
        self.assertNotIn(
            "Спершу оберіть захватку",
            "\n".join(text for _, text, _ in self.module.bot.sent),
        )

    def test_goal_uses_restored_capture_when_shift_has_no_capture(self):
        message = self.message()
        capture = {
            "capture_id": "capture-5",
            "name": "5 верх",
            "project": "Well Place 2",
        }
        spreadsheet = self.selected_capture_spreadsheet(capture)
        original_get_sheet = self.module.get_sheet
        original_sheet_id = self.module.SHEET_ID
        self.module.get_sheet = lambda: spreadsheet
        self.module.SHEET_ID = "test-sheet"
        try:
            user = self.module.get_user(message.from_user.id, "Іван Петренко")
            user.update({
                "shift_started": True,
                "shift_start_time": self.module.datetime(
                    2026, 9, 26, 8, 0, tzinfo=self.module.KYIV_TZ
                ),
                "shift_id": "shift-test-123",
            })
            self.module.start_shift_goal(message)
        finally:
            self.module.get_sheet = original_get_sheet
            self.module.SHEET_ID = original_sheet_id

        self.assertEqual(user["pending_goal"]["capture"], capture)

    def test_active_shift_capture_has_priority_over_restored_next_capture_for_goal(self):
        message = self.message()
        next_capture = {
            "capture_id": "capture-next",
            "name": "Наступна",
            "project": "Well Place 2",
        }
        current_capture = {
            "capture_id": "capture-current",
            "name": "Поточна",
            "project": "Well Place 2",
        }
        spreadsheet = self.selected_capture_spreadsheet(next_capture)
        original_get_sheet = self.module.get_sheet
        original_sheet_id = self.module.SHEET_ID
        self.module.get_sheet = lambda: spreadsheet
        self.module.SHEET_ID = "test-sheet"
        try:
            user = self.module.get_user(message.from_user.id, "Іван Петренко")
            user.update({
                "shift_started": True,
                "shift_start_time": self.module.datetime(
                    2026, 9, 26, 8, 0, tzinfo=self.module.KYIV_TZ
                ),
                "shift_capture": current_capture,
                "shift_id": "shift-test-123",
            })
            self.module.start_shift_goal(message)
        finally:
            self.module.get_sheet = original_get_sheet
            self.module.SHEET_ID = original_sheet_id

        self.assertEqual(user["selected_capture"], next_capture)
        self.assertEqual(user["pending_goal"]["capture"], current_capture)

    def test_text_goal_menu_personal_saves_literal_long_text_on_enter(self):
        b = self.module
        msg, user, goals, click = self.goal_flow(open_new=False)
        self.assertEqual(b.bot.sent[-1][2]["reply_markup"].rows,
                         [["Нова ціль", "Закрити ціль"]])
        click("new")
        self.assertEqual(b.bot.edited[-1][1]["reply_markup"].rows[0], ["Особиста задача", "Групова задача"])
        click("type:personal")
        self.assertIn("одним повідомленням", b.bot.edited[-1][0])
        self.assertEqual(user["pending_goal"]["stage"], "text")
        plan = "=1+2\n1. Монтаж 25 м²\n\n2. До 12:00 " + "план " * 180 + "кінець"
        b.handle_text(self.message(plan))
        self.assertEqual(user["pending_goal"]["stage"], "review")
        self.assertIn(b.ADD_SHIFT_GOAL_TEXT, b.bot.edited[-1][1]["reply_markup"].rows[0])
        click("done")
        self.assertIsNone(user["pending_goal"])
        [(row, opts)] = goals.appended
        self.assertEqual(opts["value_input_option"], "RAW")
        self.assertEqual(row[7], "Особиста")
        self.assertEqual(row[10], "123")
        self.assertEqual(row[14:19], ["", "", plan, "", ""])
        self.assertEqual(b.goals_for_active_shift(user, 123)[0]["target"], 0)
        b.handle_text(self.message(b.EVENTS_STATUS_TEXT))
        self.assertIn(plan, b.bot.sent[-1][1])
        b.handle_text(msg)
        self.assertIn(plan, b.bot.sent[-2][1])

    def test_goal_tags_keep_scope_and_text_and_never_open_a_second_shift(self):
        b = self.module
        msg, user, goals, click = self.goal_flow()
        click("type:team")
        click("team:1")
        click("team:done")
        shift_id, start = user["shift_id"], user["shift_start_time"]
        b.handle_text(self.message("Поклеїти 12 м²"))
        click("add")
        b.handle_text(self.message("Підготувати відкоси"))
        self.assertIn("#01 Поклеїти 12 м²\n#02 Підготувати відкоси", b.bot.edited[-1][0])
        click("done")
        self.assertEqual(len(goals.records), 2)
        self.assertEqual({r["shift_id"] for r in goals.records}, {shift_id})
        self.assertEqual({r["participant_ids"] for r in goals.records}, {"123;456"})
        self.assertEqual(len({r["goal_id"] for r in goals.records}), 2)
        self.assertTrue(all(r["goal_id"].startswith(b.GOAL_TAG_PREFIX) for r in goals.records))
        self.assertEqual(user["shift_start_time"], start)

    def test_finish_one_goal_during_shift_keeps_hours_and_skips_only_its_checkout_question(self):
        b = self.module
        msg, user, goals, click = self.goal_flow()
        click("type:personal")
        b.handle_text(self.message("Перетяжка сіткою"))
        click("add")
        b.handle_text(self.message("Підготувати кутники"))
        click("done")
        goals.records[0].update({"одиниця": "м²", "план": 25})
        ledger = FakeWorksheet("Зміни", list(b.SHIFT_HEADERS))
        b.get_sheet.return_value.sheets[ledger.title] = ledger
        start, shift_id = user["shift_start_time"], user["shift_id"]
        untouched = deepcopy(goals.records[1])

        b.handle_text(msg)
        click("close")
        click("result:0")
        self.assertEqual(b.bot.edited[-1][1]["reply_markup"].rows[0], ["Вказати обсяг", "Додати фото"])
        click("result:volume")
        result_prompt = user["pending_goal"]["goal_message_id"]
        reply = self.message("12,5 м²")
        self.assertFalse(b.handle_goal_completion_text(reply, reply.text))
        reply.reply_to_message = types.SimpleNamespace(message_id=result_prompt)
        for invalid in ("12,5 шт.", "0", "-3 м²", "12 м² і 3 шт.", "1,2345"):
            b.handle_text(types.SimpleNamespace(**dict(vars(reply), text=invalid)))
        self.assertEqual(goals.records[0]["факт"], "")
        b.handle_text(reply)
        self.assertEqual(goals.records[0]["факт"], 12.5)
        self.assertEqual(goals.records[0]["виконання, %"], 50)
        self.assertEqual(goals.records[0]["статус"], "Частково")
        self.assertEqual(goals.records[1], untouched)
        self.assertEqual((user["shift_start_time"], user["shift_id"], user["shift_started"]), (start, shift_id, True))
        self.assertFalse(ledger.appended or ledger.updated)

        with patch.object(b, "get_worker", return_value=user["shift_worker"]):
            b.end_shift(msg)
            pending = user["pending_shift_close"]
            self.assertEqual((pending["stage"], pending["goal_position"]), ("goals", 1))
            self.assertEqual(pending["goal_answers"], {0: {"status": "partial", "note": "Обсяг: 12,5 м²"}})
            press_goal_answer(b, msg, "done")
            b.handle_shift_close_text(msg, b.SKIP_SHIFT_PHOTO_TEXT)
            b.handle_shift_close_text(msg, b.CLEANUP_YES_TEXT)

        self.assertEqual(len(ledger.records), 1)
        self.assertEqual(ledger.records[0]["чистий час"], "01:00:00")
        reports = b.get_sheet.return_value.worksheet(b.SHIFT_REPORT_SHEET).records
        self.assertEqual(reports[0]["цілі"].count("12,5"), 1)
        self.assertEqual(goals.records[0]["факт"], 12.5)

    def test_shared_result_cannot_be_overwritten_and_is_answered_only_for_its_author(self):
        b = self.module
        owner_message, owner, goals, owner_click = self.goal_flow()
        for action in ("type:team", "team:1", "team:done"):
            owner_click(action)
        b.handle_text(self.message("Закріпити відливи"))
        owner_click("done")

        partner_message = self.message(b.SHIFT_GOAL_TEXT)
        partner_message.from_user.id = 456
        partner = self.active_shift_user(partner_message)
        partner.update(shift_id="shift-partner", shift_chat_id=partner_message.chat.id,
                       shift_worker=dict(partner["shift_worker"], telegram_user_id="456"))
        for msg in (owner_message, partner_message):
            b.handle_text(msg)
            for action in ("close", "result:0", "result:volume"):
                self.goal_click(msg, action)

        pending = partner["pending_goal"]
        stale_token = pending["result_token"]
        self.goal_click(partner_message, "result:finish", from_user=types.SimpleNamespace(id=999))
        self.assertFalse(goals.records[0]["факт"])
        for msg, user, volume in ((partner_message, partner, "8 м.п."), (owner_message, owner, "20 м.п.")):
            reply = types.SimpleNamespace(**dict(vars(msg), text=volume, reply_to_message=types.SimpleNamespace(
                message_id=user["pending_goal"]["goal_message_id"]
            )))
            b.handle_text(reply)
        self.goal_click(partner_message, "result:finish", token=stale_token)
        self.assertEqual(len(goals.records), 1)
        self.assertEqual(goals.records[0]["факт"], 8)
        self.assertEqual(goals.records[0]["одиниця"], "м.п.")
        result = json.loads(goals.records[0][b.SHIFT_GOAL_RESULT_HEADER])
        self.assertEqual((result["by"], result["shift"]), ("456", partner["shift_id"]))

        for msg, user in ((owner_message, owner), (partner_message, partner)):
            uid = str(msg.from_user.id)
            pending = b.build_shift_close(msg, user, user["shift_worker"], uid, b.now_dt(), None,
                                          b.goals_for_active_shift(user, uid))
            self.assertEqual(bool(pending["goal_answers"]), uid == "456")
        with patch.object(b.work_time_feed, "chat_id", str(owner_message.chat.id)):
            details = {item["worker_id"]: item["goals"][0] for item in b.read_work_time_details()}
        self.assertEqual({uid: g["completion"]["status"] for uid, g in details.items()}, {"123": "done", "456": "done"})
        self.assertEqual([details[uid]["actual"] for uid in ("123", "456")], [8, None])

    def test_goal_photos_are_bound_to_one_prompt_including_album_and_work_without_quantity(self):
        b = self.module
        msg, user, goals, click = self.goal_flow()
        click("type:personal")
        b.handle_text(self.message("Організувати підвіз"))
        click("add")
        b.handle_text(self.message("Перевірити доставку"))
        click("done")
        b.handle_text(msg)
        click("close")
        click("result:1")
        click("result:photo")
        prompt = user["pending_goal"]["goal_message_id"]
        first = self.message()
        first.photo = [types.SimpleNamespace(file_id="no-download")]
        first.media_group_id = "album-1"
        first.message_id = 8801
        self.assertFalse(b.handle_goal_completion_photo(first))
        first.reply_to_message = types.SimpleNamespace(message_id=prompt)
        sibling = types.SimpleNamespace(**dict(vars(first), message_id=8802, reply_to_message=None))
        with patch.object(b.threading, "Timer") as timer:
            b.handle_photo(first)
            b.handle_photo(sibling)
            b.save_goal_photo_album(*timer.call_args.kwargs["args"])
        self.assertNotIn(b.SHIFT_GOAL_RESULT_HEADER, goals.records[0])
        actual = json.loads(goals.records[1][b.SHIFT_GOAL_RESULT_HEADER])
        links = [f"https://t.me/c/{str(msg.chat.id)[4:]}/{i}" for i in (8801, 8802)]
        self.assertEqual(actual, {"photos": links})
        self.assertFalse(goals.records[1]["факт"])

        click("result:card")
        click("result:volume")
        click("result:finish")
        self.assertEqual(goals.records[1]["статус"], "Виконано")
        self.assertEqual(goals.records[1]["факт"], "")
        self.assertFalse(b.handle_goal_completion_photo(first))
        with patch.object(b.work_time_feed, "chat_id", str(msg.chat.id)):
            [item] = b.read_work_time_details()
        self.assertEqual(item["goals"][1]["completion"], {"status": "done", "photos": links})
        self.assertNotIn("completion", item["goals"][0])

    def test_goal_reply_lost_after_append_does_not_duplicate_a_tag(self):
        b = self.module
        msg, user, goals, click = self.goal_flow()
        click("type:personal")
        saved = goals.append_row

        def write_then_timeout(*args, **kwargs):
            saved(*args, **kwargs)
            raise TimeoutError("lost acknowledgement")

        with patch.object(goals, "append_row", side_effect=write_then_timeout):
            b.handle_goal_text(msg, "Підготувати відкоси")
        self.assertEqual(user["pending_goal"]["stage"], "text")
        b.handle_goal_text(msg, "Підготувати відкоси")
        self.assertEqual(user["pending_goal"]["stage"], "review")
        self.assertEqual(len(goals.records), 1)

    def test_tagged_close_rejects_other_user_and_stale_button_and_keeps_partial_report(self):
        b = self.module
        msg, user, goals, click = self.goal_flow()
        click("type:personal")
        b.handle_goal_text(msg, "Перша робота")
        click("add")
        b.handle_goal_text(msg, "Друга робота")
        click("done")
        shifts = FakeWorksheet("Зміни", b.SHIFT_HEADERS)
        reports = FakeWorksheet(b.SHIFT_REPORT_SHEET, b.SHIFT_REPORT_HEADERS)
        book = FakeSpreadsheet([goals, shifts, reports])
        end = user["shift_start_time"].replace(hour=17)
        with patch.object(b, "get_sheet", return_value=book), patch.object(b, "now_dt", return_value=end) as clock, \
                patch.object(b, "get_worker", return_value=user["shift_worker"]), patch.object(b.work_time_feed, "record"):
            b.end_shift(msg)
            pending = user["pending_shift_close"]
            press_goal_answer(b, msg, "done", sender=types.SimpleNamespace(id=456))
            self.assertEqual(pending["goal_position"], 0)
            token = pending["goal_answer_token"]
            press_goal_answer(b, msg, "partial")
            press_goal_answer(b, msg, "done", token=token)
            self.assertEqual(pending["goal_position"], 1)
            self.assertFalse(shifts.records)
            clock.return_value = end.replace(minute=50)
            press_goal_answer(b, msg, "skip")
            b.handle_shift_close_text(msg, b.CLEANUP_YES_TEXT)
        self.assertEqual(len(shifts.records), 1)
        self.assertEqual(shifts.records[0]["кінець зміни"], b.format_datetime(end))
        self.assertEqual(shifts.records[0]["чистий час"], "09:00:00")
        answers = json.loads(reports.records[0][b.SHIFT_REPORT_ANSWERS])
        self.assertEqual([(a["goal_id"], a["status"]) for a in answers],
                         [(goals.records[0]["goal_id"], "partial"), (goals.records[1]["goal_id"], "skipped")])

    def test_team_text_goal_saves_once_for_three_and_appears_in_every_status(self):
        b = self.module
        msg, user, goals, click = self.goal_flow()
        user["foreman_started_at"] = user["shift_start_time"]
        user["foreman_capture"] = user["shift_capture"]
        before = deepcopy({k: v for k, v in user.items() if k != "pending_goal"})
        click("type:team")
        self.assertEqual(len(user["pending_goal"]["team_candidates"]), 3)
        click("team:done")
        self.assertEqual(user["pending_goal"]["stage"], "team")
        click("team:1")
        click("team:2")
        click("team:done")
        self.assertEqual(user["pending_goal"]["stage"], "text")
        self.assertIn("Марко", b.bot.edited[-1][0])
        plan = "Монтаж\nЗдати до 12:00"
        b.handle_text(self.message(plan))
        self.assertFalse(b.handle_goal_text(msg, plan))
        [(row, opts)] = goals.appended
        self.assertEqual(row[7], "Командна")
        self.assertEqual(row[10], "123;456;789")
        self.assertEqual(row[12], "123")
        self.assertEqual(row[16:19], [plan, "", ""])
        self.assertEqual(before, {k: v for k, v in user.items() if k != "pending_goal"})
        for worker in [123, 456, 789, 999]:
            message = self.message(b.EVENTS_STATUS_TEXT)
            message.from_user.id = worker
            b.handle_text(message)
            self.assertEqual(b.bot.sent[-1][1].count(plan), int(worker != 999))
        msg.from_user.id = 456
        b.handle_text(msg)
        self.assertIn(plan, b.bot.sent[-1][1])
        self.assertFalse(b.users["456"]["shift_started"])
        report = "\n".join(b.daily_shift_report_parts(msg.chat.id, b.now_dt().date(), include_open=True))
        self.assertEqual(report.count(plan), 1)
        self.assertIn("Іван; Роман; Марко", report)
        self.assertLess(report.index(plan), report.index("ще на зміні"))

    def test_goal_back_to_personal_clears_team_and_repeated_press_is_safe(self):
        b = self.module
        msg, user, goals, click = self.goal_flow()
        for step in ["type:team", "team:1", "team:done", "back", "back", "type:personal", "type:personal"]:
            click(step)
        b.handle_text(self.message("Перевірити кріплення"))
        b.handle_goal_callback(self.callback(msg, "g:done"))
        self.assertEqual(len(goals.appended), 1)
        self.assertEqual(goals.appended[0][0][10], "123")

    def test_two_simultaneous_goals_ignore_foreign_prompt_reply_and_other_topic(self):
        b = self.module
        msg, user, goals, click = self.goal_flow()
        other = self.message(b.SHIFT_GOAL_TEXT)
        other.from_user.id = 456
        other_user = self.active_shift_user(other)
        b.handle_text(other)
        b.handle_goal_callback(self.callback(other, "g:type:personal"))
        self.assertEqual(other_user["pending_goal"]["stage"], "home")
        click("type:personal")
        wrong = self.message("Сторонній текст")
        wrong.reply_to_message = types.SimpleNamespace(message_id=other_user["pending_goal"]["goal_message_id"])
        self.assertFalse(b.handle_goal_text(wrong, wrong.text))
        self.assertFalse(b.handle_goal_text(self.bot_topic_message(), wrong.text))
        self.assertFalse(b.handle_goal_text(other, wrong.text))
        click("cancel")
        self.assertFalse(b.handle_goal_text(msg, "Після скасування"))
        self.assertFalse(goals.appended)

    def test_goal_no_save_after_change_of_shift_or_timeout_or_menu_navigation(self):
        b = self.module
        msg, user, goals, click = self.goal_flow()
        click("type:personal")
        user["pending_goal"]["expires"] = b.now_dt() - b.timedelta(seconds=1)
        self.assertFalse(b.handle_goal_text(msg, "Пізно"))
        b.handle_text(msg)
        click("new")
        click("type:personal")
        user["shift_id"] = "different-shift"
        self.assertFalse(b.handle_goal_text(msg, "Інша зміна"))
        b.handle_text(msg)
        click("new")
        click("type:personal")
        b.handle_text(self.message(b.EVENTS_STATUS_TEXT))
        self.assertFalse(b.handle_goal_text(msg, "Звичайна розмова"))
        self.assertFalse(goals.appended)

    def test_goal_sheet_failure_keeps_shift_and_allows_retry(self):
        b = self.module
        msg, user, goals, click = self.goal_flow()
        click("type:personal")
        with patch.object(goals, "append_row", side_effect=RuntimeError("offline")):
            b.handle_text(self.message("План"))
        self.assertIn("Не вдалося", b.bot.sent[-1][1])
        self.assertTrue(user["shift_started"])
        b.handle_text(self.message("План"))
        self.assertEqual(len(goals.appended), 1)

    def test_text_goal_long_status_report_and_close_prompt_fit_telegram(self):
        b = self.module
        msg, user, goals, click = self.goal_flow()
        click("type:personal")
        plan = "A" + "&" * 4088 + "кінець"
        b.handle_text(self.message(plan))
        b.bot.sent.clear()
        b.show_status(msg)
        self.assertIn(plan, "".join(m[1] for m in b.bot.sent))
        b.send_shift_report_prompt(msg, {"worker": user["shift_worker"], "fact_indexes": [],
                                         "goals": b.goals_for_active_shift(user, 123)})
        self.assertIn("Повний план", b.bot.sent[-1][1])
        self.assertTrue(all(len(m[1]) <= 4096 for m in b.bot.sent))
        parts = b.daily_shift_report_parts(msg.chat.id, b.now_dt().date(), include_open=True)
        self.assertTrue(all(len(p) <= 3900 for p in parts))
        self.assertEqual("".join(parts).count("&amp;"), plan.count("&"))
        self.assertIn("кінець", "".join(parts))

    def test_daily_report_plans_first_once_and_scoped_to_surviving_shifts(self):
        b = self.module
        msg, user, goals, click = self.goal_flow()
        click("type:team")
        click("team:1")
        click("team:done")
        b.handle_text(self.message("Монтаж <кутів> & сітки"))
        row = goals.records[0]
        goals.records.extend([dict(row), dict(row, goal_id="other", shift_id="foreign", підпроцес="Чужий"),
                              dict(row, goal_id="past", дата="25.09.2026", підпроцес="Вчора"),
                              dict(row, goal_id="skip", shift_id="skip", підпроцес="Виключений")])
        chat = str(msg.chat.id)
        record = {"shift_id": row["shift_id"], "дата": row["дата"], "telegram_chat_id": chat,
                  "telegram_user_id": "123", "працівник": "Іван", "що зроблено": "Встановили",
                  "кінець зміни": "26.09.2026 18:00:00"}
        reports = FakeWorksheet(b.SHIFT_REPORT_SHEET, b.SHIFT_REPORT_HEADERS, [
            record, dict(record, shift_id="foreign", telegram_chat_id="-111"),
            dict(record, shift_id="skip", telegram_user_id="456"),
        ])
        ledger = FakeWorksheet("Зміни", [*b.SHIFT_HEADERS, "P", "Q", "R", "S", "Статус табеля"],
                               [dict(record, telegram_user_id="456", **{"Статус табеля": "ВИКЛЮЧИТИ"})])
        sheet = FakeSpreadsheet([goals, ledger, reports])
        with patch.object(b, "get_sheet", return_value=sheet):
            result = "\n".join(b.daily_shift_report_parts(chat, b.now_dt().date()))
        self.assertEqual(result.count("Монтаж &lt;кутів&gt; &amp; сітки"), 1)
        self.assertLess(result.index("Монтаж"), result.index("Встановили"))
        self.assertNotIn("Чужий", result)
        self.assertNotIn("Вчора", result)
        self.assertNotIn("Виключений", result)
        self.assertFalse(ledger.updated or ledger.appended or reports.appended)

    def test_daily_plans_match_auto_closed_ledger_by_worker_and_start(self):
        b = self.module
        msg, user, goals, click = self.goal_flow()
        click("type:personal")
        b.handle_text(self.message("Перевірити відливи"))
        day = b.now_dt().date()
        shift = {"дата": "26.09.2026", "працівник": "Іван", "чистий час": "10:00:00",
                 "початок зміни": "26.09.2026 08:00:00", "кінець зміни": "26.09.2026 18:00:00",
                 "telegram_chat_id": str(msg.chat.id), "telegram_user_id": "123"}
        ledger = FakeWorksheet("Зміни", b.SHIFT_HEADERS, [shift])
        with patch.object(b, "get_sheet", return_value=FakeSpreadsheet([goals, ledger])):
            report = b.daily_shift_report_parts(msg.chat.id, day)[0]
            self.assertLess(report.index("Перевірити відливи"), report.index("Звіт не подано"))
            shift["telegram_user_id"] = "999"
            self.assertNotIn("Перевірити відливи", b.daily_shift_report_parts(msg.chat.id, day)[0])
            with patch.object(goals, "get_all_values", side_effect=RuntimeError("offline")):
                report = b.daily_shift_report_parts(msg.chat.id, day)[0]
                self.assertIn("Плани тимчасово недоступні", report)
                self.assertIn("10:00:00", report)

    def test_my_status_shows_capture_shared_progress_without_double_counting(self):
        message = self.message(self.module.EVENTS_STATUS_TEXT)
        self.active_shift_user(message)
        fixed_now = self.module.datetime(2026, 9, 26, 12, 0, tzinfo=self.module.KYIV_TZ)
        record = dict(zip(self.module.SHIFT_GOAL_HEADERS, [
            "goal-1", "shift-test-123", "26.09.2026", "26.09.2026 08:00:00",
            "capture-2", "2 секція", "Well Place 2", "Командна", "123",
            "Іван Петренко", "123;456", "Іван Петренко; Роман Коваль", "123",
            "Іван Петренко", "🕸 Сітка", "Площина", "Перетяжка сіткою", "м²",
            100, 60, 60, "Частково", "", "",
        ]))
        spreadsheet = FakeSpreadsheet([self.goal_sheet([record])])
        original_get_sheet = self.module.get_sheet
        original_now = self.module.now_dt
        self.module.get_sheet = lambda: spreadsheet
        self.module.now_dt = lambda: fixed_now
        try:
            self.module.show_status(message)
        finally:
            self.module.get_sheet = original_get_sheet
            self.module.now_dt = original_now

        response = self.module.bot.sent[-1][1]
        self.assertIn("Захватка: 2 секція", response)
        self.assertEqual(response.count("Перетяжка сіткою"), 1)
        self.assertIn("██████░░░░ 60%", response)
        self.assertIn("Командна · У процесі", response)

    def test_close_shift_can_skip_report_and_photo_without_skipping_cleanup(self):
        message = self.message(self.module.END_SHIFT_TEXT)
        user = self.active_shift_user(message)
        workers = FakeWorksheet(
            "Працівники",
            headers=["telegram_user_id", "ПІБ", "роль", "бригада", "active"],
            records=[{
                "telegram_user_id": "123", "ПІБ": "Іван Петренко", "роль": "Майстер",
                "бригада": "Резуненко", "active": "TRUE",
            }],
        )
        spreadsheet = FakeSpreadsheet([workers])
        original_get_sheet = self.module.get_sheet
        original_now = self.module.now_dt
        self.module.get_sheet = lambda: spreadsheet
        self.module.now_dt = lambda: self.module.datetime(
            2026, 9, 26, 17, 0, tzinfo=self.module.KYIV_TZ
        )
        try:
            self.module.end_shift(message)
        finally:
            self.module.get_sheet = original_get_sheet
            self.module.now_dt = original_now

        pending = user["pending_shift_close"]
        self.assertEqual(pending["stage"], "report")
        self.assertEqual(pending["goals"], [])
        self.assertIn("Що зробили за зміну?", self.module.bot.sent[-1][1])
        self.assertTrue(self.module.handle_shift_close_text(message, self.module.SKIP_SHIFT_REPORT_TEXT))
        self.assertEqual(pending["stage"], "cleanup")
        self.assertEqual(self.module.bot.sent[-1][1], "Робоче місце прибрано?")
        self.assertEqual(
            self.module.bot.sent[-1][2]["reply_markup"].rows,
            [[self.module.CLEANUP_YES_TEXT, self.module.CLEANUP_NO_TEXT]],
        )

    def test_close_shift_collects_fact_calculates_above_100_and_marks_cleanup_no(self):
        message = self.message(self.module.END_SHIFT_TEXT)
        user = self.active_shift_user(message)
        workers = FakeWorksheet(
            "Працівники",
            headers=["telegram_user_id", "ПІБ", "роль", "бригада", "active"],
            records=[{
                "telegram_user_id": "123", "ПІБ": "Іван Петренко", "роль": "Майстер",
                "бригада": "Резуненко", "active": "TRUE",
            }],
        )
        goal_record = dict(zip(self.module.SHIFT_GOAL_HEADERS, [
            "goal-1", "shift-test-123", "26.09.2026", "26.09.2026 08:00:00",
            "capture-2", "2 секція", "Well Place 2", "Особиста", "123",
            "Іван Петренко", "123", "Іван Петренко", "123", "Іван Петренко",
            "🕸 Сітка", "Площина", "Молочко", "м²", 10, "", "", "Заплановано", "", "",
        ]))
        goals = self.goal_sheet([goal_record])
        shifts = FakeWorksheet("Зміни", headers=list(self.module.SHIFT_HEADERS))
        spreadsheet = FakeSpreadsheet([workers, goals, shifts])
        fixed_now = self.module.datetime(2026, 9, 26, 17, 0, tzinfo=self.module.KYIV_TZ)
        original_get_sheet = self.module.get_sheet
        original_now = self.module.now_dt
        self.module.get_sheet = lambda: spreadsheet
        self.module.now_dt = lambda: fixed_now
        try:
            self.module.end_shift(message)
            self.assertEqual(user["pending_shift_close"]["stage"], "report")
            self.assertIn("План: Молочко", self.module.bot.sent[-1][1])
            self.assertTrue(self.module.handle_shift_close_text(message, "12,5"))
            self.assertEqual(user["pending_shift_close"]["stage"], "photo")
            self.assertIn("125%", self.module.bot.sent[-1][1])
            self.assertEqual(
                self.module.bot.sent[-1][2]["reply_markup"].rows,
                [[self.module.ATTACH_SHIFT_PHOTO_TEXT, self.module.SKIP_SHIFT_PHOTO_TEXT]],
            )
            self.assertTrue(self.module.handle_shift_close_text(message, self.module.SKIP_SHIFT_PHOTO_TEXT))
            self.assertEqual(user["pending_shift_close"]["stage"], "cleanup")
            self.assertTrue(
                self.module.handle_shift_close_text(message, self.module.CLEANUP_NO_TEXT)
            )
        finally:
            self.module.get_sheet = original_get_sheet
            self.module.now_dt = original_now

        self.assertFalse(user["shift_started"])
        self.assertEqual(len(shifts.appended), 1)
        self.assertEqual(self.module.bot.sent[-1][2]["parse_mode"], "HTML")
        self.assertIn("\n\n<b>Цілі:</b>\n", self.module.bot.sent[-1][1])
        self.assertIn("125%", self.module.bot.sent[-1][1])
        self.assertIn("<b>Робоче місце прибрано:</b> ні", self.module.bot.sent[-1][1])
        updated = {goals.headers[column - 1]: value for _, column, value in goals.cell_updates}
        self.assertEqual(updated["факт"], 12.5)
        self.assertEqual(updated["виконання, %"], 125.0)

    def test_quick_goal_fact_and_album_keep_the_original_shift_end(self):
        module = self.module
        message = self.message(module.START_SHIFT_TEXT)
        message.message_thread_id = 777
        spreadsheet = self.selected_capture_spreadsheet()
        goals = self.goal_sheet()
        shifts = FakeWorksheet("Зміни", headers=list(module.SHIFT_HEADERS))
        spreadsheet.sheets.update({goals.title: goals, shifts.title: shifts})
        start = module.datetime(2026, 12, 17, 8, 0, tzinfo=module.KYIV_TZ)
        end = start.replace(hour=17)
        with patch.object(module, "get_sheet", return_value=spreadsheet), patch.object(
            module, "SHEET_ID", "test-sheet"
        ), patch.object(module, "get_active_captures", return_value=[]), patch.object(
            module, "now_dt", return_value=start
        ) as now, patch.object(module.work_time_feed, "record") as record, patch.object(
            module.work_time_feed, "enabled", True
        ):
            module.handle_text(message)
            user = module.users[str(message.from_user.id)]
            self.assertFalse(user["shift_started"])
            self.assertIsNone(user["shift_start_time"])
            self.assertEqual(shifts.appended, [])
            record.assert_not_called()
            self.assertFalse(any(text.startswith("Початок зміни зафіксовано") for _, text, _ in module.bot.sent))
            self.assertIn("Яка ціль зміни?", module.bot.sent[-1][1])
            prompt_options = module.bot.sent[-1][2]
            self.assertEqual(prompt_options["reply_markup"].rows, [
                [module.GOAL_PERSONAL_TEXT, module.GOAL_TEAM_TEXT],
                [module.SKIP_SHIFT_GOAL_TEXT], [module.EVENT_CANCEL_TEXT],
            ])
            self.assertEqual(prompt_options["reply_markup"].button_rows[1][0].callback_data, module.SKIP_SHIFT_GOAL_CALLBACK)
            self.assertEqual(prompt_options["reply_parameters"].message_id, message.message_id)
            self.assertEqual(prompt_options["message_thread_id"], message.message_thread_id)
            prompt_id = module.bot.next_message_id
            message.text = "Підготувати 120 м² пінопласту"
            message.reply_to_message = types.SimpleNamespace(message_id=prompt_id + 10, from_user=None)
            module.handle_text(message)
            self.assertEqual(goals.appended, [])
            now.return_value = start.replace(minute=5)
            message.reply_to_message = types.SimpleNamespace(message_id=prompt_id)
            previous_message_count = len(module.bot.sent)
            with patch.object(module, "select_capture") as select_capture:
                module.handle_text(message)
                select_capture.assert_not_called()
            message.reply_to_message = None
            self.assertEqual(len(module.bot.sent), previous_message_count + 1)
            confirmation = module.bot.sent[-1][1]
            self.assertEqual(confirmation.splitlines(), [
                "Початок зміни зафіксовано.", f"Працівник: {user['shift_worker']['name']}",
                f"Захватка: {user['shift_capture']['name']}", "Час: 17.12.2026 08:05:00",
            ])
            self.assertEqual(module.bot.sent[-1][2]["reply_parameters"].message_id, message.message_id)
            self.assertTrue(user["shift_started"])
            self.assertEqual(user["shift_start_time"], now.return_value)
            self.assertEqual(goals.appended[0][0][1], user["shift_id"])
            self.assertEqual(goals.appended[0][0][3], "17.12.2026 08:05:00")
            record.assert_called_once()
            self.assertEqual(goals.appended[0][0][17:20], ["м²", 120, ""])
            self.assertEqual(goals.appended[0][1]["value_input_option"], "RAW")

            now.return_value = end
            message.text = module.END_SHIFT_TEXT
            module.handle_text(message)
            now.return_value = end.replace(minute=15)
            module.handle_text(message)
            press_goal_answer(module, message, "note")
            message.text = "90 м² пінопласту; підготували площу."
            module.handle_text(message)
            press_goal_answer(module, message, "partial")
            self.assertIn("75%", module.bot.sent[-1][1])
            message.text = module.ATTACH_SHIFT_PHOTO_TEXT
            module.handle_text(message)
            photo = deepcopy(message)
            photo.photo = [types.SimpleNamespace(file_id="photo")]
            photo.media_group_id = "album-one"
            photo.message_thread_id = 778
            with patch.object(module, "handle_invoice_photo") as receive_invoice, patch.object(
                module.threading, "Timer"
            ) as timer:
                module.handle_photo(photo)
                receive_invoice.assert_called_once_with(photo)
                photo.message_thread_id = 777
                photo.message_id = 900
                module.handle_photo(photo)
                photo.message_id = 901
                module.handle_photo(photo)
                receive_invoice.assert_called_once()
                pending = module.users[str(message.from_user.id)]["pending_shift_close"]
                self.assertEqual(pending["stage"], "photo_wait")
                self.assertEqual(timer.call_count, 2)
                callback = timer.call_args.args[1]
                callback(*timer.call_args.kwargs["args"])
            self.assertEqual(module.bot.sent[-1][1], "Робоче місце прибрано?")
            message.text = module.CLEANUP_YES_TEXT
            module.handle_text(message)
            saved, options = spreadsheet.sheets[module.SHIFT_REPORT_SHEET].appended[0]
            self.assertEqual(saved[10], "900;901")
            self.assertIn("/900", saved[11])
            self.assertEqual(json.loads(saved[12])[0]["status"], "partial")
            self.assertEqual(options["value_input_option"], "RAW")
            self.assertIn("Фотозвіт додано: 2", module.bot.sent[-1][1])

            message.text = module.END_SHIFT_TEXT
            module.handle_text(message)
            self.assertEqual(len(shifts.appended), 1)
            self.assertEqual(shifts.appended[0][0][8:12], ["17.12.2026 17:00:00", "08:55:00", "00:00:00", 8.92])

    def test_group_goal_at_start_shares_only_the_plan_not_shifts_or_reports(self):
        b = self.module
        sheet = self.selected_capture_spreadsheet()
        workers = sheet.worksheet("Працівники").records
        workers.extend([
            dict(workers[0], telegram_user_id="456", ПІБ="Роман"),
            dict(workers[0], telegram_user_id="789", ПІБ="Марко", роль="Підсобник"),
        ])
        shifts = FakeWorksheet("Зміни", b.SHIFT_HEADERS)
        goals = self.goal_sheet()
        sheet.sheets.update({goals.title: goals, shifts.title: shifts})
        msg = self.message(b.START_SHIFT_TEXT)
        msg.message_thread_id = 777
        start = b.datetime(2026, 12, 19, 8, tzinfo=b.KYIV_TZ)
        plan = "Підготувати 120 м²\nМонтаж <сітки> & кутників"
        notes = ["Приклеїв сітку", "Поставив кутники", "Підніс матеріали"]
        with patch.object(b, "get_sheet", return_value=sheet), patch.object(
            b, "SHEET_ID", "test-sheet"
        ), patch.object(b, "get_active_captures", return_value=[]), patch.object(
            b, "now_dt", return_value=start
        ) as now, patch.object(b.work_time_feed, "record"):
            b.handle_text(msg)
            owner = b.users["123"]
            prompt = owner["pending_shift_start"]

            def click(action, sender=123):
                call = self.callback(msg, "g:" + action)
                call.message.message_id = prompt["prompt_id"]
                call.from_user = types.SimpleNamespace(id=sender)
                b.handle_goal_callback(call)

            click("type:team", sender=456)
            self.assertEqual(prompt["stage"], "type")
            click("type:team")
            click("team:done")
            self.assertEqual(prompt["stage"], "team")
            msg.text = "ще обираю"
            b.handle_text(msg)
            self.assertFalse(owner["shift_started"])
            for i, worker in enumerate(prompt["team_candidates"]):
                if worker["telegram_user_id"] != "123":
                    click(f"team:{i}")
            click("team:done")
            self.assertFalse(owner["shift_started"])
            msg.text = plan
            b.handle_text(msg)
            self.assertTrue(owner["shift_started"])
            self.assertFalse(any(b.users.get(uid, {}).get("shift_started") for uid in ("456", "789")))
            self.assertEqual(len(goals.records), 1)
            self.assertEqual(goals.records[0]["participant_ids"], "123;456;789")
            self.assertEqual(goals.records[0]["підпроцес"], plan)
            self.assertEqual(goals.records[0]["план"], "")
            self.assertEqual(shifts.records, [])
            for index, worker in enumerate(workers[1:], 1):
                msg.from_user.id = int(worker["telegram_user_id"])
                now.return_value = start.replace(hour=8 + index)
                msg.text = b.START_SHIFT_TEXT
                b.handle_text(msg)
                msg.text = b.SKIP_SHIFT_GOAL_TEXT
                b.handle_text(msg)
            self.assertEqual(len(goals.records), 1)
            now.return_value = start.replace(hour=17)
            for worker, note in zip(workers, notes):
                msg.from_user.id = int(worker["telegram_user_id"])
                msg.text = b.END_SHIFT_TEXT
                b.handle_text(msg)
                self.assertIn("Пункт 1 з 1", b.bot.sent[-1][1])
                self.assertIn(b.escape(plan), b.bot.sent[-1][1])
                self.assertIn("<b>Який результат за цією ціллю?</b>", b.bot.sent[-1][1])
                press_goal_answer(b, msg, "note")
                msg.text = note
                b.handle_text(msg)
                press_goal_answer(b, msg, "done")
                for answer in (b.SKIP_SHIFT_PHOTO_TEXT, b.CLEANUP_YES_TEXT):
                    msg.text = answer
                    b.handle_text(msg)
            digest = "\n".join(b.daily_shift_report_parts(msg.chat.id, start.date()))
        self.assertEqual([r["чистий час"] for r in shifts.records], ["09:00:00", "08:00:00", "07:00:00"])
        reports = sheet.worksheet(b.SHIFT_REPORT_SHEET).records
        self.assertEqual([json.loads(r[b.SHIFT_REPORT_ANSWERS])[0]["note"] for r in reports], notes)
        self.assertEqual({json.loads(r[b.SHIFT_REPORT_ANSWERS])[0]["goal_id"] for r in reports},
                         {goals.records[0]["goal_id"]})
        self.assertEqual(len({r["shift_id"] for r in reports}), 3)
        self.assertEqual(goals.cell_updates, [])
        self.assertEqual(digest.count("Спільний план"), 3)
        for worker, note in zip(workers, notes):
            block = digest.split(f"<b>{worker['ПІБ']}</b>")[1].split("────────────")[0]
            planned, actual = block.split("<b>Фактично виконано:</b>")
            self.assertIn("<b>Заплановано:</b>", planned)
            self.assertIn("Монтаж &lt;сітки&gt; &amp; кутників", planned)
            self.assertIn(note, actual)
            self.assertEqual(digest.count(note), 1)

    def test_personal_opening_can_be_cancelled_or_completed_without_confirmation(self):
        b = self.module
        message = self.message(b.START_SHIFT_TEXT)
        message.message_thread_id = 777
        sheet = self.selected_capture_spreadsheet()
        goals = self.goal_sheet()
        sheet.sheets[goals.title] = goals
        with patch.object(b, "get_sheet", return_value=sheet), patch.object(
            b, "SHEET_ID", "test-sheet"
        ), patch.object(b.work_time_feed, "record"):
            b.handle_text(message)
            user = b.users["123"]
            call = self.callback(message, "g:type:personal")
            call.message.message_id = user["pending_shift_start"]["prompt_id"]
            b.handle_goal_callback(call)
            self.assertEqual(user["pending_shift_start"]["stage"], "text")
            call.data = "g:cancel"
            b.handle_goal_callback(call)
            self.assertIsNone(user["pending_shift_start"])
            self.assertFalse(user["shift_started"])
            self.assertFalse(goals.records)
            b.handle_text(message)
            call.data = "g:type:personal"
            call.message.message_id = user["pending_shift_start"]["prompt_id"]
            b.handle_goal_callback(call)
            message.text = "Підготувати основу"
            b.handle_text(message)
            self.assertTrue(user["shift_started"])
            self.assertEqual(goals.records[0]["participant_ids"], "123")
            self.assertEqual(sum("Початок зміни зафіксовано" in text for _, text, _ in b.bot.sent), 1)

    def test_shared_numeric_goal_does_not_copy_another_workers_progress(self):
        b = self.module
        message = self.message(b.END_SHIFT_TEXT)
        user = self.active_shift_user(message)
        goals = self.goal_sheet([{
            "goal_id": "group", "shift_id": "other", "responsible_id": "456",
            "participant_ids": "123;456", "дата": "26.09.2026", "підпроцес": "Поклейка",
            "план": 100, "факт": 40, "одиниця": "м²",
        }])
        sheet = FakeSpreadsheet([goals])
        with patch.object(b, "get_sheet", return_value=sheet), patch.object(
            b, "get_worker", return_value=user["shift_worker"]
        ), patch.object(b, "now_dt", return_value=user["shift_start_time"].replace(hour=17)):
            b.end_shift(message)
            self.assertIn("Спільний план: Поклейка", b.bot.sent[-1][1])
            pending = user["pending_shift_close"]
            self.assertFalse(pending["fact_indexes"])
            b.handle_shift_close_text(message, "Підготував клей")
            self.assertEqual(pending["stage"], "photo")
            self.assertEqual(b.shift_report_figures(pending["goals"]), [])
            self.assertEqual(goals.records[0]["факт"], 40)
            self.assertFalse(goals.cell_updates)

    def test_quick_goal_can_skip_in_its_topic_without_sheet_reads(self):
        module = self.module
        message = self.message(module.SKIP_SHIFT_GOAL_TEXT)
        message.message_thread_id = 777
        user = module.get_user(message.from_user.id, "Іван Петренко")
        user["selected_capture"] = {"name": "Стіна 3", "project": "Well Place 2"}
        other_topic = deepcopy(message)
        other_topic.message_thread_id = 778
        with patch.object(module, "select_capture", return_value=False) as select_capture, patch.object(
            module, "append_shift_goal"
        ) as save, patch.object(module, "get_worker", return_value=None):
            module.start_shift(message)
            module.handle_text(other_topic)
            self.assertIsNotNone(user["pending_shift_start"])
            self.assertFalse(user["shift_started"])
            select_capture.reset_mock()
            module.handle_text(message)
            select_capture.assert_not_called()
            save.assert_not_called()
        self.assertIsNone(user["pending_shift_start"])
        self.assertTrue(user["shift_started"])
        self.assertTrue(module.bot.sent[-1][1].startswith("Початок зміни зафіксовано.\n"))

    def test_plain_group_goal_confirms_shift_in_same_topic(self):
        module = self.module
        message = self.message(module.START_SHIFT_TEXT)
        message.message_thread_id = 777
        user = module.get_user(message.from_user.id, "Іван Петренко")
        user["selected_capture"] = {"name": "Стіна 3", "project": "Well Place 2"}
        with patch.object(module, "get_worker", return_value=None), patch.object(
            module, "append_shift_goal"
        ) as save, patch.object(module, "get_active_captures", return_value=[]):
            module.handle_text(message)
            message.text = "текст"
            unrelated = deepcopy(message)
            unrelated.message_thread_id = 778
            module.handle_text(unrelated)
            self.assertFalse(user["shift_started"])
            save.assert_not_called()
            module.handle_text(message)
        save.assert_called_once()
        self.assertEqual(save.call_args.args[1]["subprocess"], "текст")
        self.assertTrue(user["shift_started"])
        options = module.bot.sent[-1][2]
        self.assertEqual(options["message_thread_id"], 777)
        self.assertIn("Захватка: Стіна 3", module.bot.sent[-1][1])

    def test_inline_skip_starts_only_the_worker_shift_and_cannot_be_replayed(self):
        module = self.module
        message = self.message(module.START_SHIFT_TEXT)
        message.message_thread_id = 777
        user = module.get_user(message.from_user.id, "Іван Петренко")
        user["selected_capture"] = {"name": "Стіна 3", "project": "Well Place 2"}
        with patch.object(module, "get_worker", return_value=None), patch.object(module, "append_shift_goal") as save:
            module.start_shift(message)
            options = module.bot.sent[-1][2]
            button = options["reply_markup"].button_rows[1][0]
            callback = types.SimpleNamespace(
                id="callback-1", data=button.callback_data,
                message=types.SimpleNamespace(message_id=module.bot.next_message_id, chat=message.chat),
                from_user=types.SimpleNamespace(id=456),
            )
            module.skip_shift_goal_callback(callback)
            self.assertFalse(user["shift_started"])
            self.assertTrue(module.bot.answered_callbacks[-1][2]["show_alert"])
            callback.from_user = message.from_user
            callback.message.message_id += 1
            module.skip_shift_goal_callback(callback)
            self.assertFalse(user["shift_started"])
            callback.message.message_id -= 1
            module.skip_shift_goal_callback(callback)
            self.assertTrue(user["shift_started"])
            self.assertEqual(user["shift_thread_id"], 777)
            self.assertEqual(module.bot.sent[-1][2]["message_thread_id"], 777)
            self.assertIsNone(module.bot.edited[-1][1]["reply_markup"])
            sent_count = len(module.bot.sent)
            module.skip_shift_goal_callback(callback)
            self.assertEqual(len(module.bot.sent), sent_count)
            save.assert_not_called()

    def test_failed_goal_save_leaves_shift_unopened_until_retry(self):
        module = self.module
        message = self.message(module.START_SHIFT_TEXT)
        message.message_thread_id = 777
        user = module.get_user(message.from_user.id, "Іван Петренко")
        user["selected_capture"] = {"name": "Стіна 3", "project": "Well Place 2"}
        with patch.object(module, "get_worker", return_value=None), patch.object(
            module, "append_shift_goal", side_effect=[RuntimeError("sheet unavailable"), "goal-1"]
        ) as save:
            module.start_shift(message)
            module.end_shift(message)
            self.assertIn("Немає активної зміни", module.bot.sent[-1][1])
            self.assertIsNotNone(user["pending_shift_start"])
            message.text = "Підготувати площу"
            message.reply_to_message = types.SimpleNamespace(message_id=user["pending_shift_start"]["prompt_id"])
            module.handle_text(message)
            self.assertFalse(user["shift_started"])
            self.assertIsNone(user["shift_start_time"])
            self.assertIn("Зміна ще не відкрита", module.bot.edited[-1][0])
            message.reply_to_message.message_id = user["pending_shift_start"]["prompt_id"]
            module.handle_text(message)
        self.assertEqual(save.call_count, 2)
        self.assertTrue(user["shift_started"])
        self.assertIsNone(user["pending_shift_start"])

    def test_delegated_goal_is_assigned_to_shift_worker_at_selected_time(self):
        module = self.module
        message = self.message(module.START_SHIFT_TEXT)
        worker = {"telegram_user_id": "999", "name": "Майстер"}
        start = module.now_dt() - module.timedelta(hours=1)
        capture = {"name": "Стіна 3", "project": "Well Place 2"}
        spreadsheet = FakeSpreadsheet([self.goal_sheet()])
        with patch.object(module, "get_sheet", return_value=spreadsheet):
            module.start_shift(message, worker, start, capture)
            self.assertFalse(module.users["999"]["shift_started"])
            message.text = "Закріпити 2 шт. опор"
            message.reply_to_message = types.SimpleNamespace(message_id=module.bot.next_message_id)
            module.handle_text(message)
        goal, _ = spreadsheet.worksheet(module.SHIFT_GOALS_SHEET).appended[0]
        self.assertEqual(goal[8], str(message.from_user.id))
        self.assertEqual(goal[10:14], ["999", "Майстер", "999", "Майстер"])
        self.assertEqual(module.users["999"]["shift_start_time"], start)
        self.assertFalse(module.users[str(message.from_user.id)]["shift_started"])

    def test_zero_goal_fact_is_not_a_missing_fact(self):
        goal = self.module.goal_record({"план": 120, "факт": 0})
        self.assertEqual(goal["actual"], 0)
        self.assertEqual(goal["percentage"], 0)
        self.assertIsNone(self.module.goal_record({"план": 120, "факт": ""})["actual"])

    def test_skipping_an_ambiguous_fact_keeps_the_work_report(self):
        module = self.module
        message = self.message(module.END_SHIFT_TEXT)
        user = self.active_shift_user(message)
        goal = {
            "name": "Підготовка", "subprocess": "Пінопласт", "unit": "м²", "target": 120,
            "actual": None, "percentage": None, "responsible_id": "123",
        }
        now = user["shift_start_time"].replace(hour=17)
        worker = dict(user["shift_worker"])
        with patch.object(module, "get_worker", return_value=worker), patch.object(
            module, "goals_for_active_shift", return_value=[goal]
        ), patch.object(module, "now_dt", return_value=now), patch.object(module, "update_goal_actual") as save:
            module.end_shift(message)
            note = "90 м² пінопласту; 2 шт. закладних"
            module.handle_shift_close_text(message, note)
            self.assertEqual(user["pending_shift_close"]["stage"], "fact")
            module.handle_shift_close_text(message, module.SKIP_SHIFT_FACT_TEXT)
            self.assertEqual(user["pending_shift_close"]["stage"], "photo")
            self.assertEqual(user["pending_shift_close"]["report"], note)
            save.assert_not_called()

    def test_report_storage_failure_does_not_lose_or_duplicate_shift_hours(self):
        module = self.module
        message = self.message(module.END_SHIFT_TEXT)
        user = self.active_shift_user(message)
        end = user["shift_start_time"].replace(hour=17)
        spreadsheet = FakeSpreadsheet([FakeWorksheet("Зміни", headers=list(module.SHIFT_HEADERS))])
        with patch.object(module, "get_sheet", return_value=spreadsheet), patch.object(
            module, "get_worker", return_value=user["shift_worker"]
        ), patch.object(module, "save_shift_report", side_effect=RuntimeError("unavailable")), patch.object(
            module, "now_dt", return_value=end
        ):
            module.end_shift(message)
            module.handle_shift_close_text(message, "Організував роботу бригади.")
            module.handle_shift_close_text(message, module.SKIP_SHIFT_PHOTO_TEXT)
            module.handle_shift_close_text(message, module.CLEANUP_YES_TEXT)
            self.assertIn("Години записано. Не вдалося зберегти звіт", module.bot.sent[-1][1])
            module.end_shift(message)
        self.assertFalse(user["shift_started"])
        self.assertEqual(len(spreadsheet.worksheet("Зміни").appended), 1)

    def test_work_time_details_reads_only_the_current_group_without_sheet_writes(self):
        module = self.module
        message = self.bot_topic_message()
        user = self.active_shift_user(message)
        chat_id = str(message.chat.id)
        user.update({"shift_chat_id": message.chat.id, "shift_id": "live-shift"})
        today = user["shift_start_time"].strftime("%d.%m.%Y")
        goal_headers = list(module.SHIFT_GOAL_HEADERS)
        goal = {"shift_id": "live-shift", "підпроцес": "Підготувати площу", "план": 120, "факт": "",
                "goal_id": "shared-1", "дата": today, "participant_ids": "123;456"}
        goals = FakeWorksheet(module.SHIFT_GOALS_SHEET, goal_headers, [
            goal, dict(goal), dict(goal, goal_id="deleted", статус="Скасовано"),
            dict(goal, goal_id="external", shift_id="external-shift")])
        closed = dict(zip(module.SHIFT_REPORT_HEADERS, [
            "closed-shift", today, "456", "Майстер", "Стіна 3", chat_id,
            f"{today} 17:00:00", "Звіт з нашої групи", "", "Так", "6;7",
            f"https://t.me/c/{chat_id[4:]}/6\nhttps://t.me/c/1/7",
        ]))
        foreign = dict(closed, shift_id="external-shift", telegram_chat_id="-1001")
        reports = FakeWorksheet(module.SHIFT_REPORT_SHEET, module.SHIFT_REPORT_HEADERS, [closed, foreign])
        spreadsheet = FakeSpreadsheet([goals, reports])
        with patch.object(module, "get_sheet", return_value=spreadsheet), patch.object(
            module.work_time_feed, "chat_id", chat_id
        ), patch.object(module, "now_dt", return_value=user["shift_start_time"]):
            details = {row["id"]: row for row in module.read_work_time_details()}
        self.assertEqual(set(details), {"live-shift", "closed-shift"})
        self.assertIsNone(details["live-shift"]["goals"][0]["actual"])
        for shift in details.values():
            self.assertEqual([g["goal_id"] for g in shift["goals"]], ["shared-1"])
            self.assertTrue(shift["goals"][0]["shared"])
        self.assertEqual(details["closed-shift"]["photos"], [f"https://t.me/c/{chat_id[4:]}/6"])
        self.assertEqual(spreadsheet.created, [])
        self.assertEqual(goals.appended + reports.appended + goals.updated + reports.updated, [])

    def test_work_time_keeps_goal_text_after_automatic_close_without_a_report(self):
        b = self.module
        day = b.datetime(2026, 12, 25, 18, tzinfo=b.KYIV_TZ)
        chat_id = str(b.WEATHER_CHAT_ID)
        goal = dict(zip(b.SHIFT_GOAL_HEADERS, [
            "goal-tag-active", "shift-ours", "25.12.2026", "25.12.2026 08:00:00",
            "A", "Стіна 4", "Well Place", "Особиста", "123", "Роман", "123", "Роман",
            "123", "Роман", "", "", "Зробити відкоси", "", "", "", "", "Заплановано",
        ]))
        goals = self.goal_sheet([goal, dict(goal, goal_id="goal-tag-cancelled", статус="Скасовано")])
        record = dict(zip(b.SHIFT_HEADERS, [
            "25.12.2026", "Роман", "Майстер", "09:00:00", "Стіна 4", "Well Place", "",
            "25.12.2026 08:00:00", "25.12.2026 18:00:00", "10:00:00", "01:00:00", "9", "123", chat_id,
        ]))
        ledger = FakeWorksheet("Зміни", b.SHIFT_HEADERS, [record])
        with patch.object(b, "get_sheet", return_value=FakeSpreadsheet([goals, ledger])), \
                patch.object(b, "now_dt", return_value=day), patch.object(b.work_time_feed, "chat_id", chat_id):
            detail, = b.read_work_time_details()
            self.assertEqual(detail["id"], "shift-ours")
            self.assertEqual([item["title"] for item in detail["goals"]], ["Зробити відкоси"])
            record["telegram_chat_id"] = "-1001"
            self.assertEqual(b.read_work_time_details(), [])
        self.assertFalse(ledger.appended or ledger.updated)

    def test_group_tags_reach_partners_with_only_ledger_rows_without_duplicating_shifts(self):
        b = self.module
        day = "25.12.2026"
        chat_id = str(b.WEATHER_CHAT_ID)
        plan = {"goal_id": "goal-tag-1", "shift_id": "shift-owner", "дата": day,
                "початок зміни": f"{day} 08:30:00", "створено": f"{day} 10:30:00",
                "responsible_id": "123", "participant_ids": "123;456;789;999", "захватка": "Стіна 4",
                "підпроцес": "Поклеїти утеплювач", "план": 12, "факт": 8}
        goals = self.goal_sheet([plan, dict(plan, goal_id="goal-tag-2", підпроцес="Зробити відкоси"),
                                 dict(plan, goal_id="goal-tag-other", shift_id="other-chat",
                                      responsible_id="999", підпроцес="Не з цієї групи")])
        reports = FakeWorksheet(b.SHIFT_REPORT_SHEET, b.SHIFT_REPORT_HEADERS, [{
            "shift_id": "shift-owner", "дата": day, "telegram_user_id": "123", "захватка": "Стіна 4",
            "telegram_chat_id": chat_id, "кінець зміни": f"{day} 17:00:00",
        }])

        def shift(uid, start, end, chat=chat_id, excluded=""):
            return {"дата": day, "telegram_user_id": uid, "захватка": "Стіна 4", "telegram_chat_id": chat,
                    "початок зміни": f"{day} {start}:00", "кінець зміни": f"{day} {end}:00", "Виключення": excluded}

        ledger = FakeWorksheet("Зміни", b.SHIFT_HEADERS + ["P", "Q", "R", "S", "Виключення"], [
            shift("123", "08:30", "17:00"),
            shift("456", "08:00", "09:00"),
            shift("456", "10:00", "18:00"),
            shift("789", "08:30", "18:00", excluded="ВИКЛЮЧИТИ"),
            shift("999", "08:30", "18:00", chat="-1001"),
            shift("888", "08:30", "18:00"),
        ])
        book = FakeSpreadsheet([goals, reports, ledger])
        now = b.datetime(2026, 12, 25, 19, tzinfo=b.KYIV_TZ)
        with patch.object(b, "get_sheet", return_value=book), patch.object(b, "now_dt", return_value=now), \
                patch.object(b.work_time_feed, "chat_id", chat_id):
            details = {r["worker_id"]: r for r in b.read_work_time_details()}
            self.assertEqual([g["goal_id"] for g in b.goals_for_user_date(456, now.date())][:2],
                             ["goal-tag-1", "goal-tag-2"])
        self.assertEqual(set(details), {"123", "456"})
        for item in details.values():
            self.assertEqual([g["goal_id"] for g in item["goals"]], ["goal-tag-1", "goal-tag-2"])
        self.assertEqual(details["456"]["start"], now.replace(hour=10).timestamp())
        self.assertEqual(details["456"]["end"], now.replace(hour=18).timestamp())
        self.assertEqual([g["actual"] for g in details["456"]["goals"]], [None, None])
        self.assertFalse(goals.appended or reports.appended or ledger.appended or ledger.updated)

    def test_archive_sync_copies_older_group_titles_for_each_worker_without_reports(self):
        b = self.module
        day, chat = "23.12.2026", str(b.WEATHER_CHAT_ID)
        plan = {"goal_id": "goal-tag-archive", "shift_id": "shift-lead", "дата": day,
                "початок зміни": f"{day} 08:30:00", "створено": f"{day} 09:00:00",
                "responsible_id": "123", "participant_ids": "123;456;789", "захватка": "Стіна 4",
                "підпроцес": "Підготувати відкоси"}
        goals = self.goal_sheet([plan, dict(plan, goal_id="goal-tag-2", підпроцес="Поставити кутники")])
        reports = FakeWorksheet(b.SHIFT_REPORT_SHEET, b.SHIFT_REPORT_HEADERS, [{
            "shift_id": "shift-lead", "дата": day, "telegram_user_id": "123", "захватка": "Стіна 4",
            "telegram_chat_id": chat, "кінець зміни": f"{day} 17:00:00", "що зроблено": "Приватний звіт",
        }])
        ledger = FakeWorksheet("Зміни", b.SHIFT_HEADERS, [
            {"дата": day, "telegram_user_id": uid, "захватка": "Стіна 4", "telegram_chat_id": scope,
             "початок зміни": f"{day} 08:30:00", "кінець зміни": f"{day} 17:00:00"}
            for uid, scope in [("123", chat), ("456", chat), ("789", "-1001")]
        ])
        now = b.datetime(2026, 12, 25, 19, tzinfo=b.KYIV_TZ)
        with patch.object(b, "get_sheet", return_value=FakeSpreadsheet([goals, reports, ledger])), \
                patch.object(b, "now_dt", return_value=now), patch.object(b.work_time_feed, "chat_id", chat):
            recent, archive = b.read_work_time_details(include_archive=True)
        self.assertEqual(recent, [])
        self.assertEqual(archive, {
            "2026-12-23": [{"worker_id": uid, "titles": ["Підготувати відкоси", "Поставити кутники"]}
                           for uid in ("123", "456")],
        })
        self.assertFalse(ledger.appended or ledger.updated or reports.updated)

    def test_daily_report_is_scoped_to_work_group_and_escapes_notes(self):
        module = self.module
        message = self.bot_topic_message(module.SHIFT_REPORT_TEXT)
        user = self.active_shift_user(message)
        user["shift_chat_id"] = message.chat.id
        row = dict(zip(module.SHIFT_REPORT_HEADERS, [
            "shift-1", "26.09.2026", "8", "Майстер", "Стіна 3", str(message.chat.id),
            "26.09.2026 17:00:00", "<перевірив>", "90 із 120 м² · 75%", "Так", "", "",
        ]))
        other_chat = dict(row, telegram_chat_id="-1001", працівник="Інша група")
        report = FakeWorksheet(module.SHIFT_REPORT_SHEET, module.SHIFT_REPORT_HEADERS, [row, other_chat])
        with patch.object(module, "get_sheet", return_value=FakeSpreadsheet([report])), patch.object(
            module, "now_dt", return_value=user["shift_start_time"]
        ):
            module.handle_text(message)
        text = module.bot.sent[-1][1]
        self.assertIn("&lt;перевірив&gt;", text)
        self.assertIn("75%", text)
        self.assertIn("ще на зміні", text)
        self.assertNotIn("Інша група", text)

    def test_events_today_groups_shifts_by_worker_counts_missing_and_respects_ledger(self):
        module = self.module
        message = self.message(module.SHIFT_REPORT_TEXT)
        message.message_thread_id = None
        day = "26.09.2026"
        end = day + " 10:00:00"
        chat = str(message.chat.id)
        row = dict(zip(module.SHIFT_REPORT_HEADERS, [
            "one", day, "123", "Майстер", "АТБ", chat, end, "Поклейка", "10 із 20 · 50%", "Так", "", "",
        ]))
        second = dict(row, shift_id="two", захватка="Стіна 3", **{"кінець зміни": day + " 17:00:00"})
        skipped = dict(row, shift_id="skip", telegram_user_id="55", працівник="Виключений")
        reports = FakeWorksheet(module.SHIFT_REPORT_SHEET, module.SHIFT_REPORT_HEADERS,
                                [row, row, second, skipped, dict(row, shift_id="old", дата="25.09.2026")])
        ledger = {"дата": day, "працівник": "Майстер", "чистий час": "02:00:00", "кінець зміни": end,
                  "telegram_chat_id": chat, "telegram_user_id": "123"}
        shifts = FakeWorksheet("Зміни", [*module.SHIFT_HEADERS, "P", "Q", "R", "S", "Статус табеля"], [
            ledger, dict(ledger, працівник="Без опису", telegram_user_id="456"),
            dict(ledger, telegram_user_id="55", **{"Статус табеля": "ВИКЛЮЧИТИ"}),
            dict(ledger, працівник="Інша група", telegram_chat_id="-1001"),
        ])
        sheet = FakeSpreadsheet([reports, shifts])
        with patch.object(module, "get_sheet", return_value=sheet), patch.object(
            module, "now_dt", return_value=module.datetime(2026, 9, 26, 18, tzinfo=module.KYIV_TZ)
        ):
            module.handle_text(message)
        _, text, options = module.bot.sent[-1]
        self.assertIn("Працівників: 2 · Закрито змін: 3", text)
        self.assertIn("Зі звітом: 2 · Без звіту: 1", text)
        self.assertIn("Звіт не подано", text)
        self.assertEqual(text.count("<b>Майстер</b>"), 1)
        self.assertEqual(text.count("<b>Заплановано:</b>"), 2)
        self.assertEqual(text.count("<b>Фактично виконано:</b>"), 2)
        self.assertEqual(text.count("Поклейка"), 2)
        self.assertIn("Стіна 3", text)
        self.assertNotIn("Виключений", text)
        self.assertNotIn("Інша група", text)
        self.assertNotIn("message_thread_id", options)
        self.assertEqual(options["reply_markup"].rows, module.events_keyboard().rows)
        self.assertFalse(sheet.created or shifts.appended or reports.appended or shifts.updated or reports.updated)

    def test_sunday_morning_reports_saturday_not_today_and_never_repeats_on_next_tick(self):
        module = self.module
        message = self.message()
        person = self.active_shift_user(message)
        person["shift_chat_id"] = message.chat.id
        sunday = module.datetime(2026, 9, 27, 6, tzinfo=module.KYIV_TZ)
        person["shift_start_time"] = sunday
        row = dict(zip(module.SHIFT_REPORT_HEADERS, [
            "one", "26.09.2026", "8", "Майстер", "Захватка", str(message.chat.id),
            "26.09.2026 17:00:00", "Змонтували", "10 із 12", "Так", "", "",
        ]))
        reports = FakeWorksheet(module.SHIFT_REPORT_SHEET, module.SHIFT_REPORT_HEADERS, [
            row, dict(row, shift_id="today", дата="27.09.2026", працівник="Сьогодні"),
        ])
        goals = self.goal_sheet([
            {"goal_id": "g1", "shift_id": "one", "дата": "26.09.2026", "учасники": "Майстер", "підпроцес": "Монтаж"},
            {"goal_id": "g2", "shift_id": "today", "дата": "27.09.2026", "підпроцес": "Не вчора"},
        ])
        with patch.object(module, "get_sheet", return_value=FakeSpreadsheet([reports, goals])) as read, patch.object(
            module, "now_dt", side_effect=[sunday.replace(hour=5, minute=59), sunday, sunday.replace(second=30)]
        ), patch.object(module.time, "sleep", side_effect=[None, None, StopIteration]):
            with self.assertRaises(StopIteration):
                module.morning_report_scheduler()
        read.assert_called_once()
        self.assertEqual(len(module.bot.sent), 1)
        chat, text, options = module.bot.sent[0]
        self.assertEqual(chat, message.chat.id)
        self.assertNotIn("message_thread_id", options)
        self.assertIn("26.09.2026", text)
        self.assertLess(text.index("Монтаж"), text.index("Змонтували"))
        self.assertNotIn("Не вчора", text)
        self.assertNotIn("Сьогодні", text)
        self.assertNotIn("ще на зміні", text)
        self.assertEqual(reports.appended, [])

    def test_morning_retry_and_change_of_year(self):
        module = self.module
        current = module.datetime(2027, 1, 1, 6, tzinfo=module.KYIV_TZ)
        with patch.object(module, "now_dt", return_value=current), patch.object(
            module, "daily_shift_report_parts", side_effect=[RuntimeError(), ["one", "two"]]
        ) as build, patch.object(module.bot, "send_message", side_effect=[None, RuntimeError(), None]) as send, \
                patch.object(module, "EVENTS_THREAD_ID", "42"), patch.object(
                    module.time, "sleep", side_effect=[None, None, None, StopIteration]
                ):
            with self.assertRaises(StopIteration):
                module.morning_report_scheduler()
        self.assertEqual(build.call_count, 2)
        self.assertEqual(str(build.call_args.args[1]), "2026-12-31")
        self.assertEqual([call.args[1] for call in send.call_args_list], ["one", "two", "two"])
        self.assertEqual(send.call_args.kwargs["message_thread_id"], 42)

    def test_daily_report_long_html_and_empty_day(self):
        module = self.module
        day = module.datetime(2026, 12, 3).date()
        chat = module.EVENTS_CHAT_ID
        row = {"shift_id": "id", "дата": "03.12.2026", "telegram_chat_id": chat, "працівник": "A&B",
               "що зроблено": "&" * 700, "цілі": "<" * 900 + "кінець"}
        sheet = FakeSpreadsheet([FakeWorksheet(module.SHIFT_REPORT_SHEET, module.SHIFT_REPORT_HEADERS, [row])])
        with patch.object(module, "get_sheet", return_value=sheet):
            parts = module.daily_shift_report_parts(chat, day)
            empty = module.daily_shift_report_parts(chat, day + module.timedelta(days=1))
        self.assertGreater(len(parts), 1)
        for part in parts:
            self.assertLessEqual(len(part), 3900)
            self.assertIn("<b>A&amp;B</b>", part)
        self.assertIn("кінець", parts[-1])
        self.assertIn("змін немає", empty[0])
        self.assertFalse(sheet.created)

    def test_shift_close_summary_matches_approved_same_day_layout(self):
        start = self.module.datetime(2026, 11, 30, 14, 8, 51, tzinfo=self.module.KYIV_TZ)
        end = start.replace(hour=22, minute=32, second=27)
        user = {
            "full_name": "Афоня",
            "shift_start_time": start,
            "shift_capture": {"name": "Загальні роботи"},
            "total_break": self.module.timedelta(hours=6),
        }
        total = self.module.timedelta(hours=8, minutes=24)
        summary = self.module.shift_close_summary(
            user, end, total, total - user["total_break"], cleanup=True,
        )

        self.assertEqual(summary, (
            "<b>Афоня · Зміну закрито</b>\n"
            "<b>Відпрацьовано: 2 год 24 хв</b>\n\n"
            "<b>Дата:</b> 30.11.2026\n"
            "<b>Захватка:</b> Загальні роботи\n"
            "<b>Зміна:</b> 14:08–22:32 (8 год 24 хв)\n"
            "<b>Перерви:</b> 6 год\n"
            "<b>Робоче місце прибрано:</b> так\n"
            "<b>Загальні роботи:</b> 2 год 24 хв"
        ))

    def test_delegated_close_reports_subject_and_both_dates_without_changing_saved_time(self):
        message = self.message()
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        start = self.module.datetime(2026, 11, 30, 22, 30, 15, tzinfo=self.module.KYIV_TZ)
        end = (start + self.module.timedelta(hours=4)).replace(second=20)
        worker = {"telegram_user_id": "999", "name": "Майстер & бригадир"}
        subject = self.module.get_user(worker["telegram_user_id"], worker["name"])
        subject.update({
            "shift_started": True,
            "shift_start_time": start,
            "shift_capture": {"name": "Секція <2>", "project": "Well Place 2"},
        })
        pending = {"subject_user_id": "999", "worker": worker, "shift_end": end,
                   "cleanup": True, "goals": []}
        shifts = FakeWorksheet("Зміни", headers=list(self.module.SHIFT_HEADERS))
        original_get_sheet = self.module.get_sheet
        self.module.get_sheet = lambda: FakeSpreadsheet([shifts])
        try:
            self.module.complete_shift_close(message, actor, pending)
        finally:
            self.module.get_sheet = original_get_sheet

        _, summary, options = self.module.bot.sent[-1]
        self.assertIn("<b>Майстер &amp; бригадир · Зміну закрито</b>", summary)
        self.assertIn("Секція &lt;2&gt;", summary)
        self.assertIn("30.11.2026 22:30 – 01.12.2026 02:30 (4 год 1 хв)", summary)
        self.assertIn("<b>Перерви:</b> 0 хв", summary)
        self.assertEqual(options["message_thread_id"], message.message_thread_id)
        self.assertEqual(shifts.appended[0][0][7:11], [
            "30.11.2026 22:30:15", "01.12.2026 02:30:20", "04:01:00", "00:00:00",
        ])

    def test_general_work_switch_in_topic_saves_one_shift_with_separate_hours(self):
        module = self.module
        message = self.message(module.GENERAL_WORK_BEGIN_TEXT)
        message.message_thread_id = int(module.GENERAL_WORK_THREAD_ID)
        user = self.active_shift_user(message, {"capture_id": "atb-3", "name": "АТБ 3", "project": "Well Place"})
        user["shift_chat_id"] = message.chat.id
        start = user["shift_start_time"]
        shift_end = start.replace(hour=17)
        shifts = FakeWorksheet("Зміни", headers=[*module.SHIFT_HEADERS, "години", "telegram_user_id",
                                                 "telegram_chat_id", "timestamp", "Статус табеля"])
        spreadsheet = FakeSpreadsheet([shifts])
        with patch.object(module, "get_sheet", return_value=spreadsheet), patch.object(
            module, "get_worker", return_value=user["shift_worker"]
        ), patch.object(module, "now_dt", return_value=shift_end):
            module.general_work_command(message)
            self.assertEqual(module.bot.sent[-1][2]["reply_markup"].rows,
                             [[module.GENERAL_WORK_BEGIN_TEXT], [module.GENERAL_WORK_END_TEXT], [module.ADD_TASK_TEXT]])
            module.handle_text(message)
            request = user["pending_general_work"]
            foreign = types.SimpleNamespace(id="foreign", data="gw:manual", from_user=types.SimpleNamespace(id=456),
                                          message=deepcopy(message))
            foreign.message.message_id = request["prompt_id"]
            module.general_work_callback(foreign)
            self.assertTrue(module.bot.answered_callbacks[-1][2]["show_alert"])
            self.assertIsNone(user.get("general_work_started_at"))
            module.general_work_prompt(message, user, "start", "manual")
            outside = deepcopy(message)
            outside.message_thread_id = 1
            self.assertFalse(module.handle_general_work_text(outside, "10:20"))
            module.handle_general_work_text(message, "07:55")
            self.assertIsNone(user.get("general_work_started_at"))
            module.handle_general_work_text(message, "10:20")
            self.assertEqual(module.current_work_capture(user)["name"], module.GENERAL_WORK_NAME)
            self.assertEqual(module.current_goal_capture(user)["name"], "АТБ 3")
            self.assertEqual(user["selected_capture"]["name"], "АТБ 3")
            self.assertFalse(user["break_active"])
            module.handle_general_work_text(message, module.GENERAL_WORK_BEGIN_TEXT)
            self.assertIn("вже тривають", module.bot.sent[-1][1])
            module.general_work_prompt(message, user, "end", "manual")
            module.handle_general_work_text(message, "10:10")
            self.assertIsNotNone(user["general_work_started_at"])
            module.handle_general_work_text(message, "11:35")
            self.assertEqual(module.current_work_capture(user)["name"], "АТБ 3")
            self.assertIn("Повернення на захватку «АТБ 3»", module.bot.sent[-1][1])
            self.assertEqual(shifts.appended, [])

            module.start_break(message, operation_time=start.replace(hour=12))
            module.stop_break(message, operation_time=start.replace(hour=12, minute=30))
            module.end_shift(message)
            module.handle_shift_close_text(message, module.SKIP_SHIFT_REPORT_TEXT)
            module.handle_shift_close_text(message, module.CLEANUP_YES_TEXT)
            module.end_shift(message)

        self.assertFalse(user["shift_started"])
        self.assertEqual(len(shifts.appended), 1)
        values = shifts.appended[0][0]
        self.assertEqual(values[3:5], ["08:30:00", "АТБ 3"])
        self.assertEqual(values[10:12], ["00:30:00", 8.5])
        self.assertEqual(values[20:22], [7.25, 1.25])
        self.assertEqual(shifts.row_values(1)[19:23], ["Статус табеля", *module.GENERAL_WORK_SHEET_HEADERS])
        timeline = json.loads(values[22])
        self.assertEqual(timeline["general_seconds"], 4500)
        self.assertEqual(len(timeline["general"]), 1)
        self.assertEqual(len(timeline["breaks"]), 1)

    def test_open_general_work_ends_with_shift_and_break_stays_unpaid(self):
        module = self.module
        message = self.message()
        user = self.active_shift_user(message)
        start = user["shift_start_time"]
        user["general_work_started_at"] = start
        user["dashboard_breaks"] = [(start.replace(hour=12), start.replace(hour=12, minute=30))]
        user["total_break"] = module.timedelta(minutes=30)
        end = start.replace(hour=17)
        snapshot = module.shift_close_snapshot(user)
        _, work = module.calculate_shift_duration(snapshot, end)
        capture, general, intervals = module.general_work_allocation(snapshot, end, work)
        self.assertEqual(capture.total_seconds(), 0)
        self.assertEqual(general.total_seconds(), 30600)
        self.assertEqual(intervals, [(start, end)])

    def test_automatic_shift_close_reports_unconfirmed_cleanup(self):
        message = self.message()
        user = self.active_shift_user(message)
        user.update({"shift_chat_id": message.chat.id, "shift_thread_id": message.message_thread_id})
        module = self.module
        shifts = FakeWorksheet("Зміни", headers=list(module.SHIFT_HEADERS))
        midnight = user["shift_start_time"].replace(hour=0, minute=0, second=0, microsecond=0) + module.timedelta(days=1)
        with patch.object(module, "get_sheet", return_value=FakeSpreadsheet([shifts])), patch.object(
            module, "now_dt", return_value=midnight
        ) as clock:
            for earlier in (midnight, midnight + module.timedelta(minutes=59, seconds=59)):
                clock.return_value = earlier
                module.auto_close_overdue_shift(str(message.from_user.id), user)
                self.assertTrue(user["shift_started"])
                self.assertFalse(shifts.appended)
            clock.return_value = midnight + module.timedelta(hours=1)
            module.auto_close_overdue_shift(str(message.from_user.id), user)
            module.auto_close_overdue_shift(str(message.from_user.id), user)

        self.assertFalse(user["shift_started"])
        self.assertEqual(len(shifts.appended), 1)
        self.assertEqual(shifts.appended[0][0][8], "26.09.2026 18:00:00")
        chat_id, summary, options = self.module.bot.sent[-1]
        self.assertEqual(chat_id, message.chat.id)
        self.assertEqual(options["message_thread_id"], message.message_thread_id)
        self.assertEqual(options["parse_mode"], "HTML")
        self.assertIn("Іван Петренко · Зміну закрито автоматично", summary)
        self.assertIn("<b>Відпрацьовано: 10 год</b>", summary)
        self.assertIn("<b>Робоче місце прибрано:</b> не підтверджено", summary)
        self.assertIn("до 01:00", summary)

    def test_automatic_shift_close_keeps_requested_end_and_unfinished_report(self):
        module = self.module
        message = self.message(module.END_SHIFT_TEXT)
        user = self.active_shift_user(message)
        end = user["shift_start_time"].replace(hour=21, minute=30)
        shifts = FakeWorksheet("Зміни", headers=list(module.SHIFT_HEADERS))
        reports = FakeWorksheet(module.SHIFT_REPORT_SHEET, headers=list(module.SHIFT_REPORT_HEADERS))
        with patch.object(module, "get_sheet", return_value=FakeSpreadsheet([shifts, reports])), patch.object(
            module, "get_worker", return_value=user["shift_worker"]
        ), patch.object(module, "now_dt", return_value=end) as clock:
            module.end_shift(message)
            module.handle_shift_close_text(message, "Підготував площу")
            module.handle_shift_close_text(message, module.SKIP_SHIFT_PHOTO_TEXT)
            clock.return_value = end.replace(hour=0, minute=59, second=59) + module.timedelta(days=1)
            module.auto_close_overdue_shift(str(message.from_user.id), user)
            self.assertFalse(shifts.appended)
            self.assertEqual(user["pending_shift_close"]["shift_end"], end)
            clock.return_value += module.timedelta(seconds=1)
            module.auto_close_overdue_shift(str(message.from_user.id), user)
            module.auto_close_overdue_shift(str(message.from_user.id), user)

        self.assertFalse(user["shift_started"])
        self.assertIsNone(user["pending_shift_close"])
        self.assertEqual(len(shifts.appended), 1)
        self.assertEqual(shifts.appended[0][0][8:11], ["26.09.2026 21:30:00", "13:30:00", "00:00:00"])
        self.assertEqual(reports.appended[0][0][7:10], ["Підготував площу", "", "Не підтверджено"])
        self.assertEqual(module.bot.sent[-1][2]["message_thread_id"], message.message_thread_id)
        self.assertIn("Час закриття збережено", module.bot.sent[-1][1])
        self.assertIn("до 01:00", module.bot.sent[-1][1])

    def test_weather_forecast_targets_general_events_without_thread_id(self):
        original_forecast = self.module.get_vynnyky_weather_text
        self.module.get_vynnyky_weather_text = lambda: "Тестовий прогноз"
        try:
            self.module.send_weather_forecast()
        finally:
            self.module.get_vynnyky_weather_text = original_forecast

        chat_id, text, options = self.module.bot.sent[-1]
        self.assertEqual(chat_id, self.module.WEATHER_CHAT_ID)
        self.assertEqual(text, "Тестовий прогноз")
        self.assertNotIn("message_thread_id", options)

    def test_my_id_replies_in_the_same_topic(self):
        message = self.message("/my_id")

        self.module.my_id_command(message)

        chat_id, text, options = self.module.bot.sent[-1]
        self.assertEqual(chat_id, message.chat.id)
        self.assertIn(str(message.from_user.id), text)
        self.assertEqual(options["message_thread_id"], message.message_thread_id)

    def test_chat_id_replies_in_the_same_topic(self):
        message = self.message("/chat_id")

        self.module.chat_id_command(message)

        chat_id, text, options = self.module.bot.sent[-1]
        self.assertEqual(chat_id, message.chat.id)
        self.assertIn(str(message.chat.id), text)
        self.assertEqual(options["message_thread_id"], message.message_thread_id)

    def test_materials_keyboard_adds_order_only_next_to_balance(self):
        self.assertEqual(
            self.module.materials_keyboard().rows,
            [
                [self.module.MATERIALS_TEXT, self.module.MATERIAL_RETURN_TEXT],
                [self.module.INVENTORY_TEXT, self.module.DEFECT_TEXT],
                [self.module.BALANCE_TEXT, self.module.MATERIAL_ORDER_TEXT],
                [self.module.MATERIAL_OTHER_MASTER_TEXT],
            ],
        )

    def test_material_issue_reuses_active_shift_capture_and_saves_it(self):
        message = self.materials_topic_message(self.module.MATERIALS_TEXT)
        current_capture = {
            "capture_id": "capture-current",
            "name": "3 верх",
            "project": "Well Place",
        }
        next_capture = {
            "capture_id": "capture-next",
            "name": "4 низ",
            "project": "Well Place",
        }
        material = {
            "Матеріал": "Клей фасадний",
            "Од. виміру / примітка": "міш.",
        }
        log_sheet = FakeWorksheet(
            "Операції матеріалів",
            headers=self.module.MATERIAL_LOG_HEADERS,
        )
        spreadsheet = FakeSpreadsheet([log_sheet])
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        actor["shift_capture"] = current_capture
        actor["selected_capture"] = next_capture
        actor["shift_id"] = "shift-current-1"

        originals = {
            "get_material_catalog": self.module.get_material_catalog,
            "find_material_candidates": self.module.find_material_candidates,
            "interpret_material_with_ai": self.module.interpret_material_with_ai,
            "get_worker": self.module.get_worker,
            "get_sheet": self.module.get_sheet,
            "get_or_create_worksheet": self.module.get_or_create_worksheet,
            "sync_daily_material_movement": self.module.sync_daily_material_movement,
        }
        self.module.get_material_catalog = lambda: [material]
        self.module.find_material_candidates = lambda text: [material]
        self.module.interpret_material_with_ai = lambda text, catalog: None
        self.module.get_worker = lambda user_id: {
            "telegram_user_id": str(user_id),
            "name": "Іван Петренко",
            "role": "Майстер",
        }
        self.module.get_sheet = lambda: spreadsheet
        self.module.get_or_create_worksheet = (
            lambda current_spreadsheet, title, headers: log_sheet
        )
        self.module.sync_daily_material_movement = lambda *args, **kwargs: None

        try:
            self.module.handle_text(message)
            self.assertEqual(actor["pending_material"]["kind"], "issue_input")
            self.assertEqual(actor["pending_material"]["capture"], current_capture)
            self.assertIn("Захватка: 3 верх", self.module.bot.sent[-1][1])

            message.text = "Клей фасадний 2"
            self.module.handle_text(message)
            self.assertEqual(actor["pending_material"]["capture"], current_capture)
            self.assertEqual(actor["pending_material"]["shift_id"], "shift-current-1")

            actor["shift_capture"] = {
                "capture_id": "capture-changed",
                "name": "9 верх",
                "project": "Other Place",
            }
            actor["shift_id"] = "shift-changed"

            message.text = self.module.MATERIAL_CONFIRM_TEXT
            self.module.handle_text(message)
        finally:
            for name, value in originals.items():
                setattr(self.module, name, value)

        appended_values, _ = log_sheet.appended[0]
        self.assertEqual(appended_values[5], "3 верх")
        self.assertEqual(len(appended_values), len(self.module.MATERIAL_LOG_HEADERS))
        self.assertEqual(
            appended_values[-3:],
            ["capture-current", "Well Place", "shift-current-1"],
        )
        self.assertIn("Захватка: 3 верх", self.module.bot.sent[-1][1])

    def test_material_capture_uses_selected_capture_before_shift_starts(self):
        user = self.module.get_user(123, "Іван Петренко")
        user["selected_capture"] = {
            "capture_id": "capture-next",
            "name": "4 низ",
            "project": "Well Place",
        }

        self.assertEqual(self.module.current_work_capture(user)["name"], "4 низ")

    def test_material_write_entrypoints_are_serialized_within_one_bot_process(self):
        for function_name in (
            "save_material_operation",
            "save_inventory_record",
            "save_defect_report",
            "save_invoice_delivery",
        ):
            self.assertTrue(hasattr(getattr(self.module, function_name), "__wrapped__"))

        state_lock = threading.Lock()
        start = threading.Event()
        active = 0
        max_active = 0

        @self.module.serialized_material_write
        def probe():
            nonlocal active, max_active
            with state_lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.02)
            with state_lock:
                active -= 1

        threads = [
            threading.Thread(target=lambda: (start.wait(), probe()))
            for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        start.set()
        for thread in threads:
            thread.join(timeout=1)

        self.assertEqual(max_active, 1)
        self.assertTrue(all(not thread.is_alive() for thread in threads))

    def test_material_issue_uses_selected_capture_confirms_and_saves_it(self):
        message = self.materials_topic_message(self.module.MATERIALS_TEXT)
        capture = {
            "capture_id": "capture-2",
            "name": "2 низ",
            "project": "Well Place",
        }
        material = {
            "Матеріал": "Клей фасадний",
            "Од. виміру / примітка": "міш.",
        }
        log_sheet = FakeWorksheet(
            "Операції матеріалів",
            headers=self.module.MATERIAL_LOG_HEADERS,
        )
        spreadsheet = FakeSpreadsheet([log_sheet])
        fixed_now = self.module.datetime(
            2026,
            8,
            25,
            10,
            30,
            tzinfo=self.module.KYIV_TZ,
        )

        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        actor["selected_capture"] = dict(capture)

        originals = {
            "get_material_catalog": self.module.get_material_catalog,
            "find_material_candidates": self.module.find_material_candidates,
            "interpret_material_with_ai": self.module.interpret_material_with_ai,
            "get_worker": self.module.get_worker,
            "get_sheet": self.module.get_sheet,
            "get_or_create_worksheet": self.module.get_or_create_worksheet,
            "sync_daily_material_movement": self.module.sync_daily_material_movement,
            "now_dt": self.module.now_dt,
        }
        self.module.get_material_catalog = lambda: [material]
        self.module.find_material_candidates = lambda text: [material]
        self.module.interpret_material_with_ai = lambda text, catalog: None
        self.module.get_worker = lambda user_id: {
            "telegram_user_id": str(user_id),
            "name": "Іван Петренко",
            "role": "Майстер",
        }
        self.module.get_sheet = lambda: spreadsheet
        self.module.get_or_create_worksheet = (
            lambda current_spreadsheet, title, headers: log_sheet
        )
        self.module.sync_daily_material_movement = lambda *args, **kwargs: None
        self.module.now_dt = lambda: fixed_now

        try:
            self.module.handle_text(message)
            self.assertEqual(actor["pending_material"]["kind"], "issue_input")
            self.assertEqual(actor["pending_material"]["capture"], capture)
            self.assertIn(
                "Який матеріал беремо та яка кількість?",
                self.module.bot.sent[-1][1],
            )

            message.text = "Клей фасадний 2"
            self.module.handle_text(message)
            self.assertEqual(actor["pending_material"]["kind"], "material")
            self.assertEqual(actor["pending_material"]["capture"], capture)
            self.assertIn("Захватка: 2 низ", self.module.bot.sent[-1][1])
            self.assertEqual(
                self.module.bot.sent[-1][2]["reply_markup"].rows,
                [[self.module.MATERIAL_CONFIRM_TEXT, self.module.MATERIAL_CANCEL_TEXT]],
            )

            message.text = self.module.MATERIAL_CONFIRM_TEXT
            self.module.handle_text(message)
        finally:
            for name, value in originals.items():
                setattr(self.module, name, value)

        self.assertIsNone(actor["pending_material"])
        self.assertEqual(len(log_sheet.appended), 1)
        appended_values, _ = log_sheet.appended[0]
        self.assertEqual(appended_values[5], "2 низ")
        self.assertEqual(self.module.MATERIAL_LOG_HEADERS[5], "Захватка")
        self.assertEqual(
            self.module.MATERIAL_LOG_HEADERS[-3:],
            ["capture_id", "обʼєкт", "shift_id"],
        )
        self.assertEqual(appended_values[-3:], ["capture-2", "Well Place", ""])
        self.assertIn("Захватка: 2 низ", self.module.bot.sent[-1][1])
        self.assertEqual(
            self.module.bot.sent[-1][2]["reply_markup"].rows,
            self.module.materials_keyboard().rows,
        )

    def test_material_issue_cancel_returns_materials_keyboard(self):
        message = self.materials_topic_message(self.module.MATERIAL_CANCEL_TEXT)
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        actor["pending_material"] = {
            "kind": "issue_capture",
            "captures": [{"name": "2 низ"}],
        }

        self.module.handle_text(message)

        self.assertIsNone(actor["pending_material"])
        self.assertIn("скасовано", self.module.bot.sent[-1][1].lower())
        self.assertEqual(
            self.module.bot.sent[-1][2]["reply_markup"].rows,
            self.module.materials_keyboard().rows,
        )

    def test_all_material_write_entrypoints_and_save_guards_require_capture(self):
        message = self.materials_topic_message()
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        actor["selected_capture_loaded"] = True

        for text in (
            self.module.MATERIALS_TEXT,
            self.module.MATERIAL_ORDER_TEXT,
            self.module.MATERIAL_RETURN_TEXT,
            self.module.INVENTORY_TEXT,
            self.module.DEFECT_TEXT,
            "Клей фасадний 2",
        ):
            with self.subTest(text=text):
                actor["pending_material"] = None
                self.module.bot.sent.clear()
                self.module.handle_materials_text(message, text)
                self.assertIsNone(actor["pending_material"])
                self.assertIn("Без захватки", self.module.bot.sent[-1][1])

        guarded_pending = [
            (
                self.module.save_material_operation,
                {
                    "kind": "material",
                    "operation": "Видача",
                    "quantity": 1,
                    "selected": {"Матеріал": "Клей"},
                },
            ),
            (
                self.module.save_inventory_record,
                {
                    "kind": "inventory",
                    "quantity": 1,
                    "selected": {"Матеріал": "Клей"},
                },
            ),
            (
                self.module.save_defect_report,
                {
                    "kind": "defect_confirm",
                    "quantity": 1,
                    "selected": {"Матеріал": "Клей"},
                },
            ),
            (
                self.module.save_invoice_delivery,
                {"kind": "invoice", "invoice": {"items": []}},
            ),
        ]
        for saver, pending in guarded_pending:
            with self.subTest(saver=saver.__name__):
                actor["pending_material"] = pending
                self.module.bot.sent.clear()
                saver(message)
                self.assertIn("Без захватки", self.module.bot.sent[-1][1])

    def test_direct_issue_and_return_keep_their_capture_snapshots(self):
        message = self.materials_topic_message("Клей фасадний 2")
        original_capture = {
            "capture_id": "capture-direct",
            "name": "3 верх",
            "project": "Well Place",
        }
        changed_capture = {
            "capture_id": "capture-changed",
            "name": "8 низ",
            "project": "Other Place",
        }
        material = {
            "Матеріал": "Клей фасадний",
            "Од. виміру / примітка": "міш.",
        }
        log_sheet = FakeWorksheet(
            "Операції матеріалів",
            headers=self.module.MATERIAL_LOG_HEADERS,
        )
        spreadsheet = FakeSpreadsheet([log_sheet])
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        actor["shift_capture"] = dict(original_capture)
        actor["shift_id"] = "shift-direct"

        originals = {
            "get_material_catalog": self.module.get_material_catalog,
            "find_material_candidates": self.module.find_material_candidates,
            "interpret_material_with_ai": self.module.interpret_material_with_ai,
            "get_worker": self.module.get_worker,
            "get_sheet": self.module.get_sheet,
            "get_or_create_worksheet": self.module.get_or_create_worksheet,
            "sync_daily_material_movement": self.module.sync_daily_material_movement,
        }
        self.module.get_material_catalog = lambda: [material]
        self.module.find_material_candidates = lambda text: [material]
        self.module.interpret_material_with_ai = lambda text, catalog: None
        self.module.get_worker = lambda user_id: {
            "telegram_user_id": str(user_id),
            "name": "Іван Петренко",
            "role": "Майстер",
        }
        self.module.get_sheet = lambda: spreadsheet
        self.module.get_or_create_worksheet = (
            lambda current_spreadsheet, title, headers: log_sheet
        )
        self.module.sync_daily_material_movement = lambda *args, **kwargs: None

        try:
            self.module.handle_materials_text(message, message.text)
            self.assertEqual(actor["pending_material"]["capture"], original_capture)
            actor["shift_capture"] = dict(changed_capture)
            actor["shift_id"] = "shift-changed"
            self.module.save_material_operation(message)

            actor["shift_capture"] = dict(original_capture)
            actor["shift_id"] = "shift-return"
            self.module.handle_materials_text(message, self.module.MATERIAL_RETURN_TEXT)
            self.assertEqual(actor["pending_material"]["capture"], original_capture)
            actor["shift_capture"] = dict(changed_capture)
            actor["shift_id"] = "shift-changed-again"
            self.module.handle_materials_text(message, "Клей фасадний 3")
            self.assertEqual(actor["pending_material"]["operation"], "Повернення")
            self.module.save_material_operation(message)
        finally:
            for name, value in originals.items():
                setattr(self.module, name, value)

        self.assertEqual(len(log_sheet.appended), 2)
        issue_row = log_sheet.appended[0][0]
        return_row = log_sheet.appended[1][0]
        self.assertEqual(issue_row[1], "Видача")
        self.assertEqual(issue_row[-3:], ["capture-direct", "Well Place", "shift-direct"])
        self.assertEqual(return_row[1], "Повернення")
        self.assertEqual(return_row[-3:], ["capture-direct", "Well Place", "shift-return"])
        self.assertTrue(
            all(len(row) == len(self.module.MATERIAL_LOG_HEADERS) for row, _ in log_sheet.appended)
        )

    def test_material_order_keeps_order_mode_confirms_and_saves_it(self):
        message = self.materials_topic_message(self.module.MATERIAL_ORDER_TEXT)
        capture = {
            "capture_id": "capture-5",
            "name": "5 Велика",
            "project": "Well Place",
        }
        material = {
            "Матеріал": "Клей фасадний",
            "Од. виміру / примітка": "міш.",
        }
        log_sheet = FakeWorksheet(
            "Операції матеріалів",
            headers=self.module.MATERIAL_LOG_HEADERS,
        )
        spreadsheet = FakeSpreadsheet([log_sheet])
        fixed_now = self.module.datetime(
            2026,
            8,
            25,
            11,
            45,
            tzinfo=self.module.KYIV_TZ,
        )
        movement_calls = []

        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        actor["selected_capture"] = dict(capture)
        actor["shift_id"] = "shift-order-1"

        originals = {
            "get_material_catalog": self.module.get_material_catalog,
            "find_material_candidates": self.module.find_material_candidates,
            "interpret_material_with_ai": self.module.interpret_material_with_ai,
            "get_worker": self.module.get_worker,
            "get_sheet": self.module.get_sheet,
            "get_or_create_worksheet": self.module.get_or_create_worksheet,
            "sync_daily_material_movement": self.module.sync_daily_material_movement,
            "now_dt": self.module.now_dt,
        }
        self.module.get_material_catalog = lambda: [material]
        self.module.find_material_candidates = lambda text: [material]
        self.module.interpret_material_with_ai = lambda text, catalog: None
        self.module.get_worker = lambda user_id: {
            "telegram_user_id": str(user_id),
            "name": "Іван Петренко",
            "role": "Майстер",
        }
        self.module.get_sheet = lambda: spreadsheet
        self.module.get_or_create_worksheet = (
            lambda current_spreadsheet, title, headers: log_sheet
        )
        self.module.sync_daily_material_movement = (
            lambda *args, **kwargs: movement_calls.append((args, kwargs))
        )
        self.module.now_dt = lambda: fixed_now

        try:
            self.module.handle_text(message)
            self.assertEqual(actor["pending_material"]["kind"], "issue_input")
            self.assertEqual(actor["pending_material"]["operation"], "Замовлення")
            self.assertEqual(actor["pending_material"]["capture"], capture)
            self.assertIn(
                "Який матеріал замовляємо та яка кількість?",
                self.module.bot.sent[-1][1],
            )

            actor["selected_capture"] = {
                "capture_id": "capture-new",
                "name": "6 Мала",
                "project": "Other Place",
            }
            actor["shift_id"] = "shift-order-new"

            message.text = "Клей фасадний"
            self.module.handle_text(message)
            self.assertEqual(actor["pending_material"]["kind"], "issue_input")
            self.assertEqual(actor["pending_material"]["operation"], "Замовлення")
            self.assertIn("Не бачу кількості", self.module.bot.sent[-1][1])
            self.assertIn("матеріал замовляємо", self.module.bot.sent[-1][1])

            message.text = "Клей фасадний 4"
            self.module.handle_text(message)
            self.assertEqual(actor["pending_material"]["kind"], "material")
            self.assertEqual(actor["pending_material"]["operation"], "Замовлення")
            self.assertEqual(actor["pending_material"]["capture"], capture)
            self.assertIn("Замовлення: 4 міш.", self.module.bot.sent[-1][1])
            self.assertIn("Захватка: 5 Велика", self.module.bot.sent[-1][1])

            message.text = self.module.MATERIAL_CONFIRM_TEXT
            self.module.handle_text(message)
        finally:
            for name, value in originals.items():
                setattr(self.module, name, value)

        self.assertIsNone(actor["pending_material"])
        self.assertEqual(len(movement_calls), 1)
        movement_args, movement_kwargs = movement_calls[0]
        self.assertEqual(movement_args[3], "Замовлення")
        self.assertEqual(movement_args[4], 4)
        self.assertEqual(movement_kwargs, {})
        self.assertEqual(len(log_sheet.appended), 1)
        appended_values, _ = log_sheet.appended[0]
        self.assertEqual(appended_values[1], "Замовлення")
        self.assertEqual(appended_values[2], "Клей фасадний")
        self.assertEqual(appended_values[3], 4)
        self.assertEqual(appended_values[4], "міш.")
        self.assertEqual(appended_values[5], "5 Велика")
        self.assertEqual(
            appended_values[-3:],
            ["capture-5", "Well Place", "shift-order-1"],
        )
        self.assertEqual(
            self.module.bot.sent[-1][2]["reply_markup"].rows,
            self.module.materials_keyboard().rows,
        )

    def test_material_order_cancel_returns_materials_keyboard_without_writes(self):
        message = self.materials_topic_message(self.module.MATERIAL_CANCEL_TEXT)
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        actor["pending_material"] = {
            "kind": "issue_capture",
            "operation": "Замовлення",
            "captures": [{"name": "5 Велика"}],
        }

        self.module.handle_text(message)

        self.assertIsNone(actor["pending_material"])
        self.assertIn("скасовано", self.module.bot.sent[-1][1].lower())
        self.assertEqual(
            self.module.bot.sent[-1][2]["reply_markup"].rows,
            self.module.materials_keyboard().rows,
        )

    def test_inventory_uses_start_snapshot_and_writes_aligned_context_columns(self):
        message = self.materials_topic_message(self.module.INVENTORY_TEXT)
        original_capture = {
            "capture_id": "capture-inventory",
            "name": "2 низ",
            "project": "Well Place",
        }
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        actor["shift_capture"] = dict(original_capture)
        actor["shift_id"] = "shift-inventory"
        material = {
            "Матеріал": "Клей фасадний",
            "Од. виміру / примітка": "міш.",
        }
        movement_sheet = FakeWorksheet(self.module.DAILY_MATERIAL_SHEET)
        log_sheet = FakeWorksheet(
            "Операції матеріалів",
            headers=self.module.MATERIAL_LOG_HEADERS,
        )
        spreadsheet = FakeSpreadsheet([movement_sheet, log_sheet])
        movement_calls = []
        originals = {
            "get_worker": self.module.get_worker,
            "get_sheet": self.module.get_sheet,
            "get_book_material_balance": self.module.get_book_material_balance,
            "get_or_create_worksheet": self.module.get_or_create_worksheet,
            "sync_daily_material_movement": self.module.sync_daily_material_movement,
        }
        self.module.get_worker = lambda user_id: {
            "telegram_user_id": str(user_id),
            "name": "Іван Петренко",
            "role": "Майстер",
        }
        self.module.get_sheet = lambda: spreadsheet
        self.module.get_book_material_balance = lambda worksheet, selected: 10
        self.module.get_or_create_worksheet = (
            lambda current_spreadsheet, title, headers: log_sheet
        )
        self.module.sync_daily_material_movement = (
            lambda *args, **kwargs: movement_calls.append((args, kwargs))
        )

        try:
            self.module.start_inventory(message, message.text)
            self.assertEqual(actor["pending_material"]["capture"], original_capture)
            actor["shift_capture"] = {
                "capture_id": "capture-new",
                "name": "7 верх",
                "project": "Other Place",
            }
            actor["shift_id"] = "shift-new"
            actor["pending_material"].update({
                "kind": "inventory",
                "selected": material,
                "quantity": 7,
            })
            self.module.save_inventory_record(message)
        finally:
            for name, value in originals.items():
                setattr(self.module, name, value)

        self.assertEqual(len(movement_calls), 1)
        row = log_sheet.appended[0][0]
        self.assertEqual(len(row), len(self.module.MATERIAL_LOG_HEADERS))
        self.assertEqual(row[10], str(message.chat.id))
        self.assertEqual(row[-3:], ["capture-inventory", "Well Place", "shift-inventory"])

    def test_defect_uses_start_snapshot_in_both_records(self):
        message = self.materials_topic_message(self.module.DEFECT_TEXT)
        original_capture = {
            "capture_id": "capture-defect",
            "name": "4 верх",
            "project": "Well Place",
        }
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        actor["shift_capture"] = dict(original_capture)
        actor["shift_id"] = "shift-defect"
        material = {
            "Матеріал": "Клей фасадний",
            "Од. виміру / примітка": "міш.",
        }
        defect_sheet = FakeWorksheet("Дефектні акти", headers=self.module.DEFECT_HEADERS)
        log_sheet = FakeWorksheet(
            "Операції матеріалів",
            headers=self.module.MATERIAL_LOG_HEADERS,
        )
        spreadsheet = FakeSpreadsheet([defect_sheet, log_sheet])
        originals = {
            "get_worker": self.module.get_worker,
            "get_sheet": self.module.get_sheet,
            "get_or_create_worksheet": self.module.get_or_create_worksheet,
            "sync_daily_material_movement": self.module.sync_daily_material_movement,
        }
        self.module.get_worker = lambda user_id: {
            "telegram_user_id": str(user_id),
            "name": "Іван Петренко",
            "role": "Майстер",
        }
        self.module.get_sheet = lambda: spreadsheet
        self.module.get_or_create_worksheet = (
            lambda current_spreadsheet, title, headers: spreadsheet.worksheet(title)
        )
        self.module.sync_daily_material_movement = lambda *args, **kwargs: None

        try:
            self.module.start_defect_report(message)
            self.assertEqual(actor["pending_material"]["capture"], original_capture)
            actor["shift_capture"] = {
                "capture_id": "capture-new",
                "name": "9 низ",
                "project": "Other Place",
            }
            actor["shift_id"] = "shift-new"
            actor["pending_material"].update({
                "kind": "defect_confirm",
                "selected": material,
                "quantity": 2,
                "photo_file_id": "photo-1",
                "photo_message_id": "333",
                "description": "пошкоджено",
            })
            self.module.save_defect_report(message)
        finally:
            for name, value in originals.items():
                setattr(self.module, name, value)

        self.assertEqual(defect_sheet.appended[0][0][5], "4 верх")
        log_row = log_sheet.appended[0][0]
        self.assertEqual(len(log_row), len(self.module.MATERIAL_LOG_HEADERS))
        self.assertEqual(log_row[-3:], ["capture-defect", "Well Place", "shift-defect"])

    def test_delegated_issue_uses_only_target_capture_and_blocks_missing_target_capture(self):
        message = self.materials_topic_message()
        worker = {
            "telegram_user_id": "456",
            "name": "Роман Коваль",
            "role": "Майстер",
        }
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        actor["shift_capture"] = {
            "capture_id": "capture-actor",
            "name": "Захватка автора",
            "project": "Actor Project",
        }
        actor["shift_id"] = "shift-actor"
        target = self.module.get_user(worker["telegram_user_id"], worker["name"])
        target["selected_capture_loaded"] = True
        chat_id, thread_id = self.module.message_context(message)
        actor["pending_delegate"] = {
            "kind": "material",
            "stage": "worker",
            "workers": [worker],
            "chat_id": chat_id,
            "thread_id": thread_id,
        }

        self.module.handle_delegate_text(message, self.module.worker_button_text(worker))

        self.assertIsNone(actor["pending_material"])
        self.assertIsNone(actor["pending_delegate"])
        self.assertIn("Роман Коваль", self.module.bot.sent[-1][1])
        self.assertIn("не обрано захватку", self.module.bot.sent[-1][1])

        target_capture = {
            "capture_id": "capture-target",
            "name": "Захватка працівника",
            "project": "Target Project",
        }
        target["shift_capture"] = dict(target_capture)
        target["shift_id"] = "shift-target"
        actor["pending_delegate"] = {
            "kind": "material",
            "stage": "worker",
            "workers": [worker],
            "chat_id": chat_id,
            "thread_id": thread_id,
        }
        material = {
            "Матеріал": "Клей фасадний",
            "Од. виміру / примітка": "міш.",
        }
        log_sheet = FakeWorksheet(
            "Операції матеріалів",
            headers=self.module.MATERIAL_LOG_HEADERS,
        )
        spreadsheet = FakeSpreadsheet([log_sheet])
        originals = {
            "get_material_catalog": self.module.get_material_catalog,
            "find_material_candidates": self.module.find_material_candidates,
            "interpret_material_with_ai": self.module.interpret_material_with_ai,
            "get_sheet": self.module.get_sheet,
            "get_or_create_worksheet": self.module.get_or_create_worksheet,
            "sync_daily_material_movement": self.module.sync_daily_material_movement,
        }
        self.module.get_material_catalog = lambda: [material]
        self.module.find_material_candidates = lambda text: [material]
        self.module.interpret_material_with_ai = lambda text, catalog: None
        self.module.get_sheet = lambda: spreadsheet
        self.module.get_or_create_worksheet = (
            lambda current_spreadsheet, title, headers: log_sheet
        )
        self.module.sync_daily_material_movement = lambda *args, **kwargs: None

        try:
            self.module.handle_delegate_text(message, self.module.worker_button_text(worker))
            self.assertEqual(actor["pending_material"]["capture"], target_capture)
            target["shift_capture"] = {
                "capture_id": "capture-target-new",
                "name": "Нова захватка працівника",
                "project": "Other Project",
            }
            target["shift_id"] = "shift-target-new"
            self.module.handle_delegate_text(message, "Клей фасадний 5")
            self.assertEqual(actor["pending_material"]["capture"], target_capture)
            self.module.save_material_operation(message)
        finally:
            for name, value in originals.items():
                setattr(self.module, name, value)

        row = log_sheet.appended[0][0]
        self.assertEqual(row[6], "Роман Коваль")
        self.assertEqual(row[-3:], ["capture-target", "Target Project", "shift-target"])

    def test_order_sync_updates_only_the_material_order_column(self):
        class Cell:
            def __init__(self, value=""):
                self.value = value

        class MovementWorksheet:
            def row_values(self, row):
                if row == 2:
                    return ["", "", "", "", "", "Прийнято", "Видано", "Замовлення"]
                if row == 3:
                    return ["", "", "", "", "", "Клей фасадний", "", ""]
                return []

            def get(self, cell_range):
                if cell_range == "A1:D200":
                    return [[], [], [], [], ["25.08.2026", "", "", ""]]
                if cell_range == "B5:D5":
                    return [["", "", ""]]
                raise AssertionError(f"Unexpected range: {cell_range}")

            def acell(self, cell):
                return Cell({"A5": "25.08.2026", "H5": "2"}.get(cell, ""))

        class MovementSpreadsheet:
            def __init__(self, worksheet):
                self.movement = worksheet
                self.batch_updates = []

            def worksheet(self, title):
                self.assert_title = title
                return self.movement

            def values_batch_update(self, payload):
                self.batch_updates.append(payload)

        worksheet = MovementWorksheet()
        spreadsheet = MovementSpreadsheet(worksheet)
        message = self.materials_topic_message()
        timestamp = self.module.datetime(
            2026,
            8,
            25,
            12,
            0,
            tzinfo=self.module.KYIV_TZ,
        )

        row_number = self.module.sync_daily_material_movement(
            spreadsheet,
            message,
            {"Матеріал": "Клей фасадний", "Синоніми": ""},
            "Замовлення",
            3,
            {"name": "Іван Петренко"},
            timestamp,
        )

        self.assertEqual(row_number, 5)
        self.assertEqual(spreadsheet.assert_title, self.module.DAILY_MATERIAL_SHEET)
        self.assertEqual(len(spreadsheet.batch_updates), 1)
        data = spreadsheet.batch_updates[0]["data"]
        self.assertEqual(
            data,
            [
                {
                    "range": "'Рух матеріалів'!B5:D5",
                    "values": [[
                        "Замовлення через RAHUY Bot",
                        "Іван Петренко",
                        "Іван Петренко",
                    ]],
                },
                {"range": "'Рух матеріалів'!H5", "values": [[5.0]]},
            ],
        )

    def test_exact_foam_50_alias_excludes_other_thicknesses(self):
        foam_50 = {
            "Матеріал": "Пінопласт 50 мм",
            "Група": "Утеплювачі",
            "Од. виміру / примітка": "м.кв.",
            "Синоніми": "пінопласт 50, EPS 50, пінопласт 5 см",
        }
        foam_150 = {
            "Матеріал": "Пінопласт 150 мм",
            "Група": "Утеплювачі",
            "Од. виміру / примітка": "м.кв.",
            "Синоніми": "пінопласт 150, EPS 150, пінопласт 15 см",
        }
        original_get_material_catalog = self.module.get_material_catalog
        self.module.get_material_catalog = lambda: [foam_50, foam_150]
        try:
            candidates = self.module.find_material_candidates("пінопласт 50")
        finally:
            self.module.get_material_catalog = original_get_material_catalog

        self.assertEqual(candidates, [foam_50])

    def test_invoice_photo_requires_capture_before_recognition(self):
        message = self.materials_topic_message()
        message.photo = [types.SimpleNamespace(file_id="invoice-photo")]
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        actor["selected_capture_loaded"] = True
        original_key = self.module.OPENAI_API_KEY
        self.module.OPENAI_API_KEY = "test-openai-key"
        try:
            self.module.handle_invoice_photo(message)
        finally:
            self.module.OPENAI_API_KEY = original_key

        self.assertIsNone(actor["pending_material"])
        self.assertIn("Без захватки", self.module.bot.sent[-1][1])

    def test_invoice_photo_keeps_capture_snapshot_until_save(self):
        message = self.materials_topic_message()
        message.photo = [types.SimpleNamespace(file_id="invoice-photo")]
        original_capture = {
            "capture_id": "capture-invoice-start",
            "name": "Зона приймання",
            "project": "Well Place",
        }
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        actor["shift_capture"] = dict(original_capture)
        actor["shift_id"] = "shift-invoice-start"
        material = {
            "Матеріал": "Клей фасадний",
            "Од. виміру / примітка": "міш.",
        }
        invoice = {
            "supplier": "Постачальник",
            "invoice_number": "N-1",
            "invoice_date": "26.09.2026",
            "items": [{"material": material, "quantity": 10, "unit": "міш."}],
            "unmatched": [],
        }
        log_sheet = FakeWorksheet(
            "Операції матеріалів",
            headers=self.module.MATERIAL_LOG_HEADERS,
        )
        spreadsheet = FakeSpreadsheet([log_sheet])
        originals = {
            "OPENAI_API_KEY": self.module.OPENAI_API_KEY,
            "get_material_catalog": self.module.get_material_catalog,
            "interpret_invoice_photo_with_ai": self.module.interpret_invoice_photo_with_ai,
            "get_worker": self.module.get_worker,
            "get_sheet": self.module.get_sheet,
            "get_or_create_worksheet": self.module.get_or_create_worksheet,
            "sync_daily_material_movement": self.module.sync_daily_material_movement,
        }
        original_get_file = getattr(self.module.bot, "get_file", None)
        original_download_file = getattr(self.module.bot, "download_file", None)
        self.module.OPENAI_API_KEY = "test-openai-key"
        self.module.bot.get_file = lambda file_id: types.SimpleNamespace(file_path="invoice.jpg")
        self.module.bot.download_file = lambda file_path: b"image"
        self.module.get_material_catalog = lambda: [material]
        self.module.interpret_invoice_photo_with_ai = lambda image, catalog: invoice
        self.module.get_worker = lambda user_id: {
            "telegram_user_id": str(user_id),
            "name": "Іван Петренко",
            "role": "Майстер",
        }
        self.module.get_sheet = lambda: spreadsheet
        self.module.get_or_create_worksheet = (
            lambda current_spreadsheet, title, headers: log_sheet
        )
        self.module.sync_daily_material_movement = lambda *args, **kwargs: None

        try:
            self.module.handle_invoice_photo(message)
            self.assertEqual(actor["pending_material"]["capture"], original_capture)
            actor["shift_capture"] = {
                "capture_id": "capture-new",
                "name": "Інша зона",
                "project": "Other Place",
            }
            actor["shift_id"] = "shift-new"
            self.module.save_invoice_delivery(message)
        finally:
            for name, value in originals.items():
                setattr(self.module, name, value)
            if original_get_file is None:
                delattr(self.module.bot, "get_file")
            else:
                self.module.bot.get_file = original_get_file
            if original_download_file is None:
                delattr(self.module.bot, "download_file")
            else:
                self.module.bot.download_file = original_download_file

        row = log_sheet.appended[0][0]
        self.assertEqual(len(row), len(self.module.MATERIAL_LOG_HEADERS))
        self.assertEqual(
            row[-3:],
            ["capture-invoice-start", "Well Place", "shift-invoice-start"],
        )

    def test_invoice_foam_cubic_quantity_is_saved_as_square_metres(self):
        material = {
            "Матеріал": "Пінопласт 50 мм",
            "Група": "Утеплювачі",
            "Постачальник": "СУПТзОВ «Термобуд»",
            "Од. виміру / примітка": "м.кв.",
            "Синоніми": "пінопласт 50, EPS 50, пінопласт 5 см",
        }
        ai_output = {
            "supplier": "Термобуд",
            "invoice_number": "N-50",
            "invoice_date": "25.08.2026",
            "items": [{
                "material": "Пінопласт 50 мм",
                "raw_name": "Пінопласт 50 мм",
                "quantity": 6.18,
                "unit": "м³",
                "confidence": 0.99,
            }],
        }

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def read(self):
                payload = {"output_text": json.dumps(ai_output, ensure_ascii=False)}
                return json.dumps(payload, ensure_ascii=False).encode("utf-8")

        log_sheet = FakeWorksheet(
            "Операції матеріалів",
            headers=self.module.MATERIAL_LOG_HEADERS,
        )
        spreadsheet = FakeSpreadsheet([log_sheet])
        fixed_now = self.module.datetime(
            2026,
            8,
            25,
            13,
            20,
            tzinfo=self.module.KYIV_TZ,
        )
        movement_calls = []
        originals = {
            "OPENAI_API_KEY": self.module.OPENAI_API_KEY,
            "urlopen": self.module.urllib.request.urlopen,
            "get_worker": self.module.get_worker,
            "get_sheet": self.module.get_sheet,
            "get_or_create_worksheet": self.module.get_or_create_worksheet,
            "sync_daily_material_movement": self.module.sync_daily_material_movement,
            "now_dt": self.module.now_dt,
        }
        self.module.OPENAI_API_KEY = "test-openai-key"
        self.module.urllib.request.urlopen = lambda request, timeout: FakeResponse()
        self.module.get_worker = lambda user_id: {
            "telegram_user_id": str(user_id),
            "name": "Іван Петренко",
            "role": "Майстер",
        }
        self.module.get_sheet = lambda: spreadsheet
        self.module.get_or_create_worksheet = (
            lambda current_spreadsheet, title, headers: log_sheet
        )
        self.module.sync_daily_material_movement = (
            lambda *args, **kwargs: movement_calls.append((args, kwargs))
        )
        self.module.now_dt = lambda: fixed_now

        try:
            invoice = self.module.interpret_invoice_photo_with_ai(b"fake-image", [material])
            self.assertEqual(invoice["items"][0]["quantity"], 123.6)
            self.assertEqual(invoice["items"][0]["unit"], "м.кв.")
            self.assertEqual(invoice["items"][0]["source_quantity"], 6.18)
            self.assertEqual(invoice["items"][0]["source_unit"], "м³")
            self.assertEqual(invoice["items"][0]["thickness_mm"], 50)

            message = self.materials_topic_message(self.module.INVOICE_CONFIRM_TEXT)
            actor = self.module.get_user(message.from_user.id, "Іван Петренко")
            actor["pending_material"] = {
                "kind": "invoice",
                "invoice": invoice,
                "capture": {
                    "capture_id": "capture-invoice",
                    "name": "Складська зона",
                    "project": "Well Place",
                },
                "shift_id": "shift-invoice-1",
            }
            self.module.handle_text(message)
        finally:
            self.module.OPENAI_API_KEY = originals["OPENAI_API_KEY"]
            self.module.urllib.request.urlopen = originals["urlopen"]
            for name in (
                "get_worker",
                "get_sheet",
                "get_or_create_worksheet",
                "sync_daily_material_movement",
                "now_dt",
            ):
                setattr(self.module, name, originals[name])

        self.assertIsNone(actor["pending_material"])
        self.assertEqual(len(movement_calls), 1)
        movement_args, movement_kwargs = movement_calls[0]
        self.assertEqual(movement_args[3], "Надходження")
        self.assertEqual(movement_args[4], 123.6)
        self.assertEqual(movement_kwargs, {"source_name": "Термобуд"})

        self.assertEqual(len(log_sheet.appended), 1)
        appended_values, _ = log_sheet.appended[0]
        self.assertEqual(appended_values[1], "Надходження за накладною")
        self.assertEqual(appended_values[2], "Пінопласт 50 мм")
        self.assertEqual(appended_values[3], 123.6)
        self.assertEqual(appended_values[4], "м.кв.")
        self.assertIn(
            "Перерахунок: 6.18 м³ → 123.6 м.кв.; товщина 50 мм",
            appended_values[8],
        )
        self.assertEqual(len(appended_values), len(self.module.MATERIAL_LOG_HEADERS))
        self.assertEqual(
            appended_values[-3:],
            ["capture-invoice", "Well Place", "shift-invoice-1"],
        )
        self.assertEqual(
            self.module.bot.sent[-1][2]["reply_markup"].rows,
            self.module.materials_keyboard().rows,
        )

    def test_bot_topic_keyboard_includes_daily_report(self):
        self.assertEqual(
            self.module.bot_topic_keyboard().rows,
            [["Хто на зміні", "Мій статус"], ["Прогноз погоди"], ["Звіт за день", "Додати задачу"]],
        )
        self.assertNotIn(
            "Хто на зміні",
            [button for row in self.module.main_keyboard().rows for button in row],
        )
        self.assertNotIn(
            "Прогноз погоди",
            [button for row in self.module.main_keyboard().rows for button in row],
        )
        self.assertIn(
            "🌦 Прогноз погоди",
            [button for row in self.module.events_keyboard().rows for button in row],
        )

    def test_bot_topic_status_returns_bot_topic_keyboard(self):
        message = self.bot_topic_message(self.module.STATUS_TEXT)

        self.module.handle_text(message)

        self.assertIn("Статус: поза зміною", self.module.bot.sent[-1][1])
        self.assertEqual(
            self.module.bot.sent[-1][2]["reply_markup"].rows,
            [["Хто на зміні", "Мій статус"], ["Прогноз погоди"], ["Звіт за день", "Додати задачу"]],
        )

    def test_dashboard_preserves_breaks_and_pending_end_without_sheet_writes(self):
        module = self.module
        message = self.bot_topic_message(module.WORK_TIME_TEXT)
        worker = self.active_shift_user(message)
        start = worker["shift_start_time"]
        worker["total_break"] = module.timedelta(minutes=27, seconds=10)
        worker["dashboard_breaks"] = [(start + module.timedelta(hours=1),
                                       start + module.timedelta(hours=1) + worker["total_break"])]
        feed = Mock(public_url="https://example.test")
        with patch.object(module, "work_time_feed", feed), patch.object(module, "get_sheet") as sheets:
            for stage in ("active", "paused", "closing"):
                worker["break_active"] = stage == "paused"
                worker["break_start_time"] = start + module.timedelta(hours=4) if stage == "paused" else None
                worker["pending_shift_close"] = {
                    "stage": "cleanup", "subject_user_id": "123",
                    "shift_end": start + module.timedelta(hours=10, seconds=7),
                } if stage == "closing" else None
                before = deepcopy(module.users)
                with self.subTest(stage=stage):
                    module.handle_text(message)
                    self.assertEqual(module.users, before)
                    self.assertEqual(module.bot.sent[-1][2]["reply_markup"].rows, [["Відкрити дашборд"]])
                module.work_time_dashboard_command(self.bot_topic_message("/dashboard"))
                self.assertEqual(module.users, before)
            sheets.assert_not_called()
            feed.record.assert_not_called()

    def test_events_dashboard_opens_shared_view_without_touching_the_shift_or_goal(self):
        module = self.module
        message = self.message("Дашборд")
        worker = self.active_shift_user(message)
        worker["pending_goal"] = {"stage": "text", "goal_message_id": 456}
        before = deepcopy(module.users)
        feed = Mock(public_url="https://example.test")
        share = "s" * 43
        with patch.object(module, "work_time_feed", feed), patch.object(module, "get_sheet") as sheets, \
                patch.dict(os.environ, {"WORK_TIME_SHARE_TOKEN": share}):
            for thread in (int(module.EVENTS_THREAD_ID), None):
                with self.subTest(thread=thread):
                    message.message_thread_id = thread
                    module.handle_text(message)
                    chat_id, _, options = module.bot.sent[-1]
                    self.assertEqual(chat_id, message.chat.id)
                    self.assertEqual(options.get("message_thread_id"), thread)
                    markup = options["reply_markup"]
                    self.assertEqual(markup.rows, [["Відкрити дашборд"]])
                    self.assertEqual(markup.button_rows[0][0].url, feed.public_url + "/work-time#share=" + share)
                    self.assertEqual(module.users, before)
            self.assertEqual(len(module.bot.sent), 2)
            sheets.assert_not_called()
            feed.record.assert_not_called()
            feed.manager_link.assert_not_called()

    def test_dashboard_button_only_in_events_menu_not_in_other_chats_or_topics(self):
        module = self.module
        for markup in (module.bot_topic_keyboard(), module.main_keyboard(), module.materials_keyboard(),
                       module.calculations_keyboard(), module.delegate_action_keyboard()):
            self.assertNotIn("Дашборд", sum(markup.rows, []))
        other = self.message("Дашборд")
        other.chat.id = -1009999999999
        with patch.object(module, "send_work_time_dashboard_shortcut") as shortcut, \
                patch.object(module, "get_active_captures", return_value=[]):
            module.handle_text(self.bot_topic_message("Дашборд"))
            module.handle_text(other)
            shortcut.assert_not_called()

    def test_work_time_text_only_in_bot_topic_does_not_issue_a_group_login(self):
        public_url = "https://example.test"
        feed = types.SimpleNamespace(public_url=public_url, manager_link=Mock())
        message = self.bot_topic_message(self.module.WORK_TIME_TEXT)
        with patch.object(self.module, "work_time_feed", feed), patch.dict(os.environ, {"WORK_TIME_SHARE_TOKEN": ""}):
            for keyboard in (self.module.bot_topic_keyboard(), self.module.main_keyboard(),
                             self.module.events_keyboard(), self.module.materials_keyboard()):
                self.assertFalse(any("Робочий час" in row for row in keyboard.rows))
            with patch.object(self.module, "get_active_captures", return_value=[]):
                self.module.handle_text(self.message(self.module.WORK_TIME_TEXT))
            self.assertFalse(self.module.bot.sent)
            self.module.handle_text(message)
        feed.manager_link.assert_not_called()
        chat_id, _, options = self.module.bot.sent[-1]
        self.assertEqual(chat_id, int(self.module.BOT_TOPIC_CHAT_ID))
        self.assertEqual(options["message_thread_id"], int(self.module.BOT_TOPIC_THREAD_ID))
        links = [button.url for row in options["reply_markup"].button_rows for button in row]
        self.assertEqual(links, [public_url + "/work-time"])

    def test_dashboard_command_uses_share_link_in_bot_topic(self):
        feed = types.SimpleNamespace(public_url="https://example.test", manager_link=Mock())
        share = "k" * 43
        with patch.object(self.module, "work_time_feed", feed), patch.dict(os.environ, {"WORK_TIME_SHARE_TOKEN": share}):
            self.module.work_time_dashboard_command(self.bot_topic_message("/dashboard"))
        feed.manager_link.assert_not_called()
        buttons = self.module.bot.sent[-1][2]["reply_markup"].button_rows
        self.assertEqual(buttons[0][0].url, feed.public_url + "/work-time#share=" + share)

    def test_dashboard_deep_link_issues_a_login_only_in_private_for_manager(self):
        login_url = "https://example.test/work-time#one-time"
        feed = types.SimpleNamespace(enabled=True, manager_link=Mock(return_value=login_url))
        message = self.message("/start work_time")
        message.chat.type = "private"
        with patch.object(self.module, "work_time_feed", feed), patch.dict(os.environ, {"WORK_TIME_MANAGER_IDS": "456"}):
            self.module.start_command(message)
        feed.manager_link.assert_not_called()
        self.assertIn("не налаштовано", self.module.bot.sent[-1][1])
        with patch.object(self.module, "work_time_feed", feed), patch.dict(os.environ, {"WORK_TIME_MANAGER_IDS": "123"}):
            self.module.start_command(message)
        feed.manager_link.assert_called_once_with(123)
        button = self.module.bot.sent[-1][2]["reply_markup"].button_rows[0][0]
        self.assertEqual(button.url, login_url)

    def test_bot_topic_weather_button_returns_remaining_forecast_in_same_topic(self):
        message = self.bot_topic_message(self.module.WEATHER_FORECAST_TEXT)
        original_forecast = self.module.get_remaining_vynnyky_weather_text
        self.module.get_remaining_vynnyky_weather_text = lambda: "Тестовий прогноз"
        try:
            self.module.handle_text(message)
        finally:
            self.module.get_remaining_vynnyky_weather_text = original_forecast

        self.assertEqual(len(self.module.bot.sent), 1)
        chat_id, text, options = self.module.bot.sent[-1]
        self.assertEqual(chat_id, int(self.module.BOT_TOPIC_CHAT_ID))
        self.assertEqual(text, "Тестовий прогноз")
        self.assertEqual(options["message_thread_id"], int(self.module.BOT_TOPIC_THREAD_ID))
        self.assertEqual(
            options["reply_markup"].rows,
            [["Хто на зміні", "Мій статус"], ["Прогноз погоди"], ["Звіт за день", "Додати задачу"]],
        )

    def test_remaining_weather_starts_with_current_hour_and_ends_today(self):
        fixed_now = self.module.datetime(
            2026,
            8,
            25,
            14,
            35,
            tzinfo=self.module.KYIV_TZ,
        )
        payload = {
            "hourly": {
                "time": [
                    "2026-08-25T13:00",
                    "2026-08-25T14:00",
                    "2026-08-25T23:00",
                    "2026-08-26T00:00",
                ],
                "temperature_2m": [18, 19, 12, 11],
                "wind_speed_10m": [4, 5, 3, 2],
                "precipitation_probability": [10, 20, 30, 40],
            },
        }

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(payload).encode("utf-8")

        original_now_dt = self.module.now_dt
        original_urlopen = self.module.urllib.request.urlopen
        self.module.now_dt = lambda: fixed_now
        self.module.urllib.request.urlopen = lambda *args, **kwargs: FakeResponse()
        try:
            forecast = self.module.get_remaining_vynnyky_weather_text()
        finally:
            self.module.now_dt = original_now_dt
            self.module.urllib.request.urlopen = original_urlopen

        self.assertNotIn("13:00", forecast)
        self.assertIn("14:00", forecast)
        self.assertIn("23:00", forecast)
        self.assertNotIn("00:00", forecast)
        self.assertNotIn("26.08", forecast)

    def test_who_is_on_shift_combines_active_and_today_completed_read_only(self):
        message = self.bot_topic_message(self.module.WHO_ON_SHIFT_TEXT)
        fixed_now = self.module.datetime(
            2026,
            8,
            25,
            12,
            0,
            tzinfo=self.module.KYIV_TZ,
        )
        active = self.module.get_user("999", "Майба Павло")
        active.update({
            "shift_started": True,
            "shift_start_time": fixed_now.replace(hour=8, minute=15),
            "break_active": False,
            "shift_worker": {"name": "Майба Павло"},
        })
        shifts = FakeWorksheet(
            "Зміни",
            headers=[*self.module.SHIFT_HEADERS, "години", "telegram_user_id", "telegram_chat_id", "timestamp"],
            records=[
                {
                    "дата": "25.08.2026",
                    "працівник": "Корчинський Іван",
                    "початок зміни": "25.08.2026 07:30:00",
                    "кінець зміни": "25.08.2026 11:45:00",
                    "загальна тривалість": "04:15:00",
                    "перерви": "00:20:00",
                },
                {
                    "дата": "24.08.2026",
                    "працівник": "Учорашній Працівник",
                    "початок зміни": "24.08.2026 08:00:00",
                    "кінець зміни": "24.08.2026 17:00:00",
                    "загальна тривалість": "09:00:00",
                    "перерви": "00:30:00",
                },
            ],
        )
        shifts.get_all_records = Mock(side_effect=ValueError("duplicate worksheet headers"))
        spreadsheet = FakeSpreadsheet([shifts])
        original_get_sheet = self.module.get_sheet
        original_now_dt = self.module.now_dt
        self.module.get_sheet = lambda: spreadsheet
        self.module.now_dt = lambda: fixed_now
        try:
            self.module.handle_text(message)
        finally:
            self.module.get_sheet = original_get_sheet
            self.module.now_dt = original_now_dt

        self.assertEqual(len(self.module.bot.sent), 1)
        response = self.module.bot.sent[-1][1]
        self.assertIn("Майба Павло — початок 08:15 (на зміні)", response)
        self.assertIn("Корчинський Іван", response)
        self.assertIn("Початок: 07:30 · Кінець: 11:45", response)
        self.assertIn("Перерви: 00:20:00 · Тривалість зміни: 04:15:00", response)
        self.assertNotIn("Учорашній Працівник", response)
        shifts.get_all_records.assert_not_called()
        self.assertEqual(shifts.updated, [])
        self.assertEqual(shifts.appended, [])
        self.assertEqual(shifts.cell_updates, [])
        self.assertEqual(
            self.module.bot.sent[-1][2]["reply_markup"].rows,
            [["Хто на зміні", "Мій статус"], ["Прогноз погоди"], ["Звіт за день", "Додати задачу"]],
        )

    def test_my_status_cancels_same_topic_delegate_and_shows_actor(self):
        message = self.message(self.module.STATUS_TEXT)
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        chat_id, thread_id = self.module.message_context(message)
        actor["pending_delegate"] = {
            "kind": "shift",
            "stage": "datetime",
            "worker": {
                "telegram_user_id": "999",
                "name": "Корчинський Іван",
            },
            "action": self.module.START_SHIFT_TEXT,
            "chat_id": chat_id,
            "thread_id": thread_id,
        }

        self.module.handle_text(message)

        self.assertIsNone(actor["pending_delegate"])
        response = self.module.bot.sent[-1][1]
        self.assertIn("Працівник: Іван Петренко", response)
        self.assertNotIn("Корчинський Іван", response)

    def test_delegate_action_offers_current_or_other_time(self):
        message = self.message(self.module.START_SHIFT_TEXT)
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        chat_id, thread_id = self.module.message_context(message)
        actor["pending_delegate"] = {
            "kind": "shift",
            "stage": "action",
            "worker": {
                "telegram_user_id": "999",
                "name": "Корчинський Іван",
            },
            "chat_id": chat_id,
            "thread_id": thread_id,
        }

        self.assertTrue(self.module.handle_delegate_text(message, message.text))

        self.assertEqual(actor["pending_delegate"]["stage"], "time_choice")
        self.assertEqual(
            self.module.bot.sent[-1][2]["reply_markup"].rows,
            [
                ["Поточний час"],
                ["Вказати інший час"],
                ["Скасувати позначення"],
            ],
        )

    def test_delegated_current_time_shift_returns_main_keyboard_after_goal(self):
        message = self.message(self.module.DELEGATE_NOW_TEXT)
        message.message_thread_id = 777777
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        chat_id, thread_id = self.module.message_context(message)
        actor["pending_delegate"] = {
            "kind": "shift",
            "stage": "time_choice",
            "worker": {
                "telegram_user_id": "999",
                "name": "Корчинський Іван",
            },
            "action": self.module.START_SHIFT_TEXT,
            "chat_id": chat_id,
            "thread_id": thread_id,
        }
        original_get_captures = self.module.get_active_captures
        self.module.get_active_captures = lambda: [
            {"name": "Well Place", "project": "Well Place 2"}
        ]
        try:
            self.assertTrue(
                self.module.handle_delegate_text(message, self.module.DELEGATE_NOW_TEXT)
            )
            self.assertEqual(actor["pending_delegate"]["stage"], "capture")
            self.assertTrue(self.module.handle_delegate_text(message, "Well Place"))
            self.assertIsNone(actor["pending_delegate"])
            self.assertIn("Яка ціль зміни?", self.module.bot.sent[-1][1])
        finally:
            self.module.get_active_captures = original_get_captures

        self.assertIsNone(actor["pending_delegate"])
        subject = self.module.users["999"]
        self.assertFalse(subject["shift_started"])
        self.assertFalse(actor["shift_started"])
        selected_time = actor["pending_shift_start"]["operation_time"]
        message.text = self.module.SKIP_SHIFT_GOAL_TEXT
        self.module.handle_text(message)
        self.assertTrue(subject["shift_started"])
        self.assertEqual(subject["shift_start_time"], selected_time)
        self.assertFalse(actor["shift_started"])
        self.assertTrue(self.module.bot.sent[-1][1].startswith("Початок зміни зафіксовано.\n"))
        self.assertEqual(
            self.module.bot.sent[-1][2]["reply_markup"].rows,
            self.module.main_keyboard().rows,
        )

    def test_delegate_action_requires_final_confirmation(self):
        message = self.message()
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        chat_id, thread_id = self.module.message_context(message)
        worker = {
            "telegram_user_id": "999",
            "name": "Корчинський Іван",
        }
        actor["pending_delegate"] = {
            "kind": "shift",
            "stage": "datetime",
            "worker": worker,
            "action": self.module.START_BREAK_TEXT,
            "chat_id": chat_id,
            "thread_id": thread_id,
        }
        calls = []
        original_start_break = self.module.start_break
        self.module.start_break = lambda *args: calls.append(args)
        try:
            self.assertTrue(self.module.handle_delegate_text(message, "01.01.2026 08:00"))
            self.assertEqual(actor["pending_delegate"]["stage"], "confirm")
            self.assertEqual(calls, [])
            self.assertEqual(
                self.module.bot.sent[-1][2]["reply_markup"].rows,
                [["Підтвердити позначення"], ["Скасувати позначення"]],
            )

            self.assertTrue(
                self.module.handle_delegate_text(
                    message,
                    self.module.DELEGATE_CONFIRM_TEXT,
                )
            )
        finally:
            self.module.start_break = original_start_break

        self.assertIsNone(actor["pending_delegate"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], worker)

    def test_delegated_shift_goes_straight_to_goal_after_capture_selection(self):
        message = self.message()
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        chat_id, thread_id = self.module.message_context(message)
        worker = {
            "telegram_user_id": "999",
            "name": "Корчинський Іван",
        }
        actor["pending_delegate"] = {
            "kind": "shift",
            "stage": "datetime",
            "worker": worker,
            "action": self.module.START_SHIFT_TEXT,
            "chat_id": chat_id,
            "thread_id": thread_id,
        }
        calls = []
        original_get_captures = self.module.get_active_captures
        original_start_shift = self.module.start_shift
        self.module.get_active_captures = lambda: [{"name": "Well Place"}]
        self.module.start_shift = lambda *args: calls.append(args)
        try:
            self.assertTrue(self.module.handle_delegate_text(message, "01.01.2026 08:00"))
            self.assertEqual(actor["pending_delegate"]["stage"], "capture")
            self.assertTrue(self.module.handle_delegate_text(message, "Well Place"))
            self.assertIsNone(actor["pending_delegate"])
        finally:
            self.module.get_active_captures = original_get_captures
            self.module.start_shift = original_start_shift

        self.assertIsNone(actor["pending_delegate"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][3], {"name": "Well Place"})

    def test_stale_delegate_cancel_is_handled_as_command(self):
        message = self.message(self.module.DELEGATE_CANCEL_TEXT)

        self.module.handle_text(message)

        response = self.module.bot.sent[-1][1]
        self.assertEqual(response, "Активного позначення в цій гілці немає.")
        self.assertNotIn("Текст звернення", response)

    def test_delegate_cancel_does_not_clear_another_topic(self):
        message = self.message(self.module.DELEGATE_CANCEL_TEXT)
        actor = self.module.get_user(message.from_user.id, "Іван Петренко")
        actor["pending_delegate"] = {
            "kind": "shift",
            "stage": "datetime",
            "worker": {"telegram_user_id": "999", "name": "Корчинський Іван"},
            "action": self.module.START_SHIFT_TEXT,
            "chat_id": str(message.chat.id),
            "thread_id": "999999",
        }

        self.module.handle_text(message)

        self.assertIsNotNone(actor["pending_delegate"])
        self.assertEqual(
            self.module.bot.sent[-1][1],
            "Активного позначення в цій гілці немає.",
        )

    def test_objects_sheet_is_created_only_when_missing_and_seeded_from_captures(self):
        captures = FakeWorksheet(
            "Захватки",
            headers=["обʼєкт"],
            records=[{"обʼєкт": "Well Place 2"}, {"обʼєкт": "Well Place 2"}],
        )
        spreadsheet = FakeSpreadsheet([captures])
        self.module.get_sheet = lambda: spreadsheet

        objects = self.module.get_active_objects()

        self.assertEqual(objects, [{"name": "Well Place 2"}])
        self.assertEqual(spreadsheet.created, [("Об’єкти", 1000, 2)])
        self.assertEqual(
            spreadsheet.sheets["Об’єкти"].updated,
            [("A1", [["об’єкт", "active"], ["Well Place 2", "TRUE"]])],
        )

    def test_question_flow_appends_to_existing_events_columns(self):
        objects = FakeWorksheet(
            "Об’єкти",
            headers=["об’єкт", "active"],
            records=[{"об’єкт": "Well Place 2", "active": "TRUE"}],
        )
        workers = FakeWorksheet(
            "Працівники",
            headers=["telegram_user_id", "ПІБ", "роль", "бригада", "active"],
            records=[],
        )
        events = FakeWorksheet(
            "Питання ",
            headers=[
                "17.серпня", "Тема ", "Об'єкт ", "Питання ", "", "День Народження ",
                "Адресат / виконавець", "Ініціатор / реєстратор",
            ],
        )
        spreadsheet = FakeSpreadsheet([objects, workers, events])
        self.module.get_sheet = lambda: spreadsheet
        message = self.message()

        self.assertTrue(self.module.handle_events_text(message, "Питання"))
        self.assertTrue(self.module.handle_events_text(message, "Well Place 2"))
        self.assertTrue(self.module.handle_events_text(message, self.module.EVENT_SELF_TEXT))
        self.assertTrue(self.module.handle_events_text(message, "Коли буде готовий фасад?"))

        row, options = events.appended[0]
        self.assertRegex(row[0], r"\d{2}\.\d{2}\.\d{4}")
        self.assertEqual(
            row[1:],
            [
                "Питання", "Well Place 2", "Коли буде готовий фасад?", "Активне", "",
                "Іван Петренко", "Іван Петренко",
            ],
        )
        self.assertEqual(options, {"value_input_option": "RAW"})
        self.assertIsNone(self.module.get_user(123, "Іван Петренко")["pending_event"])
        self.assertEqual(events.updated, [])

        self.assertTrue(self.module.handle_events_text(message, self.module.ACTIVE_QUESTIONS_TEXT))
        active_record = self.module.get_user(123, "Іван Петренко")["pending_event"]["records"][0]
        self.assertTrue(self.module.handle_events_text(message, self.module.event_record_button(active_record)))
        self.assertTrue(self.module.handle_events_text(message, self.module.RESOLVE_QUESTION_TEXT))
        self.assertEqual(events.cell_updates, [(2, 5, "Вирішено")])
        self.assertIsNone(self.module.get_user(123, "Іван Петренко")["pending_event"])

    def task_sheets(self):
        sheet = self.calculation_sheets()
        sheet.sheets["Питання "] = FakeWorksheet("Питання ", headers=[
            "17.серпня", "Тема ", "Об'єкт ", "Питання ", "", "День Народження ",
            "Адресат / виконавець", "Ініціатор / реєстратор",
        ])
        return sheet

    def test_quick_task_in_work_topic_preserves_shift_and_isolated_by_user_and_topic(self):
        module = self.module
        message = self.message(module.ADD_TASK_TEXT)
        message.message_thread_id = 100
        worker = self.active_shift_user(message)
        worker.update(shift_chat_id=message.chat.id, selected_capture_loaded=True,
                      break_active=True, total_break=module.timedelta(minutes=45))
        before = deepcopy(worker)
        sheet = self.task_sheets()
        with patch.object(module, "get_sheet", return_value=sheet):
            module.handle_text(message)
            self.assertIn("Опишіть завдання", module.bot.sent[-1][1])
            foreign = self.message("Стороннє повідомлення")
            module.handle_text(foreign)
            foreign.from_user.id = 456
            foreign.message_thread_id = 100
            module.handle_text(foreign)
            self.assertFalse(sheet.worksheet("Питання ").appended)
            message.text = "=приклад"
            module.handle_text(message)
        row, options = sheet.worksheet("Питання ").appended[0]
        self.assertEqual(row[1:5], ["Завдання", "Well Place 2", "=приклад", "Активне"])
        self.assertEqual(row[6:8], ["Іван Петренко", "Іван Петренко"])
        self.assertEqual(options["value_input_option"], "RAW")
        self.assertEqual(worker, before)
        self.assertFalse(sheet.created)
        self.assertEqual(module.bot.sent[-1][2]["reply_markup"].rows, module.main_keyboard().rows)

    def test_add_task_in_work_menus_and_delegation_without_opening_shift(self):
        module = self.module
        for markup in (module.main_keyboard(), module.delegate_action_keyboard(), module.bot_topic_keyboard()):
            self.assertIn("Додати задачу", sum(markup.rows, []))
        for markup in (module.events_keyboard(), module.materials_keyboard(), module.calculations_keyboard()):
            self.assertNotIn("Додати задачу", sum(markup.rows, []))
        message = self.message()
        message.message_thread_id = 456
        sheet = self.task_sheets()
        with patch.object(module, "get_sheet", return_value=sheet):
            for text in (module.MARK_FOR_MASTER_TEXT, "Коваль Роман", module.ADD_TASK_TEXT,
                         "Well Place", "Заміряти"):
                message.text = text
                module.handle_text(message)
        row, _ = sheet.worksheet("Питання ").appended[0]
        self.assertEqual(row[6:8], ["Коваль Роман", "Іван Петренко"])
        self.assertIsNone(module.users["123"]["pending_delegate"])
        self.assertFalse(any(user["shift_started"] for user in module.users.values()))
        self.assertFalse(sheet.created)

    def test_task_can_cancel_from_general_work_and_events_without_writes(self):
        module = self.module
        sheet = self.task_sheets()
        with patch.object(module, "get_sheet", return_value=sheet):
            for thread in (None, int(module.GENERAL_WORK_THREAD_ID), int(module.BOT_TOPIC_THREAD_ID)):
                message = self.message(module.ADD_TASK_TEXT)
                message.message_thread_id = thread
                if module.is_general_work_topic(message):
                    module.general_work_callback(self.callback(message, "gw:task"))
                else:
                    module.handle_text(message)
                self.assertIn("Оберіть об’єкт", module.bot.sent[-1][1])
                message.text = module.EVENT_CANCEL_TEXT
                if thread is None:
                    message.message_thread_id = 1
                module.handle_text(message)
                self.assertIn("скасовано", module.bot.sent[-1][1])
                self.assertIsNone(module.users["123"]["pending_event"])
        self.assertFalse(sheet.created or sheet.worksheet("Питання ").appended)

    def test_task_cannot_consume_open_or_close_questions_or_shift_controls(self):
        module = self.module
        message = self.message(module.ADD_TASK_TEXT)
        message.message_thread_id = 456
        user = self.active_shift_user(message)
        user["shift_chat_id"] = message.chat.id
        with patch.object(module, "get_sheet") as sheet:
            for key in ("pending_shift_start", "pending_shift_close", "pending_general_work"):
                user[key] = {"chat_id": str(message.chat.id), "thread_id": "456"}
                module.handle_text(message)
                self.assertIn("Спочатку завершіть", module.bot.sent[-1][1])
                self.assertIsNone(user["pending_event"])
                self.assertIsNotNone(user[key])
                user[key] = None
            module.handle_text(message)
            message.text = module.END_SHIFT_TEXT
            with patch.object(module, "end_shift") as close:
                module.handle_text(message)
                close.assert_called_once_with(message)
            self.assertIsNone(user["pending_event"])
            sheet.assert_not_called()

    def test_task_flow_keeps_assignee_and_initiator_separate(self):
        objects = FakeWorksheet(
            "Об’єкти",
            headers=["об’єкт", "active"],
            records=[{"об’єкт": "Кротошин", "active": "TRUE"}],
        )
        workers = FakeWorksheet(
            "Працівники",
            headers=["telegram_user_id", "ПІБ", "роль", "бригада", "active"],
            records=[{
                "telegram_user_id": "5101350452",
                "ПІБ": "Коваль Роман",
                "роль": "Майстер",
                "бригада": "Резуненко",
                "active": "TRUE",
            }],
        )
        events = FakeWorksheet(
            "Питання ",
            headers=[
                "17.серпня", "Тема ", "Об'єкт ", "Питання ", "", "День Народження ",
                "Адресат / виконавець", "Ініціатор / реєстратор",
            ],
        )
        spreadsheet = FakeSpreadsheet([objects, workers, events])
        self.module.get_sheet = lambda: spreadsheet
        message = self.message()

        self.assertTrue(self.module.handle_events_text(message, "Завдання"))
        self.assertTrue(self.module.handle_events_text(message, "Кротошин"))
        self.assertTrue(self.module.handle_events_text(message, "Коваль Роман | 5101350452"))
        self.assertTrue(self.module.handle_events_text(message, "Перевірити риштування"))

        row, _ = events.appended[0]
        self.assertEqual(row[1], "Завдання")
        self.assertEqual(row[2], "Кротошин")
        self.assertEqual(row[3], "Перевірити риштування")
        self.assertEqual(row[4], "Активне")
        self.assertEqual(row[6], "Коваль Роман")
        self.assertEqual(row[7], "Іван Петренко")

        self.assertTrue(self.module.handle_events_text(message, self.module.ACTIVE_TASKS_TEXT))
        active_record = self.module.get_user(123, "Іван Петренко")["pending_event"]["records"][0]
        self.assertTrue(self.module.handle_events_text(message, self.module.event_record_button(active_record)))
        self.assertTrue(self.module.handle_events_text(message, self.module.COMPLETE_TASK_TEXT))
        self.assertEqual(events.cell_updates, [(2, 5, "Виконано")])
        self.assertIsNone(self.module.get_user(123, "Іван Петренко")["pending_event"])

    def test_missing_events_sheet_is_not_created(self):
        spreadsheet = FakeSpreadsheet()
        self.module.get_sheet = lambda: spreadsheet

        with self.assertRaisesRegex(ValueError, "немає вкладки «Події» або «Питання»"):
            self.module.append_question_to_events(
                self.message(),
                "Well Place 2",
                "Тестове питання",
            )

        self.assertEqual(spreadsheet.created, [])

    def test_events_sheet_is_preferred_when_both_targets_exist(self):
        headers = ["тип", "об’єкт", "питання", "unused", "", "адресат", "ініціатор"]
        events = FakeWorksheet("Події", headers=headers)
        questions = FakeWorksheet("Питання ", headers=headers)
        spreadsheet = FakeSpreadsheet([questions, events])
        self.module.get_sheet = lambda: spreadsheet

        title = self.module.append_question_to_events(
            self.message(),
            "Well Place",
            "Тестове питання",
        )

        self.assertEqual(title, "Події")
        self.assertEqual(len(events.appended), 1)
        self.assertEqual(questions.appended, [])

    def test_calculations_keyboard_contains_requested_actions(self):
        self.assertEqual(
            self.module.calculations_keyboard().rows,
            [
                [self.module.CALC_ADVANCE_TEXT, self.module.CALC_FULL_PAYMENT_TEXT],
                [self.module.CALC_ADJUSTMENT_TEXT, self.module.CALC_BALANCE_TEXT],
                [self.module.CALC_HISTORY_TEXT, self.module.CALC_CLOSE_CAPTURE_TEXT],
            ],
        )

    def test_weekly_summary_extends_full_template_horizon(self):
        worksheet = FakeWeeklySummaryWorksheet(
            last_template_start=274,
            last_visible_start=76,
        )
        spreadsheet = FakeWeeklySummarySpreadsheet(worksheet)

        created = self.module.ensure_weekly_summary_horizon(spreadsheet)

        self.assertEqual(created, 41)
        self.assertEqual(len(spreadsheet.batch_updates), 1)
        requests = spreadsheet.batch_updates[0]["requests"]
        self.assertEqual(
            requests[0],
            {
                "appendDimension": {
                    "sheetId": worksheet.id,
                    "dimension": "ROWS",
                    "length": 29,
                }
            },
        )
        copy_requests = [request["copyPaste"] for request in requests if "copyPaste" in request]
        self.assertEqual(len(copy_requests), 41)
        self.assertEqual(copy_requests[0]["source"]["startRowIndex"], 3)
        self.assertEqual(copy_requests[0]["source"]["endRowIndex"], 21)
        self.assertEqual(copy_requests[0]["destination"]["startRowIndex"], 291)
        self.assertEqual(copy_requests[-1]["destination"]["startRowIndex"], 1011)
        self.assertFalse(
            any("addConditionalFormatRule" in request for request in requests)
        )

    def test_weekly_summary_does_not_duplicate_ready_templates(self):
        worksheet = FakeWeeklySummaryWorksheet(
            last_template_start=1012,
            last_visible_start=76,
            row_count=1029,
        )
        spreadsheet = FakeWeeklySummarySpreadsheet(worksheet)

        created = self.module.ensure_weekly_summary_horizon(spreadsheet)

        self.assertEqual(created, 0)
        self.assertEqual(spreadsheet.batch_updates, [])

    def test_sasha_button_is_visible_only_to_configured_people(self):
        base_rows = self.module.calculations_keyboard(123).rows
        andriy_rows = self.module.calculations_keyboard(1890913278).rows
        pavlo_rows = self.module.calculations_keyboard("5665169791").rows

        self.assertNotIn([self.module.CALC_SASHA_GAVE_TEXT], base_rows)
        self.assertEqual(andriy_rows[-1], [self.module.CALC_SASHA_GAVE_TEXT])
        self.assertEqual(pavlo_rows[-1], [self.module.CALC_SASHA_GAVE_TEXT])
        self.assertEqual(
            self.module.SASHA_RECEIPT_ALLOWED_USER_IDS,
            frozenset({"1890913278", "5665169791"}),
        )

    def test_worker_lookup_supports_live_blank_telegram_id_header(self):
        workers = FakeWorksheet(
            "Працівники",
            headers=["", "ПІБ", "роль", "бригада", "active"],
            records=[{
                "": "123",
                "ПІБ": "Іван Петренко",
                "роль": "Бригадир",
                "бригада": "Резуненко",
                "active": "TRUE",
            }],
        )
        self.module.get_sheet = lambda: FakeSpreadsheet([workers])

        worker = self.module.get_worker(123)

        self.assertEqual(worker["telegram_user_id"], "123")
        self.assertEqual(worker["name"], "Іван Петренко")

    def test_calculations_command_activates_current_topic_without_env(self):
        self.module.CALCULATIONS_THREAD_ID = None
        message = self.message("/calculations")

        self.module.calculations_command(message)

        self.assertTrue(self.module.is_calculations_topic(message))
        self.assertEqual(
            self.module.bot.sent[-1][2]["reply_markup"].rows,
            self.module.calculations_keyboard().rows,
        )

    def test_sasha_receipt_flow_writes_only_column_l_after_confirmation(self):
        spreadsheet = self.calculation_sheets()
        original_get_sheet = self.module.get_sheet
        self.module.get_sheet = lambda: spreadsheet
        message = self.sasha_receipt_message()
        try:
            self.assertTrue(
                self.module.handle_calculations_text(
                    message,
                    self.module.CALC_SASHA_GAVE_TEXT,
                )
            )
            pending = self.module.get_user(
                message.from_user.id,
                "Андрій Резуненко",
            )["pending_calculation"]
            self.assertEqual(pending["stage"], "sasha_kind")
            self.assertEqual(
                self.module.bot.sent[-1][2]["reply_markup"].rows,
                [["Аванс", "Розрахунок"], [self.module.CALC_CANCEL_TEXT]],
            )

            for text in ("Аванс", "Well Place", "2 низ", "2500,50"):
                self.assertTrue(self.module.handle_calculations_text(message, text))

            self.assertEqual(pending["stage"], "confirm")
            self.assertEqual(spreadsheet.sheets["Виплати"].appended, [])
            confirmation = self.module.bot.sent[-1][1]
            self.assertIn("Операція: Саша дав", confirmation)
            self.assertIn("Тип: Аванс", confirmation)
            self.assertNotIn("Коментар", confirmation)

            self.assertTrue(
                self.module.handle_calculations_text(
                    message,
                    self.module.CALC_CONFIRM_TEXT,
                )
            )
        finally:
            self.module.get_sheet = original_get_sheet

        row, options = spreadsheet.sheets["Виплати"].appended[0]
        self.assertEqual(options, {"value_input_option": "USER_ENTERED"})
        self.assertEqual(row[1:], [
            "", 0.0, 0.0, "", "Саша дав — Аванс", "Well Place", "2 низ",
            "Не застосовується", "Андрій Резуненко", "1890913278", 2500.5,
        ])

    def test_sasha_receipt_supports_settlement_subtype(self):
        spreadsheet = self.calculation_sheets()
        original_get_sheet = self.module.get_sheet
        self.module.get_sheet = lambda: spreadsheet
        message = self.sasha_receipt_message(user_id=5665169791)
        try:
            for text in (
                self.module.CALC_SASHA_GAVE_TEXT,
                self.module.CALC_SASHA_SETTLEMENT_TEXT,
                "Well Place",
                "2 низ",
                "10000",
                self.module.CALC_CONFIRM_TEXT,
            ):
                self.assertTrue(self.module.handle_calculations_text(message, text))
        finally:
            self.module.get_sheet = original_get_sheet

        row, _ = spreadsheet.sheets["Виплати"].appended[0]
        self.assertEqual(row[5], "Саша дав — Розрахунок")
        self.assertEqual(row[9:12], ["Павло Майба", "5665169791", 10000.0])

    def test_unauthorized_user_cannot_start_or_forge_sasha_receipt(self):
        message = self.calculations_topic_message(self.module.CALC_SASHA_GAVE_TEXT)

        self.assertTrue(
            self.module.handle_calculations_text(
                message,
                self.module.CALC_SASHA_GAVE_TEXT,
            )
        )
        user = self.module.get_user(message.from_user.id, "Іван Петренко")
        self.assertIsNone(user["pending_calculation"])
        self.assertIn("доступна тільки", self.module.bot.sent[-1][1])

        spreadsheet = self.calculation_sheets()
        original_get_sheet = self.module.get_sheet
        self.module.get_sheet = lambda: spreadsheet
        try:
            with self.assertRaises(PermissionError):
                self.module.append_payment_operation(message, {
                    "worker": None,
                    "amount": 5000,
                    "comment": "",
                    "type": "Саша дав — Аванс",
                    "source": "Саша",
                    "object": {"name": "Well Place"},
                    "capture": {"name": "2 низ"},
                    "capture_status": "Не застосовується",
                })
        finally:
            self.module.get_sheet = original_get_sheet
        self.assertEqual(spreadsheet.sheets["Виплати"].appended, [])

    def test_payments_schema_requires_new_receipt_column_l(self):
        legacy_headers = list(self.module.PAYMENT_HEADERS[:-1])
        worksheet = FakeWorksheet("Виплати", headers=legacy_headers)

        with self.assertRaisesRegex(ValueError, "A:L"):
            self.module.validate_payments_sheet(worksheet)

    def test_decimal_comma_hours_are_not_numericised_as_thousands(self):
        spreadsheet = self.calculation_sheets(daily_records=[
            {"Дата": "04.09.2026", "Працівник": "Коваль Роман", "Години": "9,08"},
            {"Дата": "16.09.2026", "Працівник": "Коваль Роман", "Години": "12,82"},
        ])
        original_get_sheet = self.module.get_sheet
        self.module.get_sheet = lambda: spreadsheet
        try:
            worker = self.module.get_active_payment_workers()[1]
            summary = self.module.get_worker_financial_summary(worker)
        finally:
            self.module.get_sheet = original_get_sheet

        self.assertEqual(summary["hours"], 21.9)
        self.assertEqual(summary["accrued"], 5475.0)

    def test_formatted_decimal_comma_rates_and_payments_keep_their_scale(self):
        spreadsheet = self.calculation_sheets(
            payment_records=[{
                "Дата": "20.09.2026",
                "Працівник": "Коваль Роман",
                "Виплачено, грн": "500,00",
                "Коригування, грн": "0,00",
            }],
            daily_records=[{
                "Дата": "20.09.2026",
                "Працівник": "Коваль Роман",
                "Години": "4,00",
            }],
        )
        spreadsheet.sheets["Працівники"].records[1]["ставка, грн/год"] = "250,00"
        spreadsheet.sheets["Працівники"].records[1]["початковий баланс, грн"] = "100,00"
        original_get_sheet = self.module.get_sheet
        self.module.get_sheet = lambda: spreadsheet
        try:
            worker = self.module.get_active_payment_workers()[1]
            summary = self.module.get_worker_financial_summary(worker)
        finally:
            self.module.get_sheet = original_get_sheet

        self.assertEqual(worker["rate"], 250.0)
        self.assertEqual(worker["initial_balance"], 100.0)
        self.assertEqual(summary["paid"], 500.0)
        self.assertEqual(summary["balance"], 600.0)

    def test_sasha_receipt_amount_never_changes_worker_balance(self):
        spreadsheet = self.calculation_sheets(
            payment_records=[{
                "Дата": "20.09.2026",
                "Працівник": "Коваль Роман",
                "Виплачено, грн": 500,
                "Коригування, грн": 0,
                "Тип операції": "Аванс",
                "Отримано від Саші, грн": 0,
            }, {
                "Дата": "21.09.2026",
                "Працівник": "Коваль Роман",
                "Виплачено, грн": 0,
                "Коригування, грн": 0,
                "Тип операції": "Саша дав — Аванс",
                "Отримано від Саші, грн": 10000,
            }],
            daily_records=[
                {"Дата": "20.09.2026", "Працівник": "Коваль Роман", "Години": "4,0"},
            ],
        )
        original_get_sheet = self.module.get_sheet
        self.module.get_sheet = lambda: spreadsheet
        try:
            worker = self.module.get_active_payment_workers()[1]
            summary = self.module.get_worker_financial_summary(worker)
        finally:
            self.module.get_sheet = original_get_sheet

        self.assertEqual(summary["paid"], 500.0)
        self.assertEqual(summary["balance"], 600.0)

    def test_money_parser_still_accepts_decimal_comma_and_grouped_spaces(self):
        self.assertEqual(
            self.module.parse_calculation_amount("2 500,50 грн", "Аванс"),
            2500.5,
        )

    def test_advance_flow_filters_captures_and_appends_exact_payment_row(self):
        spreadsheet = self.calculation_sheets()
        self.module.get_sheet = lambda: spreadsheet
        message = self.calculations_topic_message()

        for text in (
            self.module.CALC_ADVANCE_TEXT,
            "Коваль Роман | 5101350452",
            "Well Place",
        ):
            self.assertTrue(self.module.handle_calculations_text(message, text))

        pending = self.module.get_user(123, "Іван Петренко")["pending_calculation"]
        self.assertEqual([item["name"] for item in pending["captures"]], ["2 низ"])

        for text in ("2 низ", "2500,50", self.module.CALC_SKIP_COMMENT_TEXT, self.module.CALC_CONFIRM_TEXT):
            self.assertTrue(self.module.handle_calculations_text(message, text))

        row, options = spreadsheet.sheets["Виплати"].appended[0]
        self.assertEqual(options, {"value_input_option": "USER_ENTERED"})
        self.assertEqual(row[1:], [
            "Коваль Роман", 2500.5, 0.0, "", "Аванс", "Well Place", "2 низ",
            "Відкрита", "Іван Петренко", "123", 0.0,
        ])
        self.assertEqual(spreadsheet.created, [])

    def test_signed_adjustment_is_written_only_to_adjustment_column(self):
        spreadsheet = self.calculation_sheets()
        self.module.get_sheet = lambda: spreadsheet
        message = self.calculations_topic_message()
        for text in (
            self.module.CALC_ADJUSTMENT_TEXT,
            "Коваль Роман | 5101350452",
            "Well Place",
            "2 низ",
            "-300",
            "Утримання за інструмент",
            self.module.CALC_CONFIRM_TEXT,
        ):
            self.assertTrue(self.module.handle_calculations_text(message, text))

        row, _ = spreadsheet.sheets["Виплати"].appended[0]
        self.assertEqual(row[2], 0.0)
        self.assertEqual(row[3], -300.0)
        self.assertEqual(row[4], "Утримання за інструмент")
        self.assertEqual(row[5], "Коригування")

    def test_full_payment_button_routes_through_calculations_topic(self):
        spreadsheet = self.calculation_sheets()
        self.module.get_sheet = lambda: spreadsheet
        message = self.calculations_topic_message(self.module.CALC_FULL_PAYMENT_TEXT)

        self.module.handle_text(message)

        pending = self.module.get_user(123, "Іван Петренко")["pending_calculation"]
        self.assertEqual(pending["operation_type"], "Повний розрахунок")
        self.assertEqual(pending["stage"], "worker")
        self.assertIn("Оберіть працівника", self.module.bot.sent[-1][1])

    def test_balance_matches_sheet_formula(self):
        spreadsheet = self.calculation_sheets(
            payment_records=[
                {
                    "Дата": "20.09.2026",
                    "Працівник": "Коваль Роман",
                    "Виплачено, грн": 500,
                    "Коригування, грн": 0,
                },
                {
                    "Дата": "21.09.2026",
                    "Працівник": "Коваль Роман",
                    "Виплачено, грн": 0,
                    "Коригування, грн": -100,
                },
            ],
            daily_records=[
                {"Дата": "20.09.2026", "Працівник": "Коваль Роман", "Години": 8},
                {"Дата": "21.09.2026", "Працівник": "Коваль Роман", "Години": 4},
            ],
        )
        self.module.get_sheet = lambda: spreadsheet
        message = self.calculations_topic_message()

        self.module.handle_calculations_text(message, self.module.CALC_BALANCE_TEXT)
        self.module.handle_calculations_text(message, "Коваль Роман | 5101350452")

        response = self.module.bot.sent[-1][1]
        self.assertIn("Нараховано: 3 000,00 грн", response)
        self.assertIn("Виплачено: 500,00 грн", response)
        self.assertIn("Коригування: -100,00 грн", response)
        self.assertIn("Поточний баланс: 2 500,00 грн", response)

    def test_history_shows_latest_payment_first(self):
        spreadsheet = self.calculation_sheets(payment_records=[
            {
                "Дата": "20.09.2026", "Працівник": "Коваль Роман",
                "Виплачено, грн": 500, "Коригування, грн": 0,
                "Тип операції": "Аванс", "Захватка": "2 низ",
            },
            {
                "Дата": "21.09.2026", "Працівник": "Коваль Роман",
                "Виплачено, грн": 0, "Коригування, грн": 150,
                "Тип операції": "Коригування", "Захватка": "2 низ",
            },
        ])
        self.module.get_sheet = lambda: spreadsheet
        message = self.calculations_topic_message()

        self.module.handle_calculations_text(message, self.module.CALC_HISTORY_TEXT)
        self.module.handle_calculations_text(message, "Коваль Роман | 5101350452")

        response = self.module.bot.sent[-1][1]
        self.assertLess(response.index("21.09.2026"), response.index("20.09.2026"))
        self.assertIn("Коригування | 150,00 грн", response)

    def test_close_capture_appends_zero_operation_and_deactivates_capture(self):
        spreadsheet = self.calculation_sheets()
        self.module.get_sheet = lambda: spreadsheet
        message = self.calculations_topic_message()
        for text in (
            self.module.CALC_CLOSE_CAPTURE_TEXT,
            "Well Place",
            "2 низ",
            self.module.CALC_CONFIRM_TEXT,
        ):
            self.assertTrue(self.module.handle_calculations_text(message, text))

        row, _ = spreadsheet.sheets["Виплати"].appended[0]
        self.assertEqual(row[1], "Іван Петренко")
        self.assertEqual(row[2:4], [0.0, 0.0])
        self.assertEqual(row[5], "Закриття захватки")
        self.assertEqual(row[8], "Закрита")
        self.assertEqual(spreadsheet.sheets["Захватки"].cell_updates, [(2, 4, False)])
        self.assertEqual(self.module.get_active_captures_for_object("Well Place"), [])


if __name__ == "__main__":
    unittest.main()
