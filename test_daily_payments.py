import unittest
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
from uuid import uuid4

import daily_payments as d
from test_bot_events import load_bot_module


IVAN = {"name": "Корчинський", "telegram_user_id": "31"}
MARK = {"name": "Марк", "telegram_user_id": "44"}
ANDRII = {"name": "Резуненко", "telegram_user_id": "54"}
DAY = d.FIRST_DAY
SERIAL = (DAY - d.EPOCH).days


def fixture():
    top = ["", "Корчинський", "", "", "", "Романов", "", "", "Резуненко", "", ""]
    fields = ["Дата", "Аванс", "Риштування", "Розрахунок Іван", "Баланс",
              "Аванс", "Розрахунок", "Баланс", "Аванс", "Розрахунок Андрій", ""]
    values = [top, fields] + [[] for _ in range(73)]
    values += [["", "", "", "", "", "", "", "", "", "", -200],
               [SERIAL, 500, 800, "", -500, "", "", 0]]
    return values


def plan(rows, values=None, day=DAY, workers=(IVAN, MARK, ANDRII)):
    return d.day_plan(rows, values or rows, workers, day, sheet_id=11, row_count=1000, sep=";")


def updated(plan):
    return {r["updateCells"]["range"]["startColumnIndex"] + 1:
            r["updateCells"]["rows"][0]["values"][0]["userEnteredValue"]
            for r in plan.requests if "updateCells" in r}


class DailyPlanTests(unittest.TestCase):
    def test_same_date_has_a_new_row_and_uses_verified_balances_not_scaffolding(self):
        original = fixture()
        saved = deepcopy(original)
        day = plan(original)
        self.assertEqual((len(original), day.row), (77, 78))
        self.assertEqual(saved, original)
        formulas = updated(day)
        self.assertEqual(formulas[1], {"numberValue": SERIAL})
        self.assertEqual(formulas[5], {"formulaValue": "=ROUND(E77-B78+D78;2)"})
        self.assertNotIn(3, formulas)
        self.assertEqual(formulas[8]["formulaValue"], "=ROUND(H77-F78+G78;2)")
        self.assertEqual(formulas[11]["formulaValue"], "=ROUND(K76-I78+J78;2)")
        self.assertIn('"tg31:*"', formulas[2]["formulaValue"])
        self.assertIn('"Аванс"', formulas[2]["formulaValue"])
        self.assertIn('"Повний розрахунок"', formulas[4]["formulaValue"])

    def test_repeat_view_does_not_create_another_row_and_tomorrow_links_to_today(self):
        rows = fixture()
        changes = updated(plan(rows))
        authored = [changes.get(i, {}).get("formulaValue", changes.get(i, {}).get("numberValue", ""))
                    for i in range(1, 12)]
        rows.append(authored)
        effective = fixture() + [[SERIAL, 100, "", 200, -400, 0, 0, 0, 0, 0, -200]]
        existing = plan(rows, effective)
        self.assertEqual((existing.row, existing.requests), (78, []))
        next_day = plan(rows, effective, DAY + d.timedelta(days=1))
        self.assertEqual(next_day.row, 79)
        self.assertEqual(updated(next_day)[5]["formulaValue"], "=ROUND(E78-B79+D79;2)")

    def test_refuses_to_guess_missing_balance_or_overwrite_manual_amount(self):
        rows = fixture()
        rows[-1][4] = ""
        with self.assertRaisesRegex(ValueError, "стартового балансу"):
            plan(rows)
        rows[-1][4] = 0
        rows.append([SERIAL, 9])
        with self.assertRaisesRegex(ValueError, "уже є інший запис"):
            plan(rows)

    def test_onboarding_adds_three_fresh_columns_and_separate_junior_parameters(self):
        roster = [["", "ПІБ", "роль", "бригада", "active", "примітка", "ставка, грн/год",
                   "початковий баланс, грн", "capture_id", "обрана захватка", "обʼєкт захватки", "Телефон"],
                  ["31", "Корчинський", "Майстер", "", True]]
        draft = dict(name="Новий Майстер", telegram_user_id="888", role="Молодший майстер", share=70, fund=10)
        opts = dict(roster_id=7, roster_cols=26, matrix_id=11, matrix_cols=39, day=DAY, sep=";")
        requests = d.onboarding_requests(roster, fixture(), draft=draft, **opts)
        added_row = next(item["appendCells"]["rows"][0]["values"] for item in requests if "appendCells" in item)
        self.assertEqual(added_row[2]["userEnteredValue"]["stringValue"], "Молодший майстер")
        self.assertEqual(added_row[12]["userEnteredValue"]["numberValue"], .7)
        self.assertEqual(added_row[13]["userEnteredValue"]["numberValue"], .1)
        self.assertEqual(next(r["mergeCells"]["range"] for r in requests if "mergeCells" in r),
                         d.range_at(11, 1, 40, 3))
        self.assertNotIn("insertDimension", [k for r in requests for k in r])
        with self.assertRaisesRegex(ValueError, "уже є"):
            d.onboarding_requests(roster, fixture(), draft=dict(draft, telegram_user_id="31"), **opts)
        with self.assertRaisesRegex(ValueError, "100%"):
            d.onboarding_requests(roster, fixture(), draft=dict(draft, share=95, fund=10), **opts)


