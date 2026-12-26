import io
import os
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from unittest.mock import Mock, patch

import trello_goal_sync as sync


DAY = date(2026, 12, 25)
TODAY = "a" * 24
DONE = "b" * 24
TOMORROW = "f" * 24
BOARD = "c" * 24
CARD = "d" * 24
GOAL = "goal-tag-" + "a" * 32
GOAL_OTHER = "goal-tag-" + "b" * 32
CHAT = "-100123456789"
HEAD = ["goal_id", "дата", "обʼєкт", "захватка", "учасники", "відповідальний", "підпроцес", "статус",
        "shift_id", "participant_ids", "responsible_id"]


def row(key=GOAL, *, day=DAY, project="Well Place", capture="Стіна 5", people="Іван; Марк",
        worker="Іван", plan="Підготувати відкоси", status="Заплановано", ids="31;32"):
    return [key, day.strftime("%d.%m.%Y"), project, capture, people, worker, plan, status, "shift-31", ids, "31"]


def parse(*rows):
    return sync.read_goals([HEAD, *rows], "Well Place", DAY)


def plan(goals, cards=(), *, today=DAY, reports=None):
    return sync.plan_sync(goals, cards, today=today, today_list=TODAY,
                          tomorrow_list=TOMORROW, done_list=DONE, reports=reports)


def stored_card(value, **overrides):
    item = {**value, "id": CARD, "closed": False}
    item.update(overrides)
    return item


