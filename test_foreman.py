import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from test_bot_events import FakeSpreadsheet, FakeWorksheet, load_bot_module
from work_time_history import sheet_rows
from test_work_time import create_app

if create_app:
    from work_time_dashboard import valid_snapshot, valid_history_row, merge_rows


class ForemanTests(unittest.TestCase):
    def setUp(self):
        b = self.b = load_bot_module()
        self.owner = NS(id=b.FOREMAN_ID, first_name="Андрій", last_name="", username="")
        self.dm = NS(chat=NS(id=b.FOREMAN_ID, type="private"), from_user=self.owner,
                     message_id=66, message_thread_id=None, reply_to_message=None)
        self.group = NS(chat=NS(id=b.WEATHER_CHAT_ID, type="supergroup"), from_user=self.owner,
                        message_id=80, message_thread_id=777, reply_to_message=None)
        self.worker = dict(telegram_user_id=str(b.FOREMAN_ID), name="Резуненко", role="Бригадир")
        self.regular = dict(name="АТБ 2", project="Well Place", capture_id="atb2")
        self.general = dict(name=b.GENERAL_WORK_NAME, project="Well Place", capture_id=b.GENERAL_WORK_CAPTURE_ID)
        self.shifts = FakeWorksheet("Зміни", headers=b.SHIFT_HEADERS)
        self.reports = FakeWorksheet(b.SHIFT_REPORT_SHEET, headers=b.SHIFT_REPORT_HEADERS)
        book = FakeSpreadsheet([self.shifts, self.reports])
        for name, result in [("get_worker", self.worker), ("get_sheet", book),
                             ("get_active_captures", [self.general, self.regular]),
                             ("goals_for_active_shift", []), ("load_selected_capture", self.regular)]:
            stub = patch.object(b, name, return_value=result)
            stub.start()
            self.addCleanup(stub.stop)
        stub = patch.object(b, "now_dt")
        self.clock = stub.start()
        self.addCleanup(stub.stop)
        self.at(6, 30)
        b.work_time_feed.enabled = True
        b.work_time_feed.chat_id = str(b.WEATHER_CHAT_ID)
        self.user = b.get_user(b.FOREMAN_ID, "Андрій")
        self.user["selected_capture"] = self.regular

    def at(self, hour, minute=0):
        self.clock.return_value = self.b.datetime(2026, 12, 18, hour, minute, tzinfo=self.b.KYIV_TZ)
        return self.clock.return_value

    def click(self, action, origin=None, user=None):
        prompt = NS(**vars(origin or self.dm))
        if action in ("start", "end"):
            data = "fm:" + action
        else:
            pending = self.user["pending_foreman"]
            data = "fm:" + pending["token"] + ":" + action
            prompt.message_id = pending["prompt_id"]
        call = NS(from_user=user or self.owner, message=prompt, id="call", data=data)
        self.b.foreman_callback(call)
        return call

    def text(self, message, text):
        message.text = text
        self.b.handle_text(message)

    def begin(self):
        self.click("start")
        self.assertFalse(self.user["shift_started"])
        self.click("now")
        return self.user["shift_id"]

    def test_personal_lower_keyboard_only_on_owner_reply(self):
        b = self.b
        b.FOREMAN_EVENTS_MENU = True
        self.group.message_thread_id = None
        with patch.object(b, "goals_for_user_date", return_value=[]):
            self.text(self.group, b.EVENTS_STATUS_TEXT)
        [(chat, _, opts)] = b.bot.sent
        self.assertEqual(chat, self.group.chat.id)
        self.assertEqual(opts["reply_parameters"].message_id, self.group.message_id)
        self.assertFalse(opts["reply_parameters"].allow_sending_without_reply)
        keys = opts["reply_markup"]
        self.assertTrue(keys.options["selective"])
        self.assertTrue(keys.options["is_persistent"])
        self.assertEqual(keys.rows[-1], ["БРИГАДИР+", "БРИГАДИР-"])
        self.assertEqual(keys.rows[:-1], b.events_keyboard().rows)
        b.send_with_keyboard(self.group, "Опис задачі для @someone")
        self.assertIsNone(b.bot.sent[-1][2]["reply_markup"])
        self.group.from_user = NS(id=123)
        b.send_with_keyboard(self.group, "Меню")
        worker_keys = b.bot.sent[-1][2]["reply_markup"]
        self.assertTrue(worker_keys.options["selective"])
        self.assertEqual(worker_keys.rows, b.events_keyboard().rows)
        self.text(self.group, "БРИГАДИР+")
        self.assertIsNone(self.user.get("pending_foreman"))
        self.assertFalse(self.user["shift_started"])
        self.group.from_user = self.owner
        self.group.sender_chat = NS(id=-11)
        self.text(self.group, "БРИГАДИР+")
        self.assertIsNone(self.user.get("pending_foreman"))

    def test_reading_plans_after_foreman_start_does_not_block_handover(self):
        b = self.b
        b.FOREMAN_EVENTS_MENU = True
        self.group.message_thread_id = None
        self.at(7, 31)
        self.text(self.group, "БРИГАДИР+")
        uid = self.user["shift_id"]
        self.text(self.group, b.SHIFT_GOAL_TEXT)
        prompt = NS(**vars(self.group))
        prompt.message_id = self.user["pending_goal"]["goal_message_id"]
        prompt.message_thread_id = 1
        b.handle_goal_callback(NS(from_user=self.owner, message=prompt, id="goal", data="g:new"))
        b.handle_goal_callback(NS(from_user=self.owner, message=prompt, id="goal", data="g:type:personal"))
        self.at(7, 42)
        self.text(self.group, "План бригади\nПеревірити доставку")
        self.text(self.group, b.SHIFT_GOAL_TEXT)
        self.assertIn("План бригади\nПеревірити доставку", b.bot.sent[-2][1])
        self.text(self.group, "БРИГАДИР-")
        self.assertIsNone(self.user["foreman_started_at"])
        self.assertEqual(self.user["shift_capture"], self.regular)
        self.assertEqual(self.user["shift_id"], uid)
        self.assertEqual(self.user["shift_start_time"].minute, 31)
        self.assertFalse(self.shifts.appended)

    def test_morning_report_does_not_replace_the_personal_row(self):
        b = self.b
        b.FOREMAN_EVENTS_MENU = True
        self.at(6)
        with patch.object(b, "daily_shift_report_parts", return_value=["Звіт"]), \
                patch.object(b.time, "sleep", side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                b.morning_report_scheduler()
        self.assertEqual(b.bot.sent, [(b.WEATHER_CHAT_ID, "Звіт", {"parse_mode": "HTML"})])

    def test_changing_action_cancels_old_manual_time(self):
        b = self.b
        b.FOREMAN_EVENTS_MENU = True
        self.group.message_thread_id = None
        b.ask_foreman_time(self.group, self.user, "start")
        self.click("manual", self.group)
        with patch.object(b, "goals_for_user_date", return_value=[]):
            self.text(self.group, b.EVENTS_STATUS_TEXT)
        self.assertFalse(b.handle_foreman_time(self.group, "05:45"))
        self.assertFalse(self.user["shift_started"])

    def test_events_manual_switch_is_scoped_and_counts_once(self):
        b = self.b
        b.FOREMAN_EVENTS_MENU = True
        b.start_shift(self.group)
        self.text(self.group, b.SKIP_SHIFT_GOAL_TEXT)
        uid = self.user["shift_id"]
        self.group.message_thread_id = None
        self.at(9)
        b.bot.sent.clear()
        b.ask_foreman_time(self.group, self.user, "start")
        self.assertIsNone(self.user["foreman_started_at"])
        self.click("now", self.group, NS(id=123))
        self.assertIsNone(self.user["foreman_started_at"])
        self.group.message_thread_id = 777
        self.click("now", self.group)
        self.assertIsNone(self.user["foreman_started_at"])
        self.group.message_thread_id = 1
        self.click("manual", self.group)
        self.group.message_thread_id = None
        self.text(self.group, "09:30")
        self.assertIsNone(self.user["foreman_started_at"])
        self.text(self.group, "08:15")
        self.assertEqual(self.user["foreman_started_at"].minute, 15)
        self.assertEqual(b.current_work_capture(self.user), self.general)
        b.ask_foreman_time(self.group, self.user, "end")
        replay = self.click("now", self.group)
        b.foreman_callback(replay)
        self.assertEqual(self.user["shift_id"], uid)
        self.assertEqual(self.user["shift_capture"], self.regular)
        self.assertEqual(len(self.user["foreman_intervals"]), 1)
        self.assertTrue(all(chat == self.group.chat.id for chat, _, _ in b.bot.sent))
        self.assertFalse(self.shifts.appended)
        self.at(10)
        self.text(self.group, b.END_SHIFT_TEXT)
        self.text(self.group, b.SKIP_SHIFT_REPORT_TEXT)
        self.text(self.group, b.CLEANUP_YES_TEXT)
        self.assertEqual(len(self.shifts.appended), 1)
        row = self.shifts.appended[0][0]
        self.assertEqual(row[3], "03:30:00")
        self.assertEqual(row[20:22], [2.75, 0.75])
        self.assertEqual(json.loads(row[22])["foreman_seconds"], 2700)

    def test_events_direct_start_cancel_and_handover_stay_in_topic(self):
        b = self.b
        b.FOREMAN_EVENTS_MENU = True
        self.group.message_thread_id = None
        b.ask_foreman_time(self.group, self.user, "start")
        self.click("cancel", self.group)
        self.assertFalse(self.user["shift_started"])
        self.text(self.group, "БРИГАДИР+")
        uid = self.user["shift_id"]
        self.assertTrue(uid)
        self.at(7, 30)
        b.ask_foreman_time(self.group, self.user, "end")
        self.click("manual", self.group)
        self.text(self.group, "07:15")
        self.click("pick0", self.group)
        self.text(self.group, b.SKIP_SHIFT_GOAL_TEXT)
        self.assertEqual(self.user["shift_id"], uid)
        self.assertEqual(self.user["shift_capture"], self.regular)
        self.assertIsNone(self.user["foreman_started_at"])
        self.assertFalse(self.shifts.appended)
        self.assertTrue(all(chat == self.group.chat.id for chat, _, _ in b.bot.sent))

    def test_private_buttons_and_forged_callbacks(self):
        b = self.b
        other = NS(id=123)
        self.group.message_thread_id = None
        self.group.from_user = other
        b.foreman_command(self.group)
        self.click("start", self.group, other)
        self.assertFalse(b.bot.sent)
        self.group.from_user = self.owner
        b.foreman_command(self.group)
        self.assertEqual(b.bot.sent[-1][0], b.FOREMAN_ID)
        self.assertEqual(b.bot.sent[-1][2]["reply_markup"].rows, [["БРИГАДИР+", "БРИГАДИР-"], ["Час вручну"]])
        self.assertNotIn("БРИГАДИР", str(b.events_keyboard().rows))
        self.click("start", self.group)
        self.click("now", user=other)
        self.assertFalse(self.user["shift_started"])
        self.assertTrue(all(chat == b.FOREMAN_ID for chat, _, _ in b.bot.sent))
        self.click("cancel")
        self.assertFalse(self.user["shift_started"])

    def test_personal_topic_and_skip_goal(self):
        b = self.b
        self.group.message_thread_id = None
        self.group.json = {"ephemeral_message_id": 777}
        with patch.object(b, "private_topic_panel", return_value=778) as send:
            b.foreman_command(self.group)
            self.assertEqual(send.call_args.kwargs["reply"], 777)
            self.click("start", self.group)
            self.assertEqual(send.call_args.kwargs["callback"], "call")
            self.assertFalse(b.bot.sent)
        self.group.json = {"ephemeral_message_id": 778}
        self.click("now", self.group)
        uid = self.user["shift_id"]
        self.assertTrue(uid)
        self.assertEqual(b.bot.sent[-1][0], b.FOREMAN_ID)
        self.at(9)
        self.click("end")
        self.click("now")
        self.click("pick0")
        prompt = NS(**vars(self.dm))
        prompt.message_id = self.user["pending_shift_start"]["prompt_id"]
        b.skip_shift_goal_callback(NS(from_user=self.owner, message=prompt, id="skip"))
        self.assertEqual(self.user["shift_id"], uid)
        self.assertIsNone(self.user["foreman_started_at"])
        self.assertEqual(self.user["shift_capture"], self.regular)
        self.assertFalse(self.shifts.appended)

    def test_cannot_switch_when_closing_or_affect_another_worker(self):
        b = self.b
        self.begin()
        self.at(8)
        b.start_shift(self.group, target_worker=self.worker)
        self.assertIsNone(self.user["pending_foreman"])
        b.end_shift(self.group)
        self.click("end")
        self.assertIsNone(self.user["pending_foreman"])
        self.assertTrue(self.user["foreman_started_at"])
        self.assertFalse(self.shifts.appended)

    @unittest.skipUnless(create_app, "Requires dashboard dependencies")
    def test_one_day_one_row_with_goal_general_break_and_automatic_end_of_duty(self):
        b = self.b
        uid = self.begin()
        self.assertEqual(b.current_work_capture(self.user), self.general)
        self.assertEqual(self.user["selected_capture"], self.regular)
        self.assertTrue(valid_snapshot(b.work_time_feed.pending[uid]))
        self.at(8, 30)
        self.text(self.group, b.START_SHIFT_TEXT)
        self.click("pick0", self.group)
        with patch.object(b, "append_shift_goal") as goal:
            self.text(self.group, "Перетяжка 50 м2")
            self.assertEqual(goal.call_args.args[1]["shift_id"], uid)
        self.assertEqual(self.user["shift_id"], uid)
        self.assertEqual(self.user["shift_start_time"].hour, 6)
        self.assertEqual(b.current_work_capture(self.user), self.regular)
        self.at(11)
        self.click("start")
        replay = self.click("now")
        self.at(11, 30)
        b.foreman_callback(replay)
        self.assertEqual(self.user["foreman_started_at"].minute, 0)
        self.click("end")
        self.click("now")
        self.assertEqual(b.current_work_capture(self.user), self.regular)
        self.at(13)
        b.start_break(self.group)
        self.at(13, 30)
        b.stop_break(self.group)
        b.submit_general_work_time(self.group, self.user, "start", self.at(16))
        b.submit_general_work_time(self.group, self.user, "end", self.at(17))
        self.at(18)
        self.click("start")
        self.click("now")
        self.at(19)
        self.text(self.group, b.END_SHIFT_TEXT)
        self.text(self.group, b.SKIP_SHIFT_REPORT_TEXT)
        self.text(self.group, b.CLEANUP_YES_TEXT)
        self.assertFalse(self.user["shift_started"])
        self.assertEqual(len(self.shifts.appended), 1)
        row = self.shifts.appended[0][0]
        self.assertEqual((row[3], row[4], row[10], row[11]), ("12:00:00", "АТБ 2", "00:30:00", 12))
        self.assertEqual(row[20:22], [7.5, 4.5])
        detail = json.loads(row[22])
        self.assertEqual(detail["foreman_seconds"], 12600)
        self.assertEqual(detail["general_seconds"], 16200)
        observed = b.work_time_feed.pending[uid]
        self.assertTrue(valid_snapshot(observed))
        self.assertEqual(observed["foreman_work"], detail["foreman"])
        rows = list(sheet_rows([row], str(b.WEATHER_CHAT_ID)))
        self.assertTrue(valid_history_row(rows[0]))
        self.assertFalse(valid_history_row(dict(rows[0], foreman_seconds=16201)))
        merged = merge_rows(rows, [observed])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["foreman_seconds"], 12600)
        self.assertEqual(merged[0]["worked"], 43200)

    def test_manual_limits_restart_and_close_in_dm(self):
        b = self.b
        self.at(10)
        self.click("start")
        self.click("manual")
        self.text(self.dm, "10:01")
        self.assertFalse(self.user["shift_started"])
        self.click("start")
        self.click("manual")
        self.text(self.dm, "07:00")
        self.assertEqual(self.user["shift_start_time"].hour, 7)
        self.click("end")
        self.click("manual")
        self.text(self.dm, "09:00")
        self.click("close")
        self.text(self.dm, "Планерка")
        self.text(self.dm, b.SKIP_SHIFT_PHOTO_TEXT)
        self.text(self.dm, b.CLEANUP_YES_TEXT)
        row = self.shifts.appended[0][0]
        self.assertEqual(row[3], "02:00:00")
        self.assertEqual(str(row[13]), str(b.WEATHER_CHAT_ID))
        self.assertEqual(self.reports.appended[0][0][5], str(b.WEATHER_CHAT_ID))
        with patch.object(self.shifts, "get_all_values", return_value=[b.SHIFT_HEADERS, row]):
            self.click("start")
            self.click("manual")
            self.text(self.dm, "08:00")
            self.assertFalse(self.user["shift_started"])

    def test_breaks_and_return_to_regular_shift(self):
        b = self.b
        b.start_shift(self.group)
        self.text(self.group, b.SKIP_SHIFT_GOAL_TEXT)
        uid = self.user["shift_id"]
        self.at(8)
        self.click("start")
        self.click("now")
        self.assertTrue(b.general_work_problem(self.user, "start"))
        self.at(9)
        b.start_break(self.group)
        self.at(9, 30)
        b.stop_break(self.group)
        self.at(10)
        self.click("end")
        self.click("now")
        self.assertEqual(self.user["shift_id"], uid)
        self.assertEqual(b.current_work_capture(self.user), self.regular)
        self.click("start")
        self.click("manual")
        self.text(self.dm, "09:45")
        self.assertFalse(self.user["foreman_started_at"])
        self.clock.return_value = self.at(1) + b.timedelta(days=1)
        b.auto_close_overdue_shift(b.FOREMAN_ID, self.user)
        row = self.shifts.appended[0][0]
        self.assertEqual(row[3], "11:00:00")
        self.assertEqual(row[20:22], [9.5, 1.5])
        self.assertEqual(json.loads(row[22])["foreman_seconds"], 5400)

    def test_direct_duty_splits_and_resumes_break(self):
        b, u = self.b, self.user
        b.FOREMAN_EVENTS_MENU = True
        self.group.message_thread_id = None
        b.activate_shift(self.group, u, self.worker, self.regular, self.at(8), "s", notify=False)
        b.begin_break(u, self.worker, self.at(10))
        start = self.at(10, 10)
        self.text(self.group, "БРИГАДИР+")
        self.assertEqual(u["foreman_started_at"], start)
        self.assertFalse(u["break_active"])
        self.at(10, 11)
        self.text(self.group, "БРИГАДИР+")
        end = self.at(10, 25)
        self.text(self.group, "БРИГАДИР-")
        self.assertEqual(u["break_start_time"], end)
        self.assertIsNone(u["foreman_started_at"])
        self.assertEqual(u["foreman_intervals"], [(start, end)])
        b.finish_break(u, self.worker, self.at(10, 30))
        self.assertEqual(u["total_break"], b.timedelta(minutes=15))
        self.assertEqual(b.net_window_time(u, u["foreman_intervals"]), b.timedelta(minutes=15))
        self.assertEqual(u["shift_id"], "s")

    def test_direct_private_returns_to_work(self):
        b, u = self.b, self.user
        b.activate_shift(self.group, u, self.worker, self.regular, self.at(8), "s", notify=False)
        for code, hour in [("on", 9), ("off", 10)]:
            self.at(hour)
            b.foreman_callback(NS(from_user=self.owner, message=self.dm, id="cb", data="fm:"+code))
        self.assertFalse(u["break_active"])
        self.assertIsNone(u["foreman_started_at"])
        self.assertEqual(len(u["foreman_intervals"]), 1)
        self.assertEqual(u["shift_capture"], self.regular)