class JournalTests(unittest.TestCase):
    def test_lost_acknowledgement_and_retry_do_not_create_a_second_payment(self):
        book, journal, matrix = Mock(), Mock(id=12, col_count=13), Mock()
        matrix.get_all_values.return_value = fixture()
        book.worksheet.side_effect = lambda name: journal if name == "Виплати" else matrix
        journal.row_values.return_value = [*d.JOURNAL_HEADERS, d.KEY_HEADER]
        uid = uuid4()
        key = f"tg31:{uid.hex}"
        journal.col_values.side_effect = [[d.KEY_HEADER], [d.KEY_HEADER, key], [d.KEY_HEADER, key]]
        book.batch_update.side_effect = TimeoutError("response not received")
        row = ["26.12.2026", "Корчинський", 30.5, 0, "=не формула", "Аванс", "", "", "", "", "101", 0]
        with patch.object(d, "get_plan", return_value=plan(fixture())):
            d.register_payment(book, (IVAN,), IVAN, DAY, uid, row)
            d.register_payment(book, (IVAN,), IVAN, DAY, uid, row)
        [call] = book.batch_update.call_args_list
        batch = call.args[0]["requests"]
        stored = batch[-1]["appendCells"]["rows"][0]["values"]
        self.assertEqual(stored[4]["userEnteredValue"], {"stringValue": "=не формула"})
        self.assertEqual(stored[-1]["userEnteredValue"], {"stringValue": key})
        self.assertEqual(batch[-2]["createDeveloperMetadata"]["developerMetadata"]["metadataValue"], key)

    def test_balance_read_creates_day_without_a_payment_and_history_has_day_totals(self):
        book, journal, matrix = Mock(), Mock(id=12, col_count=13), Mock()
        book.worksheet.side_effect = lambda name: journal if name == d.JOURNAL else matrix
        journal.row_values.return_value = [*d.JOURNAL_HEADERS, d.KEY_HEADER]
        matrix.get_all_values.return_value = fixture()
        matrix.row_values.return_value = [SERIAL, 0, "", 0, -500]
        with patch.object(d, "get_plan", return_value=plan(fixture())):
            self.assertEqual(d.ensure_day(book, (IVAN,), IVAN, DAY), (0, 0, -500))
        self.assertFalse(any("appendCells" in r for r in book.batch_update.call_args.args[0]["requests"]))
        matrix.get_all_values.return_value = fixture() + [[SERIAL, 100, "", 200, -400]]
        journal.get_all_values.return_value = [[], [SERIAL, "Корчинський", 100, 0, "", "Аванс"],
                                              [SERIAL, "Корчинський", 200, 0, "", "Повний розрахунок"],
                                              [SERIAL, "Корчинський", 900, 0, "", "Саша дав — Розрахунок"]]
        self.assertEqual(d.history(book, (IVAN, MARK, ANDRII), IVAN, DAY),
                         [(DAY, [("Аванс", 100), ("Розрахунок", 200)], -400)])

    def test_worker_without_block_keeps_journal_only_and_does_not_guess_a_balance(self):
        book, journal, matrix = Mock(), Mock(id=12, col_count=13), Mock()
        book.worksheet.side_effect = lambda name: journal if name == d.JOURNAL else matrix
        journal.row_values.return_value = [*d.JOURNAL_HEADERS, d.KEY_HEADER]
        journal.col_values.return_value = [d.KEY_HEADER]
        matrix.get_all_values.return_value = fixture()
        unlinked = {"name": "Поза блоками", "telegram_user_id": "110"}
        workers = (IVAN, MARK, ANDRII, unlinked)
        row = ["26.12.2026", unlinked["name"], 100, 0, "", "Аванс", "", "", "", "", "101", 0]
        self.assertFalse(d.register_payment(book, workers, unlinked, DAY, uuid4(), row))
        self.assertEqual([next(iter(r)) for r in book.batch_update.call_args.args[0]["requests"]],
                         ["createDeveloperMetadata", "appendCells"])
        with self.assertRaises(d.NoWorkerBlock):
            d.ensure_day(book, workers, unlinked, DAY)