class GoalSyncTests(unittest.TestCase):
    def test_one_shared_card_and_no_repeat_when_the_create_response_was_lost(self):
        goals, ambiguous = parse(row(), row())
        self.assertEqual(ambiguous, 0)
        actions, counts = plan(goals)
        self.assertEqual(counts, {"create": 1})
        [(method, path, fields)] = actions
        self.assertEqual((method, path), ("POST", "/cards"))
        self.assertEqual(fields["idList"], TODAY)
        self.assertIn("Іван, Марк", fields["name"])
        self.assertIn("Стіна 5", fields["desc"])
        self.assertIn("Дата: 25.12.2026", fields["desc"])
        self.assertIn("Тип: Групова", fields["desc"])
        self.assertEqual(plan(goals, [stored_card(fields)])[0], [])
        self.assertEqual(plan(goals, [stored_card(fields, closed=True)])[0], [])
        _, counts = plan(goals, [stored_card(fields), stored_card(fields, id="e" * 24)])
        self.assertEqual(counts, {"ambiguous_cards": 1})

    def test_manual_card_is_not_created_again_or_claimed(self):
        goals, _ = parse(row())
        manual = stored_card({"name": " ПІДГОТУВАТИ  відкоси! ", "desc": "Нотатка майстра.", "idList": TODAY})
        actions, counts = plan(goals, [manual])
        self.assertEqual(actions, [])
        self.assertEqual(counts, {"manual_match": 1})
        self.assertEqual(manual["desc"], "Нотатка майстра.")

    def test_partial_stays_and_done_moves_same_card_keeping_human_edits(self):
        original = plan(parse(row())[0])[0][0][2]
        card = stored_card(original, desc=original["desc"] + "\nМої нотатки", name="[Рахуй] Назву уточнили")
        actions, _ = plan(parse(row(status="Частково"))[0], [card])
        [(method, path, fields)] = actions
        self.assertEqual((method, path), ("PUT", f"/cards/{CARD}"))
        self.assertEqual(fields["name"], "[Рахуй · частково] Назву уточнили")
        self.assertIn("Статус: Частково", fields["desc"])
        self.assertNotIn("idList", fields)
        card.update(fields)
        [(_, _, fields)] = plan(parse(row(status="Виконано"))[0], [card])[0]
        self.assertEqual(fields["idList"], DONE)
        self.assertEqual(fields["name"], "[Рахуй] Назву уточнили")
        self.assertTrue(fields["desc"].endswith("Мої нотатки"))
        card.update(fields)
        self.assertEqual(plan(parse(row(status="Виконано"))[0], [card])[0], [])

    def test_no_backfill_and_no_other_project_or_cancelled_card(self):
        yesterday = DAY - timedelta(days=1)
        inactive = [
            row(day=yesterday), row(GOAL_OTHER, project="Чужий об'єкт"),
            row("goal-tag-" + "c" * 32, status="Скасовано"), row("nota-goal"),
        ]
        self.assertFalse(plan(parse(*inactive)[0])[0])
        old_goal = parse(row(day=yesterday, status="Виконано"))[0]
        previous = plan(parse(row())[0])[0][0][2]
        [(_, _, fields)] = plan(old_goal, [stored_card(previous)])[0]
        self.assertEqual(fields["idList"], DONE)
        conflicting, count = parse(row(), row(people="Інший майстер"))
        self.assertEqual((conflicting, count), ([], 1))

    def test_regular_user_moved_card_and_removed_divider_are_not_overwritten(self):
        goals, _ = parse(row())
        original = plan(goals)[0][0][2]
        moved = stored_card(original, idList="e" * 24)
        edited = stored_card(original, desc=original["desc"].split(sync.NOTES)[0])
        for card in (moved, edited):
            self.assertEqual(plan(parse(row(status="Виконано"))[0], [card])[0], [])

    def test_only_goal_fields_are_exported_not_other_columns(self):
        values = [
            HEAD + ["факт", "звіти", "фото", "telegram_user_id", "години"],
            row(people="", worker="Олена", ids="") + [140, "PRIVATE REPORT", "https://t.me/c/1/2", "123456789", "08:00:00"],
        ]
        goals, _ = sync.read_goals(values, "Well Place", DAY)
        [(_, _, fields)] = plan(goals)[0]
        self.assertIn("Тип: Особиста", fields["desc"])
        self.assertIn("Виконавці: Олена", fields["desc"])
        for value in ("PRIVATE REPORT", "https://t.me", "123456789", "08:00:00", "140"):
            self.assertNotIn(value, fields["desc"])

    def test_personal_close_moves_same_card_and_mirrors_only_per_goal_note(self):
        goals, _ = parse(row(people="Іван", ids="31"))
        original = plan(goals)[0][0][2]
        card = stored_card(original)
        import json
        answers = json.dumps([{"goal_id": GOAL, "status": "done", "note": "Поклеїв відкоси https://t.me/c/1/2"}])
        rows = [
            ("another-shift", "25.12.2026", "31", CHAT, "25.12.2026 17:30:00", answers),
            ("shift-31", "25.12.2026", "31", "-100000000", "25.12.2026 17:30:00", answers),
        ]
        self.assertFalse(sync.read_goal_answers(rows, goals, CHAT))
        rows.append(("shift-31", "25.12.2026", "31", CHAT, "25.12.2026 17:00:00", answers))
        statuses = sync.read_goal_answers(rows, goals, CHAT)
        [(method, path, fields)] = plan(goals, [card], reports=statuses)[0]
        self.assertEqual((method, path, fields["idList"]), ("PUT", f"/cards/{CARD}", DONE))
        self.assertIn("Іван: Виконано · Поклеїв відкоси", fields["desc"])
        self.assertNotIn("t.me/", fields["desc"])
        card.update(fields)
        self.assertFalse(plan(goals, [card], reports=statuses)[0])

    def test_team_waits_for_remaining_reports_then_carries_to_tomorrow(self):
        goals, _ = parse(row())
        card = stored_card(plan(goals)[0][0][2])
        reports = {GOAL: {"31": ("done", "Зробив свою ділянку")}}
        [(_, _, fields)] = plan(goals, [card], reports=reports)[0]
        self.assertIn("Іван: Виконано", fields["desc"])
        self.assertNotIn("idList", fields)
        card.update(fields)
        reports[GOAL]["32"] = ("partial", "Друга ділянка в роботі")
        [(_, _, fields)] = plan(goals, [card], reports=reports)[0]
        self.assertEqual(fields["idList"], TOMORROW)
        self.assertIn("Перенесено на: 26.12.2026", fields["desc"])
        self.assertIn("Марк: Частково", fields["desc"])
        card.update(fields)
        [(_, _, fields)] = plan(goals, [card], today=DAY + timedelta(days=1), reports=reports)[0]
        self.assertEqual(fields, {"idList": TODAY})
        card.update(fields)
        self.assertFalse(plan(goals, [card], today=DAY + timedelta(days=1), reports=reports)[0])
        reports[GOAL]["32"] = ("done", "Завершив")
        [(_, _, fields)] = plan(goals, [card], today=DAY + timedelta(days=1), reports=reports)[0]
        self.assertEqual(fields["idList"], DONE)

    def test_missing_report_at_midnight_does_not_mark_done_or_backfill(self):
        goals, _ = parse(row())
        card = stored_card(plan(goals)[0][0][2])
        tomorrow = DAY + timedelta(days=1)
        self.assertFalse(plan(goals, today=tomorrow)[0])
        [(_, _, fields)] = plan(goals, [card], today=tomorrow)[0]
        self.assertNotIn("idList", fields)
        self.assertIn("Перенесено на: 26.12.2026", fields["desc"])
        self.assertNotIn("Статус: Виконано", fields["desc"])

    def test_report_column_join_does_not_shift_over_empty_answers(self):
        values = [
            [list(sync.REPORT_COLUMNS[:3]), ["shift-31", "25.12.2026", "31"], ["shift-32", "25.12.2026", "32"]],
            [list(sync.REPORT_COLUMNS[3:5]), [CHAT, "25.12.2026 17:00:00"], [CHAT, "25.12.2026 17:10:00"]],
            [[sync.REPORT_COLUMNS[5]], [], ["[]"]],
        ]
        self.assertEqual(sync.combine_report_columns(values),
                         [("shift-32", "25.12.2026", "32", CHAT, "25.12.2026 17:10:00", "[]")])


