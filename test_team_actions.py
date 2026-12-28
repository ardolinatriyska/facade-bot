"""Exercise actual message/callback handlers with in-memory Telegram and Worksheets."""
import json
import os
from types import SimpleNamespace as Obj
from unittest import TestCase
from unittest.mock import Mock, patch

import team_menu
import trello_goal_sync
from team_roster import TEAM_OF, ALSO_IN
from team_roster import reconcile
from work_time_history import sheet_rows
from test_bot_events import FakeSpreadsheet, FakeWorksheet, load_bot_module, press_goal_answer
from test_team_menu import WORKERS


class TeamActions(TestCase):
    def setUp(self):
        b = self.b = load_bot_module()
        self.owner = b.FOREMAN_ID
        b.TEAM_ACTIONS_ENABLED = True
        self.at(8)
        b.SHEET_ID = "local-only"
        b.work_time_feed.enabled = True
        b.work_time_feed.chat_id = str(b.WEATHER_CHAT_ID)
        self.ledger = FakeWorksheet("Зміни", [*b.SHIFT_HEADERS, "P","Q","R","S","T", *b.GENERAL_WORK_SHEET_HEADERS])
        self.goals = FakeWorksheet(b.SHIFT_GOALS_SHEET, b.SHIFT_GOAL_HEADERS)
        self.reports = FakeWorksheet(b.SHIFT_REPORT_SHEET, b.SHIFT_REPORT_HEADERS)
        self.people = FakeWorksheet("Працівники", ["telegram_user_id", "ПІБ", "роль", "бригада", "active",
                                                 "F", "G", "H", "ID", "Захватка", "Об'єкт"], [
            {"telegram_user_id": str(self.owner if i == 1 else i), "ПІБ": w["name"], "active": "TRUE",
             "ID": "A", "Захватка": "Стіна 4", "Об'єкт": "Well Place 2"}
            for i, w in enumerate(WORKERS, 1)
        ])
        areas = FakeWorksheet("Захватки", records=[
            {"active":"TRUE", "назва":name, "обʼєкт":"Well Place 2", "capture_id":i}
            for i, name in (("A", "Стіна 4"), ("B", "Стіна 5"))
        ])
        self.sheet = FakeSpreadsheet([self.ledger, self.goals, self.reports, self.people, areas])
        b.get_sheet = lambda: self.sheet
        roster = patch.object(team_menu, "weekly_changes", return_value=[])
        self.roster = roster.start()
        self.addCleanup(roster.stop)

    def at(self, hour, minute=0):
        b = self.b
        self.time = b.datetime(2026, 12, 23, hour, minute, tzinfo=b.KYIV_TZ)
        b.now_dt = lambda: self.time

    def message(self, text="", uid=None, topic=777):
        return Obj(text=text, message_id=321, message_thread_id=topic,
                   chat=Obj(id=self.b.WEATHER_CHAT_ID, type="supergroup"),
                   from_user=Obj(id=uid or self.owner, first_name="Працівник", last_name="", username=""),
                   reply_to_message=None)

    def open(self):
        self.b.handle_text(self.message(team_menu.BUTTON))
        self.form = self.b.team_forms[self.b.team_context(self.message())]

    def click(self, *codes):
        for code in codes:
            msg = self.message()
            msg.message_id = self.form.prompt_id
            self.last = Obj(id="callback", data=self.form.key+code, message=msg, from_user=msg.from_user)
            self.b.team_callback(self.last)

    def choose(self, *codes):
        self.open()
        self.click("team2", *codes)

    def reply(self, text, mid=None):
        msg = self.message(text)
        msg.reply_to_message = Obj(message_id=mid or self.form.prompt_id, from_user=Obj(id=self.b.BOT_ID))
        self.b.handle_text(msg)

    def plain_goal(self, text, uid=None, topic=777, *, after=True):
        msg = self.message(text, uid, topic)
        msg.message_id = self.form.prompt_id + (1 if after else -1)
        self.b.handle_text(msg)

    def test_two_new_starts_three_goal_recipients_including_foreman(self):
        b = self.b
        self.open()
        self.click("team0", "who1", "who2", "who3")
        self.click("start", "area0", "now")
        owner = b.users[str(self.owner)]
        sid = owner["shift_id"]
        owner.update(foreman_started_at=self.time, foreman_capture=dict(owner["shift_capture"]))
        self.at(9)
        self.open()
        self.click("team0", "who1", "start", "area0", "text")
        self.plain_goal("Монтаж")
        self.click("now")
        self.assertEqual(len(self.goals.records), 1)
        self.assertEqual(len(self.goals.records[0]["participant_ids"].split(";")), 3)
        self.assertEqual(owner["shift_id"], sid)
        self.assertEqual(owner["foreman_started_at"].hour, 8)
        self.assertEqual(len(b.users), 3)
        for uid, u in b.users.items():
            self.assertEqual(len(b.goals_for_active_shift(u, uid)), 1)
        self.at(10)
        self.open()
        self.click("team0", "who1", "start", "area0", "text")
        self.plain_goal("Перевірка")
        self.click("now")
        self.assertEqual(len(self.goals.records), 2)
        self.assertEqual(self.goals.records[0]["participant_ids"], self.goals.records[1]["participant_ids"])

    def test_goal_button_reaches_active_team_including_busy_foreman(self):
        b = self.b
        self.open()
        self.click("team0", "who1", "start", "area0", "now")
        owner = b.users[str(self.owner)]
        owner.update(foreman_started_at=self.time, foreman_capture=dict(owner["shift_capture"]))
        b.users["3"]["pending_event"] = {"kind": "test"}
        self.at(9)
        self.open()
        self.click("team0", "who1")
        b.handle_text(self.message(b.SHIFT_GOAL_TEXT))
        self.plain_goal("Перевірити фасад")
        self.assertEqual(len(self.goals.records), 1)
        self.assertEqual(set(self.goals.records[0]["participant_ids"].split(";")), set(b.users))
        self.assertEqual(len(b.users), 3)
        self.assertEqual(b.users["3"]["pending_event"], {"kind": "test"})
        self.assertEqual(owner["foreman_started_at"].hour, 8)

    def shared_checkout(self):
        self.choose("start", "area0", "text")
        self.plain_goal("Монтаж")
        self.click("now")
        self.at(17)
        self.choose("end", "now")
        return self.b.users["2"]["pending_shift_close"]

    def mark_call(self, pending, status, uid=None, topic=777):
        review = pending["team_review"]
        msg = self.message(uid=uid, topic=topic)
        msg.message_id = review["prompt"]
        data = f"tgmark:{review['token']}:{status}"
        self.assertTrue(any(btn.callback_data == data for _, _, kw in self.b.bot.sent
                            for row in getattr(kw.get("reply_markup"), "button_rows", [])
                            for btn in row))
        call = Obj(id="mark", from_user=msg.from_user, message=msg, data=data)
        self.b.mark_team_goal(call)
        return call

    def test_coordinator_assessment_is_not_a_personal_answer(self):
        b = self.b
        p = self.shared_checkout()
        original = self.goals.get_all_values()
        call = self.mark_call(p, "partial")
        b.mark_team_goal(call)
        for uid in ("2", "3"):
            pending = b.users[uid]["pending_shift_close"]
            self.assertEqual(pending["goal_answers"], {})
            self.assertEqual(pending["shift_end"], self.time)
            self.assertEqual(pending["stage"], "team_wait")
        self.at(18)
        msg = self.message(b.END_SHIFT_TEXT, 2)
        b.handle_text(msg)
        self.assertIn("Оцінка координатора — Частково", b.bot.sent[-1][1])
        press_goal_answer(b, msg, "no")
        for label in (b.SKIP_SHIFT_PHOTO_TEXT, b.CLEANUP_NO_TEXT):
            b.handle_text(self.message(label, 2))
        self.close_worker(3)
        answers = [json.loads(r[b.SHIFT_REPORT_ANSWERS])[0] for r in self.reports.records]
        self.assertEqual([a["status"] for a in answers], ["no", "skipped"])
        self.assertEqual([a["coordinator"]["status"] for a in answers], ["partial"] * 2)
        self.assertTrue(all(a["coordinator"]["by"] == str(self.owner) for a in answers))
        self.assertEqual(original, self.goals.get_all_values())
        self.assertEqual(len(self.ledger.records), 2)
        self.assertTrue(all(r["кінець зміни"].endswith("17:00:00") for r in self.ledger.records))

    def test_team_mark_skip_wrong_actor_topic_and_timeout(self):
        p = self.shared_checkout()
        self.mark_call(p, "done", uid=2)
        self.mark_call(p, "no", topic=778)
        self.at(17, 10)
        self.mark_call(p, "done")
        self.assertNotIn("team_marks", p)
        self.assertEqual(p["goal_answers"], {})

    def test_team_mark_skip_is_neutral(self):
        p = self.shared_checkout()
        self.mark_call(p, "skip")
        for uid in ("2", "3"):
            answer = self.b.completed_goal_answers(self.b.users[uid]["pending_shift_close"])[0]
            self.assertEqual(answer["status"], "skipped")
            self.assertNotIn("coordinator", answer)

    def test_team_mark_does_not_overwrite_started_reports(self):
        p = self.shared_checkout()
        self.b.handle_text(self.message(self.b.END_SHIFT_TEXT, 3))
        self.mark_call(p, "done")
        for uid in ("2", "3"):
            self.assertNotIn("team_marks", self.b.users[uid]["pending_shift_close"])

    def test_team_mark_auto_close_without_answers(self):
        b = self.b
        p = self.shared_checkout()
        self.mark_call(p, "no")
        deadline = self.time.replace(hour=1) + b.timedelta(days=1)
        b.now_dt = lambda: deadline
        for uid in ("2", "3"):
            b.auto_close_overdue_shift(uid, b.users[uid])
        self.assertEqual(len(self.reports.records), 2)
        for row in self.reports.records:
            answer = json.loads(row[b.SHIFT_REPORT_ANSWERS])[0]
            self.assertEqual(answer["coordinator"]["status"], "no")
            self.assertEqual(answer["status"], "skipped")

    def test_verified_coordinator_completion_no_duplicate_quantity(self):
        b = self.b
        self.open()
        self.click("team0", "who1", "start", "area0", "text")
        self.plain_goal("Профіль")
        self.click("now")
        owner = b.users[str(self.owner)]
        goal = b.goals_for_active_shift(owner, self.owner)[0]
        b.save_goal_completion(self.message(), dict(result_goal=goal, shift_id=owner["shift_id"]),
                               finish=True, measure=(8, "м"))
        self.at(17)
        self.open()
        self.click("team0", "who1", "end", "now")
        for uid, user in b.users.items():
            pending = user["pending_shift_close"]
            self.assertNotIn("team_review", pending)
            self.assertEqual(pending["team_marks"][goal["goal_id"]]["source"], "completion")
            if uid != str(self.owner):
                self.assertIsNone(pending["goals"][0]["actual"])
                self.assertFalse(pending["goal_answers"])

    def test_marks_are_scoped_by_goal_id_and_selected_participants(self):
        b = self.b
        self.open()
        self.click("team0", "start", "area0", "text")
        self.plain_goal("Монтаж")
        self.click("now")
        self.choose("goal")
        self.plain_goal("Монтаж")
        self.assertEqual(len(self.goals.records), 2)
        self.at(17)
        self.open()
        self.click("team0", "who3", "end", "now")
        p = b.users["2"]["pending_shift_close"]
        call = self.mark_call(p, "done")
        b.mark_team_goal(call)
        self.mark_call(p, "partial")
        first, second = [g["goal_id"] for g in self.goals.records]
        for uid in ("2", "3", str(self.owner)):
            marks = b.users[uid]["pending_shift_close"]["team_marks"]
            self.assertEqual(marks[first]["status"], "done")
            if uid == str(self.owner):
                self.assertNotIn(second, marks)
            else:
                self.assertEqual(marks[second]["status"], "partial")
        self.assertIsNone(b.users["4"]["pending_shift_close"])

    def test_no_personal_or_ambiguous_goal_in_review(self):
        b = self.b
        p = self.shared_checkout()
        g = p["goals"][0]
        for row in (dict(g, participant_ids={"2"}), dict(g, completion=None), dict(g, actual=8)):
            item = dict(p, goals=[row])
            self.assertIsNone(b.team_goal_review(self.message(), {"2": item}, [row]))
            self.assertNotIn("team_marks", item)
        self.assertIsNone(b.team_goal_review(self.message(), {"2": p}, [g, g]))

    def test_whole_day_keeps_one_shift_per_worker_and_distinct_reports(self):
        b = self.b
        self.choose("start", "area0", "text")
        self.plain_goal("Монтаж 30 м²")
        self.click("now")
        self.assertEqual(len(self.goals.records), 1)
        self.assertEqual(self.goals.records[0]["participant_ids"], "2;3")
        self.assertEqual(self.goals.appended[0][1]["value_input_option"], "RAW")
        self.assertEqual(len(b.work_time_feed.pending), 2)
        self.assertFalse(b.users.get(str(self.owner), {}).get("shift_started"))
        self.at(10)
        self.choose("pause","now")
        self.at(10,40)
        self.choose("resume","manual")
        self.reply("10:30")
        self.at(11)
        self.choose("capture","area1","now")
        self.assertEqual([p["Захватка"] for p in self.people.records[:3]],["Стіна 4","Стіна 5","Стіна 5"])
        self.at(12)
        self.choose("modes","general","now")
        self.at(13)
        self.choose("modes","back","now")
        self.at(17)
        self.choose("end","now")
        self.assertIn("Час завершення зафіксовано", b.bot.edited[-1][0])
        self.assertFalse(self.ledger.records)
        for row in b.work_time_feed.pending.values():
            self.assertEqual(row["pending_end"], self.time.timestamp())
            self.assertIsNone(row["end"])
        self.at(17,45)
        b.handle_text(self.message("Стороння розмова", 2))
        b.handle_text(self.message(b.START_BREAK_TEXT, 2))
        self.assertFalse(b.users["2"]["break_active"])
        self.assertEqual(b.users["2"]["pending_shift_close"]["stage"], "team_wait")
        for uid, result in [(2, "Приклеїв утеплювач"), (3, "Підготував основу")]:
            msg = self.message(b.END_SHIFT_TEXT, uid)
            b.handle_text(msg)
            press_goal_answer(b, msg, "note")
            b.handle_text(self.message(result, uid))
            press_goal_answer(b, msg, "done")
            for text in [b.SKIP_SHIFT_PHOTO_TEXT, b.CLEANUP_YES_TEXT]:
                b.handle_text(self.message(text, uid))
            self.assertFalse(b.users[str(uid)]["shift_started"])
        self.assertEqual([json.loads(r[b.SHIFT_REPORT_ANSWERS])[0]["note"] for r in self.reports.records],
                         ["Приклеїв утеплювач", "Підготував основу"])
        plans, errors = trello_goal_sync.read_goals(self.goals.get_all_values(), "Well Place 2", self.time.date())
        self.assertEqual(errors, 0)
        [plan] = plans
        reports = [tuple(r[key] for key in trello_goal_sync.REPORT_COLUMNS) for r in self.reports.records]
        answers = trello_goal_sync.read_goal_answers(reports, plans, str(b.WEATHER_CHAT_ID))
        card = {
            "id": "team-goal-card", "idList": "today", "name": plan.title,
            "desc": plan.description({}), "closed": False,
        }
        changes, _ = trello_goal_sync.plan_sync(plans, [card], today=self.time.date(), reports=answers,
                                                today_list="today", tomorrow_list="tomorrow", done_list="done")
        [(method, route, fields)] = changes
        self.assertEqual((method, route, fields["idList"]), ("PUT", "/cards/team-goal-card", "done"))
        self.assertIn("Приклеїв утеплювач", fields["desc"])
        self.assertIn("Підготував основу", fields["desc"])
        self.assertNotIn("08:30:00", fields["desc"])
        self.assertEqual(len(self.ledger.records), 2)
        for row in self.ledger.records:
            self.assertEqual(row["кінець зміни"], "23.12.2026 17:00:00")
            self.assertEqual(row["чистий час"], "08:30:00")
            self.assertEqual(row["перерви"], "00:30:00")
            self.assertEqual(row["години на захватці"], 7.5)
            self.assertEqual(row["години загальних робіт"], 1)
            timeline = json.loads(row["інтервали робіт"])
            self.assertEqual([(c[0], c[-1]) for c in timeline["captures"]],
                             [("Стіна 4", 9000), ("Стіна 5", 18000)])
        self.assertEqual(sum(r["години"] for r in self.ledger.records), 17)
        self.assertEqual(sum(r["worked"] for r in b.work_time_feed.pending.values()), 17 * 3600)
        self.assertTrue(all("pending_end" not in row for row in b.work_time_feed.pending.values()))
        self.assertEqual(len(b.read_work_time_details()), 2)
        report = "\n".join(b.daily_shift_report_parts(b.WEATHER_CHAT_ID, self.time.date()))
        self.assertEqual(report.count("Монтаж 30 м²"), 4)  # Per worker: plan plus separate response.
        self.assertEqual(report.count("Приклеїв утеплювач"), 1)

    def test_add_tag_after_team_start_keeps_every_selected_worker(self):
        b = self.b
        self.choose("start", "area0", "text")
        self.reply("Перша ціль")
        self.click("now")
        msg = self.message()
        pending = b.users[str(self.owner)]["pending_goal"]
        msg.message_id = pending["goal_message_id"]
        b.handle_goal_callback(Obj(id="add", data="g:add", from_user=msg.from_user, message=msg))
        b.handle_text(self.message("Підготувати відкоси"))
        self.assertEqual([row["participant_ids"] for row in self.goals.records], ["2;3", "2;3"])
        self.assertEqual(len({row["shift_id"] for row in self.goals.records}), 1)
        for uid in ("2", "3"):
            self.assertEqual([g["subprocess"] for g in b.goals_for_active_shift(b.users[uid], uid)],
                             ["Перша ціль", "Підготувати відкоси"])
        self.assertFalse(b.goals_for_user_date(self.owner, self.time.date()))
        self.assertEqual(len(b.work_time_feed.pending), 2)
        self.assertFalse(self.ledger.records)

    def individual(self, code, uid=7):
        msg = self.message(uid=uid)
        user = self.b.users.get(str(uid), {})
        msg.message_id = (user.get("pending_capture_switch") or {}).get("prompt_id", 33)
        call = Obj(id="x", data=code, message=msg, from_user=msg.from_user)
        if code.startswith("ar:"):
            self.b.assist_return_callback(call)
        else:
            self.b.capture_switch_callback(call)

    def black_shift(self):
        self.sheet.sheets["Захватки"].records.append({
            "назва":"Тераса 8-9", "active":"TRUE","capture_id":"C","обʼєкт":"Well Place 2"})
        self.open()
        self.click("custom","who6","start","area2","now")
        self.at(12)
        self.b.handle_text(self.message("Стіна 4", 7))

    def close_worker(self, uid=7):
        b = self.b
        for text in (b.END_SHIFT_TEXT, b.SKIP_SHIFT_REPORT_TEXT, b.CLEANUP_YES_TEXT):
            b.handle_text(self.message(text, uid))
        rows = list(sheet_rows(self.ledger.get_all_values()[1:], str(b.WEATHER_CHAT_ID)))
        return rows

    def test_one_tap_help_and_return_one_shift_split_between_teams(self):
        self.black_shift()
        b = self.b
        user = b.users["7"]
        shift = user["shift_id"]
        labels = b.bot.sent[-1][2]["reply_markup"].rows
        self.assertIn(["Допомога · Резуненка", "Вказати час"], labels)
        self.assertNotIn(["Допомога · Корчинського", "Вказати час"], labels)
        self.individual("cs:help0")
        self.assertEqual(user["shift_capture"]["name"],"Стіна 4")
        self.assertEqual(b.work_time_feed.pending[shift]["assists"], ["", "Резуненка"])
        back = "ar:" + user["assistance"]["nonce"] + ":now"
        self.at(14)
        self.individual(back, self.owner)
        self.assertTrue(user["assistance"])
        self.individual(back)
        self.individual(back)
        self.assertEqual(user["shift_capture"]["name"],"Тераса 8-9")
        self.assertEqual(shift, user["shift_id"])
        self.assertFalse(self.people.updated)
        self.at(18)
        rows = self.close_worker()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["worked"], 36000)
        self.assertEqual(rows[0]["assists"], ["", "Резуненка", ""])
        self.assertEqual(b.work_time_feed.pending[shift]["assists"],rows[0]["assists"])
        _, result = reconcile(rows + rows)
        self.assertEqual([t["seconds"] for t in result["teams"]],[7200,28800,0])
        self.assertEqual([t["shifts"] for t in result["teams"]],[0,1,0])
        self.assertEqual((result["seconds"], result["assigned"], result["duplicates"]),(36000,36000,1))
        with self.assertRaises(ValueError):
            reconcile([dict(rows[0],assists=["","n/a",""])])
        with self.assertRaises(ValueError):
            reconcile(rows + [dict(rows[0],assists=["","Сукачова",""])])
        # A retroactive transfer to the destination should not move the same hours twice.
        _, moved = reconcile(rows,roster=dict(TEAM_OF, Чорний="Резуненка"))
        self.assertEqual([t["seconds"] for t in moved["teams"]],[36000,0,0])

    def test_manual_help_deducts_break_and_general_work(self):
        self.black_shift()
        b = self.b
        self.individual("cs:later0")
        b.handle_text(self.message("11:30",7))
        self.assertTrue(b.users["7"]["assistance"])
        b.handle_text(self.message(b.START_BREAK_TEXT,7))
        self.at(12,30)
        b.handle_text(self.message(b.STOP_BREAK_TEXT,7))
        b.change_general_work(b.users["7"],"start",self.time)
        self.at(13)
        b.change_general_work(b.users["7"],"end",self.time)
        self.at(15)
        self.individual("ar:" + b.users["7"]["assistance"]["nonce"] + ":manual")
        b.handle_text(self.message("14:30",7))
        self.at(18)
        rows = self.close_worker()
        _, result = reconcile(rows)
        self.assertEqual([t["seconds"] for t in result["teams"]],[7200,27000,0])
        self.assertEqual(result["seconds"],34200)

    def test_group_help_returns_to_each_original_capture(self):
        self.black_shift()
        self.individual("cs:cancel")
        self.open()
        self.click("team2","start","area1","now")
        self.at(13)
        self.open()
        self.click("custom","who6","who2","capture","area0","later0")
        self.reply("12:30")
        self.at(14)
        self.open()
        self.click("custom","who6","who2","return","now")
        self.assertEqual(self.b.users["7"]["shift_capture"]["name"],"Тераса 8-9")
        self.assertEqual(self.b.users["3"]["shift_capture"]["name"],"Стіна 5")
        self.assertFalse(self.b.users["2"]["assistance"])
        self.at(15)
        self.close_worker(3)
        _, result = reconcile(self.close_worker(7))
        self.assertEqual([t["seconds"] for t in result["teams"]],[10800,19800,5400])

    def test_group_help_unfinished_at_close_and_ordinary_transition(self):
        self.choose("start","area1","now")
        self.at(9)
        self.choose("capture","area0","help0")
        self.at(10)
        self.close_worker(3)
        self.b.handle_text(self.message("Стіна 5",2))
        self.individual("cs:now",2)
        self.at(11)
        _, result = reconcile(self.close_worker(2))
        self.assertEqual([t["seconds"] for t in result["teams"]],[7200,0,10800])
        self.assertIsNone(self.b.users["3"]["assistance"])
        self.assertEqual(self.b.users["3"]["assist_by_span"], {})

    def test_roster_offline_rejects_help_but_keeps_normal_switch(self):
        self.black_shift()
        self.roster.side_effect = RuntimeError("offline")
        self.individual("cs:help0")
        self.assertFalse(self.b.users["7"]["assistance"])
        self.b.handle_text(self.message("Стіна 4",7))
        self.individual("cs:now")
        self.at(14)
        _, result = reconcile(self.close_worker())
        self.assertEqual([t["seconds"] for t in result["teams"]],[0,21600,0])

    def test_cancel_one_close_does_not_cancel_the_other_or_save_any_hours(self):
        b = self.b
        self.choose("start","own","now")
        self.at(16)
        self.choose("end","manual")
        self.reply("15:45")
        b.show_status(self.message(b.STATUS_TEXT, 2, 1))
        self.assertIn("очікується звіт · кінець о 15:45", b.bot.sent[-1][1])
        b.handle_text(self.message(b.END_SHIFT_TEXT, 2, 556))
        b.handle_text(self.message(b.CANCEL_SHIFT_CLOSE_TEXT, 2, 556))
        self.assertIsNone(b.users["2"]["pending_shift_close"])
        self.assertEqual(b.users["3"]["pending_shift_close"]["stage"], "team_wait")
        records = {r["worker_id"]:r for r in b.work_time_feed.pending.values()}
        self.assertNotIn("pending_end",records["2"])
        self.assertIn("pending_end",records["3"])
        self.assertFalse(self.ledger.records)

    def test_automatic_team_checkout_waits_until_one_and_keeps_frozen_end(self):
        b = self.b
        self.choose("start", "area0", "now")
        self.at(19)
        self.choose("pause", "now")
        self.at(20, 21)
        self.choose("end", "now")
        frozen = self.time
        deadline = frozen.replace(hour=1, minute=0) + b.timedelta(days=1)
        for instant in (deadline - b.timedelta(seconds=1), deadline, deadline + b.timedelta(minutes=1)):
            b.now_dt = lambda: instant
            for uid in ("2", "3"):
                b.auto_close_overdue_shift(uid, b.users[uid])
            if instant < deadline:
                self.assertFalse(self.ledger.records)
                self.assertTrue(all(u["shift_started"] for u in b.users.values()))
        self.assertFalse(any(u["shift_started"] for u in b.users.values()))
        self.assertEqual(len(self.ledger.records), 2)
        for row in self.ledger.records:
            self.assertEqual(row["кінець зміни"], b.format_datetime(frozen))
            self.assertEqual(row["перерви"], "01:21:00")
            self.assertEqual(row["чистий час"], "11:00:00")

    def test_delegate_closing_one_worker_and_partial_capture_failure(self):
        b = self.b
        self.choose("start","area0","now")
        self.at(12)
        b.users["4"] = dict(pending_shift_close={"shift_id":b.users["2"]["shift_id"]})
        self.choose("pause","now")
        self.assertFalse(b.users["2"]["break_active"])
        self.assertTrue(b.users["3"]["break_active"])
        b.users.pop("4")
        self.at(13)
        self.choose("resume","now")
        original = b.persist_selected_capture

        def persist(uid, area):
            if uid == "3":
                raise ValueError("offline")
            return original(uid, area)

        with patch.object(b,"persist_selected_capture",persist):
            self.choose("capture","area1","now")
        self.assertIn("Кусий: перехід не виконано", b.bot.edited[-1][0])
        self.assertEqual(b.users["2"]["shift_capture"]["name"], "Стіна 5")
        self.assertEqual(b.users["3"]["shift_capture"]["name"], "Стіна 4")
        self.assertFalse(self.ledger.records)

    def test_owner_only_and_other_keyboards_unchanged(self):
        b = self.b
        for uid, topic, expected in [(self.owner, 777, True), (2,777,False), (self.owner,1,False),
                                     (self.owner,82,False), (self.owner,359,False)]:
            b.send_with_keyboard(self.message("Тест",uid,topic), "Відповідь")
            markup = b.bot.sent[-1][2]["reply_markup"]
            self.assertEqual(any(team_menu.BUTTON in row for row in markup.rows), expected)
            if expected:
                self.assertTrue(markup.selective)
        b.handle_text(self.message(team_menu.BUTTON, 2))
        self.assertFalse(b.team_forms)
        b.TEAM_ACTIONS_ENABLED = False
        b.send_with_keyboard(self.message("Тест"), "Відповідь")
        self.assertIn(b.STATUS_TEXT, b.bot.sent[-1][2]["reply_markup"].rows[2])
        self.assertFalse(self.roster.called)

    def test_wrong_sender_topic_prompt_expired_and_duplicate(self):
        b = self.b
        self.choose("start","own")
        key = self.form.key + "now"
        for uid,topic,mid in [(2,777,self.form.prompt_id), (self.owner,778,self.form.prompt_id),
                              (self.owner,777,self.form.prompt_id + 1)]:
            msg = self.message("", uid, topic)
            msg.message_id = mid
            b.team_callback(Obj(id="x", data=key, message=msg, from_user=msg.from_user))
        self.assertFalse(b.users)
        self.at(8,10)
        self.click("now")
        self.assertFalse(b.users)
        self.choose("start","own","now")
        self.at(9)
        self.choose("pause","now")
        self.at(10)
        self.choose("resume","now")
        b.team_callback(self.last)
        self.assertEqual(b.users["2"]["total_break"], b.timedelta(hours=1))
        self.assertEqual(len(b.users["2"]["dashboard_breaks"]),1)

    def test_overlap_and_inactive_profiles_are_not_started(self):
        self.at(11)
        self.ledger.records.append({"дата":"23.12.2026","telegram_user_id":"2","кінець зміни":"23.12.2026 10:20:00"})
        self.people.records[2]["active"] = "FALSE"
        self.choose("start","area1","manual")
        self.reply("10:15")
        self.assertFalse(self.b.users)
        self.reply("10:45")
        self.assertEqual(set(self.b.users), {"2"})
        self.assertEqual(self.b.users["2"]["shift_start_time"].minute, 45)
        self.assertEqual(len(self.ledger.records),1)

    def test_another_shift_or_changed_roster_invalidates_form(self):
        b = self.b
        self.choose("start","area0","now")
        self.choose("pause")
        b.users["2"]["shift_id"] = "replacement"
        self.click("now")
        self.assertFalse(b.users["2"]["break_active"] or b.users["3"]["break_active"])
        self.choose("pause")
        self.roster.return_value = [("2026-12-21", {"moves":{}, "also":{"Сукачов":None}})]
        self.click("now")
        self.assertFalse(b.users["3"]["break_active"])
        self.choose("pause")
        self.people.records[2]["telegram_user_id"] = "33"
        self.click("now")
        self.assertFalse(b.users["2"]["break_active"])

    def test_author_plain_goal_in_current_topic_is_saved_once_and_keeps_other_shifts(self):
        b = self.b
        self.choose("start","area0","now")
        self.choose("goal")
        last = b.bot.sent[-1]
        self.assertIn("<b>Напишіть спільну ціль", last[1])
        self.assertEqual(last[2]["parse_mode"], "HTML")
        self.reply("Не моя відповідь", 234)
        self.plain_goal("Пише інший учасник", uid=2)
        self.plain_goal("Текст в іншій гілці", topic=778)
        self.plain_goal("Повідомлення раніше за запит", after=False)
        self.assertFalse(self.goals.records)
        self.plain_goal("=1+2")
        self.plain_goal("=1+2")
        self.assertEqual(len(self.goals.records),1)
        self.assertEqual(self.goals.records[0]["підпроцес"],"=1+2")
        self.assertEqual(self.goals.records[0]["participant_ids"],"2;3")
        self.assertEqual(self.goals.records[0]["shift_id"],b.users["2"]["shift_id"])

    def test_plain_goal_expires_or_is_cancelled_by_a_regular_menu_button(self):
        b = self.b
        self.choose("start", "area0", "now")
        self.choose("goal")
        self.at(8, 11)
        self.plain_goal("Запізнілий текст")
        self.assertFalse(self.goals.records)
        self.choose("goal")
        self.plain_goal(b.STATUS_TEXT)
        self.assertFalse(self.goals.records)
        self.assertNotIn(b.team_context(self.message()), b.team_forms)

    def test_manual_time_still_requires_a_direct_reply(self):
        b = self.b
        self.choose("start", "area0", "now")
        self.at(10)
        self.choose("pause", "manual")
        self.plain_goal("09:55")
        self.assertFalse(b.users["2"]["break_active"])
        self.reply("09:55")
        self.assertTrue(b.users["2"]["break_active"])

    def test_lower_break_buttons_use_the_selected_team_and_one_time(self):
        b = self.b
        self.open()
        self.click("team0", "start", "area0", "now")
        original_shifts = {uid: u["shift_id"] for uid, u in b.users.items()}
        selected = {str(self.owner), "2", "4"}

        self.at(10)
        self.open()
        self.click("team0", "who2")  # Кусий is on shift but not selected.
        press = self.message(b.START_BREAK_TEXT)
        press.reply_to_message = Obj(message_id=100, from_user=Obj(id=b.BOT_ID))
        b.handle_text(press)
        self.assertFalse(any(u["break_active"] for u in b.users.values()))
        self.assertEqual((self.form.stage, self.form.action), ("time", "pause"))
        self.assertIn("3 з 3", b.bot.edited[-1][0])
        b.handle_text(press)  # The lower button cannot start a second, personal action.
        self.assertFalse(any(u["break_active"] for u in b.users.values()))
        self.click("now")
        self.assertEqual({uid for uid, u in b.users.items() if u["break_active"]}, selected)
        self.assertEqual({b.users[uid]["break_start_time"] for uid in selected}, {self.time})
        records = {row["worker_id"]: row for row in b.work_time_feed.pending.values()}
        self.assertEqual({uid for uid, row in records.items() if row["open_break"]}, selected)

        self.at(10, 40)
        self.open()
        self.click("team0", "who2")
        b.handle_text(self.message(b.STOP_BREAK_TEXT))
        self.assertEqual((self.form.stage, self.form.action), ("time", "resume"))
        self.click("manual")
        b.handle_text(self.message(b.STOP_BREAK_TEXT))
        self.assertTrue(all(b.users[uid]["break_active"] for uid in selected))
        self.reply("10:30")
        self.assertFalse(any(u["break_active"] for u in b.users.values()))
        for uid in selected:
            self.assertEqual(b.users[uid]["total_break"], b.timedelta(minutes=30))
            self.assertEqual(len(b.users[uid]["dashboard_breaks"]), 1)
        self.assertEqual(b.users["3"]["total_break"], b.timedelta())
        self.assertEqual({uid: u["shift_id"] for uid, u in b.users.items()}, original_shifts)
        self.assertFalse(self.ledger.records)

    def test_lower_break_button_never_falls_through_from_an_expired_or_empty_team(self):
        b = self.b
        self.open()
        self.click("team0", "start", "area0", "now")
        owner = b.users[str(self.owner)]
        self.open()
        self.click("custom")
        b.handle_text(self.message(b.START_BREAK_TEXT))
        self.assertFalse(owner["break_active"])
        self.assertEqual(self.form.stage, "people")
        self.click("who1")
        self.at(8, 10)
        b.handle_text(self.message(b.START_BREAK_TEXT))
        self.assertFalse(any(u["break_active"] for u in b.users.values()))
        self.assertEqual(self.form.stage, "done")
        self.assertFalse(b.team_forms)

    def test_lower_break_button_stays_personal_for_other_people_and_topics(self):
        b = self.b
        self.open()
        self.click("team0", "start", "area0", "now")
        self.open()
        self.click("team0")
        self.at(9)
        b.handle_text(self.message(b.START_BREAK_TEXT, uid=2))
        b.handle_text(self.message(b.START_BREAK_TEXT, topic=778))
        self.assertEqual({uid for uid, u in b.users.items() if u["break_active"]}, {str(self.owner), "2"})
        self.assertEqual(self.form.stage, "people")

    def test_intersecting_lineups_do_not_repeat_starts_or_breaks(self):
        b = self.b
        self.choose("start","area0","now")
        first = b.users["2"]["shift_id"]
        self.open()
        self.click("team0","start","area0","now")
        self.assertEqual(b.users["2"]["shift_id"],first)
        self.assertEqual(len(b.work_time_feed.pending),4)
        self.at(12)
        self.choose("pause","now")
        self.open()
        self.click("team0","pause","now")
        self.assertTrue(all(u["break_active"] for u in b.users.values()))
        self.assertEqual(b.bot.edited[-1][0].count("на перерві"), 2)

    def test_lower_shift_goal_and_capture_buttons_keep_the_same_selected_people(self):
        b = self.b
        self.choose()
        b.handle_text(self.message(b.START_SHIFT_TEXT))
        self.assertEqual((self.form.stage, self.form.action), ("area", "start"))
        self.click("area0", "now")
        self.assertEqual(set(b.users), {"2", "3"})
        ids = {u["shift_id"] for u in b.users.values()}
        self.assertEqual(len(ids), 2)

        self.choose()
        b.handle_text(self.message(b.SHIFT_GOAL_TEXT))
        self.assertEqual(self.form.stage, "text")
        self.plain_goal("Підготувати відкоси")
        self.assertEqual(len(self.goals.records), 1)
        self.assertEqual(self.goals.records[0]["participant_ids"], "2;3")

        self.at(12)
        self.choose()
        b.handle_text(self.message(b.SELECT_CAPTURE_TEXT))
        self.assertEqual((self.form.stage, self.form.action), ("area", "capture"))
        self.click("area1", "now")
        self.assertEqual({u["shift_capture"]["name"] for uid, u in b.users.items() if uid in {"2", "3"}}, {"Стіна 5"})

        self.at(16)
        self.choose()
        b.handle_text(self.message(b.END_SHIFT_TEXT))
        self.assertEqual((self.form.stage, self.form.action), ("time", "end"))
        self.click("now")
        b.team_callback(self.last)
        for uid in (2, 3):
            user = b.users[str(uid)]
            self.assertEqual(user["pending_shift_close"]["shift_end"], self.time)
            self.assertEqual(len(user["pending_shift_close"]["goals"]), 1)
            self.close_worker(uid)
        self.assertEqual(len(self.ledger.records), 2)
        self.assertEqual(sum(row["години"] for row in self.ledger.records), 16)
        self.assertEqual(set(b.work_time_feed.pending), ids)

    def test_saved_goal_review_does_not_block_selected_author_or_duplicate_the_goal(self):
        b = self.b
        self.open()
        self.click("team0", "start", "area0", "text")
        self.plain_goal("Підготувати площину")
        self.click("now")
        self.assertEqual(b.users[str(self.owner)]["pending_goal"]["stage"], "review")
        self.at(8, 15)
        self.open()
        self.click("team0", "pause", "now")
        self.assertTrue(all(u["break_active"] for u in b.users.values()))
        self.assertEqual(len(self.goals.records), 1)
        self.assertFalse(self.ledger.records)

    def test_team_break_and_checkout_include_foreman_without_counting_the_pause_as_work(self):
        b = self.b
        self.sheet.sheets["Захватки"].records.append({
            "назва": b.GENERAL_WORK_NAME, "active": "TRUE", "capture_id": b.GENERAL_WORK_CAPTURE_ID,
            "обʼєкт": "Well Place 2",
        })
        self.open()
        self.click("team0", "start", "area0", "now")
        self.at(9)
        owner = b.users[str(self.owner)]
        b.foreman_time(self.message(), owner, "start", self.time)
        self.assertEqual(owner["foreman_started_at"], self.time)
        self.at(10)
        self.open()
        self.click("team0", "pause", "now")
        self.assertTrue(all(u["break_active"] for u in b.users.values()))
        self.at(10, 30)
        self.open()
        self.click("team0", "resume", "now")
        self.assertFalse(any(u["break_active"] for u in b.users.values()))
        self.at(12)
        self.open()
        self.click("team0", "end", "now")
        for uid in (self.owner, 2, 3, 4):
            self.assertEqual(b.users[str(uid)]["pending_shift_close"]["shift_end"], self.time)
            self.close_worker(uid)
        self.assertEqual(len(self.ledger.records), 4)
        self.assertEqual(sum(row["години"] for row in self.ledger.records), 14)
        foreman = self.ledger.records[0]
        self.assertEqual(foreman["перерви"], "00:30:00")
        self.assertEqual(json.loads(foreman["інтервали робіт"])["foreman_seconds"], 9000)

    def test_retry_after_lost_team_checkout_response_does_not_append_hours_twice(self):
        b = self.b
        self.choose("start", "area0", "now")
        self.at(16)
        self.choose("end", "now")
        append = self.ledger.append_row

        def append_then_disconnect(*args, **kwargs):
            append(*args, **kwargs)
            raise TimeoutError("response lost after write")

        with patch.object(self.ledger, "append_row", side_effect=append_then_disconnect):
            self.close_worker(2)
        self.assertEqual(len(self.ledger.records), 1)
        self.assertTrue(b.users["2"]["shift_started"])
        b.handle_text(self.message(b.CLEANUP_YES_TEXT, 2))
        self.close_worker(3)
        self.assertEqual(len(self.ledger.records), 2)
        self.assertEqual(sum(row["години"] for row in self.ledger.records), 16)
        self.assertEqual(len(self.reports.records), 2)
        self.assertFalse(any(u["shift_started"] for u in b.users.values()))

    def test_existing_conflicting_checkout_is_not_overwritten_or_counted_twice(self):
        b = self.b
        self.choose("start", "area0", "now")
        self.at(16)
        self.choose("end", "now")
        prior = {"початок зміни": b.format_datetime(b.users["2"]["shift_start_time"]),
                 "кінець зміни": b.format_datetime(self.time - b.timedelta(minutes=10)),
                 "telegram_user_id": "2", "telegram_chat_id": str(b.WEATHER_CHAT_ID), "години": 7.83}
        self.ledger.records.append(dict(prior))
        self.close_worker(2)
        self.assertEqual(self.ledger.records, [prior])
        self.assertTrue(b.users["2"]["shift_started"])
        self.assertTrue(b.users["3"]["shift_started"])
        self.assertIn("години не записано повторно", b.bot.sent[-1][1])

    def test_start_on_own_capture_skips_only_the_worker_with_inactive_capture(self):
        b = self.b
        self.people.records[1].update(ID="Z", **{"Захватка": "Неактивна"})
        self.choose("start", "own", "now")
        self.assertIn("Сукачов: захватка недоступна", b.bot.edited[-1][0])
        self.assertNotIn("2", b.users)
        self.assertTrue(b.users["3"]["shift_started"])

    def test_goal_failure_does_not_open_and_roster_failure_does_not_fall_back(self):
        self.goals.append_row = Mock(side_effect=RuntimeError("offline"))
        self.choose("start","area1","text")
        self.reply("Монтаж")
        self.click("now")
        self.assertFalse(any(u["shift_started"] for u in self.b.users.values()))
        self.roster.side_effect = RuntimeError("offline")
        self.b.handle_text(self.message(team_menu.BUTTON))
        self.assertFalse(self.b.team_forms)
        self.assertFalse(self.ledger.records)

    def test_old_team_answer_is_not_a_personal_report(self):
        b = self.b
        self.open()
        self.click("team0","start","area0","now")
        self.at(16)
        self.open()
        self.click("team0","end","manual")
        old = self.form.prompt_id
        self.reply("15:30")
        b.handle_text(self.message(b.END_SHIFT_TEXT))
        pending = b.users[str(self.owner)]["pending_shift_close"]
        self.assertEqual(pending["stage"], "report")
        msg = self.message("15:40")
        msg.reply_to_message = Obj(message_id=old, from_user=Obj(id=b.BOT_ID), text="За команду · Кінець зміни")
        b.handle_text(msg)
        self.assertEqual(pending["stage"], "report")
        self.assertFalse(pending["report"])
        self.assertFalse(self.ledger.records)


class DashboardRoster(TestCase):
    @patch.dict(os.environ, WORK_TIME_ROSTER_URL="https://test.invalid", WORK_TIME_ROSTER_KEY="z"*32)
    @patch("team_menu.requests.get")
    def test_readonly_dashboard_snapshot_honors_secondary_removal_and_monday(self, get):
        from datetime import date
        get.return_value.status_code = 200
        get.return_value.json.return_value = dict(monday="2026-12-21", roster=TEAM_OF, also={"Кусий":ALSO_IN["Кусий"]})
        groups,_ = team_menu.lineups(WORKERS, team_menu.weekly_changes(date(2026,12,23)), "2026-12-23")
        self.assertNotIn("Сукачов", groups["Резуненка"])
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        get.return_value.json.return_value["monday"] = "2026-12-14"
        with self.assertRaises(ValueError):
            team_menu.weekly_changes(date(2026,12,23))