class PaymentMenuTests(unittest.TestCase):
    def setUp(self):
        self.b = load_bot_module()
        self.b.DAILY_PAYMENTS_ENABLED = True

    def test_renamed_button_preserves_sasha_submenu_operation(self):
        b = self.b
        b.CALCULATIONS_CHAT_ID, b.CALCULATIONS_THREAD_ID = "-100123456789", "10"
        msg = NS(chat=NS(id=-100123456789, type="supergroup"), message_thread_id=10,
                 message_id=12, from_user=NS(id=b.FOREMAN_ID, first_name="Іван", last_name="", username=""))
        with patch.object(b, "get_active_objects", return_value=[{"name": "Well Place"}]):
            b.handle_calculations_text(msg, b.CALC_SASHA_GAVE_TEXT)
            b.handle_calculations_text(msg, "Розрахунок")
        self.assertEqual(b.users[str(b.FOREMAN_ID)]["pending_calculation"]["operation_type"], "Саша дав — Розрахунок")

    def test_only_owner_in_private_chat_can_commit_worker(self):
        b = self.b
        msg = NS(chat=NS(id=b.FOREMAN_ID, type="private"), message_id=10,
                 from_user=NS(id=b.FOREMAN_ID, first_name="Андрій", last_name="", username=""))
        with patch.object(b.daily_payments, "add_worker") as save, patch.object(b, "get_sheet"):
            b.start_worker_setup(msg)
            b.handle_worker_setup(msg, "Новий Майстер | 555")
            b.handle_worker_setup(msg, "Молодший майстер")
            b.handle_worker_setup(msg, "95 10")
            self.assertEqual(b.users[str(b.FOREMAN_ID)]["worker_setup"]["stage"], "shares")
            b.handle_worker_setup(msg, "70 10")
            msg.chat = NS(id=b.WEATHER_CHAT_ID, type="supergroup")
            self.assertFalse(b.handle_worker_setup(msg, b.ADD_WORKER_CONFIRM))
            save.assert_not_called()
            msg.chat = NS(id=b.FOREMAN_ID, type="private")
            b.handle_worker_setup(msg, b.ADD_WORKER_CONFIRM)
        save.assert_called_once()
        self.assertEqual(save.call_args.args[1]["fund"], 10)