class TrelloRunTests(unittest.TestCase):
    def test_validates_nonpublic_board_both_list_roles_and_full_card_inventory(self):
        api = sync.Trello(Mock(), "k" * 32, "t" * 64)
        board = {"id": BOARD, "closed": False, "prefs": {"permissionLevel": "org"}}
        lists = [{"id": TODAY, "name": "Сьогодні", "closed": False},
                 {"id": TOMORROW, "name": "Завтра", "closed": False},
                 {"id": DONE, "name": "Виконане", "closed": False}]
        with patch.object(api, "request", side_effect=[board, lists, []]) as request:
            self.assertEqual(api.fetch(BOARD, TODAY, TOMORROW, DONE), [])
            self.assertEqual([args[0][0] for args in request.call_args_list], ["GET"] * 3)
            self.assertEqual(request.call_args.args[1], f"/boards/{BOARD}/cards/all")
        with patch.object(api, "request", side_effect=[{**board, "prefs": {"permissionLevel": "public"}}]):
            with self.assertRaisesRegex(sync.SyncError, "non-public"):
                api.fetch(BOARD, TODAY, TOMORROW, DONE)
        with patch.object(api, "request", side_effect=[board, lists]):
            with self.assertRaisesRegex(sync.SyncError, "destinations"):
                api.fetch(BOARD, DONE, TOMORROW, TODAY)
        with patch.object(api, "request", side_effect=[board, lists, [{}] * 1000]):
            with self.assertRaisesRegex(sync.SyncError, "complete"):
                api.fetch(BOARD, TODAY, TOMORROW, DONE)

    def test_secret_does_not_go_in_query_and_redirects_are_not_followed(self):
        session = Mock()
        session.request.return_value.status_code = 302
        api = sync.Trello(session, "k" * 32, "t" * 64)
        with self.assertRaisesRegex(sync.SyncError, "302"):
            api.request("POST", "/cards", fields={"idList": TODAY, "name": "ДЕМО"})
        self.assertEqual(session.request.call_args.args, ("POST", "https://api.trello.com/1/cards"))
        self.assertIsNone(session.request.call_args.kwargs["params"])
        self.assertFalse(session.request.call_args.kwargs["allow_redirects"])

    def test_preview_never_posts_and_enabled_run_applies_only_its_plan(self):
        today = sync.datetime.now(sync.KYIV).date()
        settings = {
            "TRELLO_BOARD_ID": BOARD, "TRELLO_TODAY_LIST_ID": TODAY, "TRELLO_DONE_LIST_ID": DONE,
            "TRELLO_TOMORROW_LIST_ID": TOMORROW, "TRELLO_REPORT_CHAT_ID": CHAT,
            "TRELLO_API_KEY": "k" * 32, "TRELLO_TOKEN": "t" * 64, "TRELLO_SYNC_ENABLED": "0",
        }
        with patch.dict(os.environ, settings, clear=True), patch.object(
            sync, "read_source_values", return_value=([HEAD, row(day=today)], [])
        ), patch.object(sync.Trello, "fetch", return_value=[]), patch.object(
            sync.Trello, "request"
        ) as request, redirect_stdout(io.StringIO()) as output:
            sync.run()
            request.assert_not_called()
            self.assertIn('"mode": "preview"', output.getvalue())
            os.environ["TRELLO_SYNC_ENABLED"] = "1"
            sync.run()
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.args, ("POST", "/cards"))


if __name__ == "__main__":
    unittest.main()
