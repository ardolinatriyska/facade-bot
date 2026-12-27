from copy import deepcopy
from datetime import datetime, timedelta
from unittest import TestCase

from team_menu import TeamMenu, lineups

NOW = datetime(2026,12,23,12,15)
CONTEXT = ("90","-1","4")
WORKERS = [dict(telegram_user_id=str(i),name=n) for i,n in enumerate(
    ["Резуненко","Володимир Сукачов","Кусий","Марк","Корчинський","Майба","Чорний","Корчинський Микола"],1)]
AREAS = [dict(name=n,project="Well Place 2") for n in ("Стіна 4","Стіна 5 (Павла)","Тераса 8-9")]


def shift(uid):
    return dict(shift_started=True,shift_id="s"+uid,shift_start_time=NOW.replace(hour=8),
                shift_capture=AREAS[0],shift_chat_id=-1)


class TeamMenuTests(TestCase):
    def setUp(self):
        self.panel = TeamMenu(CONTEXT,True,WORKERS,[],AREAS,NOW)
        self.users = {k:shift(k) for k in ("1","2","3","4")}
        self.users["3"].update(break_active=True,break_start_time=NOW-timedelta(minutes=15))
        self.users["4"] = {"selected_capture":AREAS[1]}
        self.before = deepcopy(self.users)
        self.last = {"4":NOW.replace(hour=8)}

    def tearDown(self):
        self.assertEqual(self.users,self.before)

    def click(self,*codes):
        for code in codes:
            result = self.panel.handle(CONTEXT,True,NOW,self.users,self.last,callback=self.panel.key+code)
        return result

    def reply(self,text):
        return self.panel.handle(CONTEXT,True,NOW,self.users,self.last,reply=text)

    def test_roster_presets_toggles_and_stale_button(self):
        self.assertEqual(self.panel.groups["Сукачова"],("Сукачов","Кусий"))
        self.assertEqual(self.panel.groups["Корчинського"][-2:],("Чорний","Корчинський молодший"))
        old = self.panel.key+"team0"
        self.click("team0","who1")
        self.assertEqual(self.panel.selected,("Резуненко","Кусий","Романов"))
        with self.assertRaises(ValueError):
            self.panel.handle(CONTEXT,True,NOW,self.users,self.last,callback=old)
        self.click("prev","custom","who2","who1","who1")
        self.assertEqual(self.panel.selected,("Кусий",))
        self.click("cancel")
        self.assertFalse(self.panel.rows())
        with self.assertRaises(ValueError):
            lineups(WORKERS+[dict(name="Марк",telegram_user_id="115")],[],NOW.date().isoformat())

    def test_break_skips_paused_and_absent_and_cannot_repeat(self):
        self.click("team0","pause")
        self.assertIn("2 з 4", self.panel.prompt(NOW,self.users,self.last))
        result = self.click("now")
        self.assertEqual([r[0] for r in result.eligible],["1","2"])
        self.assertEqual([r[0] for r in result.skipped],["Кусий","Романов"])
        with self.assertRaises(ValueError):
            self.click("now")

    def test_retired_team_is_absent_from_current_actions_but_people_remain_selectable(self):
        from team_menu import assignments_on, help_rows
        current = NOW.replace(day=27)
        new = TeamMenu(CONTEXT, True, WORKERS, [], AREAS, current)
        self.assertEqual(tuple(new.groups), ("Резуненка", "Корчинського"))
        self.assertEqual(new.groups["Резуненка"], ("Резуненко", "Сукачов", "Кусий", "Романов"))
        self.assertEqual(new.primary["Сукачов"], "Резуненка")
        self.assertEqual(new.primary["Кусий"], "Резуненка")
        rows = help_rows({"Корчинського"}, AREAS[1], current.date().isoformat())
        self.assertEqual(rows, [[("Допомога · Резуненка", "help0"), ("Вказати час", "later0")]])
        roster, also = assignments_on([("2026-12-28", {"also": {"Сукачов": "Корчинського"}, "moves": {}})],
                                      "2026-12-28")
        self.assertEqual(roster["Сукачов"], "Резуненка")
        self.assertEqual(also["Сукачов"], "Корчинського")

    def test_manual_resume_only_after_pause(self):
        self.click("team2","resume","manual")
        for bad in ("12:60","12:16","7.00"):
            with self.assertRaises(ValueError):
                self.reply(bad)
        self.assertFalse(self.reply("11:58").eligible)
        result = self.reply("12:11")
        self.assertEqual([r[0] for r in result.eligible],["3"])
        self.assertEqual(result.when.minute,11)

    def test_start_no_duplicates_one_optional_goal(self):
        self.click("team0","start","own","text")
        self.assertIsNone(self.reply("Монтаж профілю"))
        self.click("manual")
        self.assertFalse(self.reply("07:00").eligible)
        result = self.reply("09:15")
        self.assertEqual(result.goal,"Монтаж профілю")
        self.assertEqual(result.eligible,(("4",None,AREAS[1]),))

    def test_capture_switch_respects_pauses_and_area(self):
        result = self.click("team0","capture","area1","now")
        self.assertEqual(result.eligible,(("1","s1",AREAS[1]),("2","s2",AREAS[1])))

    def test_close_separate_shift_ids_and_one_time(self):
        result = self.click("team0","end","now")
        self.assertEqual([r[1] for r in result.eligible],["s1","s2","s3"])
        self.assertEqual(result.when,NOW)
        self.assertEqual(result.goal,"")

    def test_shared_goal_never_starts_missing_shift(self):
        self.click("team0","goal")
        result = self.reply("Підготувати основу")
        self.assertEqual(len(result.eligible),3)
        self.assertEqual(result.skipped[0][0],"Романов")

    def test_access_topic_and_expiration(self):
        for context,allowed,now in [(("91","-1","4"),True,NOW), (("90","-1","5"),True,NOW),
                                    (CONTEXT,False,NOW),(CONTEXT,True,NOW+timedelta(minutes=10))]:
            with self.assertRaises((ValueError,PermissionError)):
                self.panel.handle(context,allowed,now,self.users,self.last,callback=self.panel.key+"team0")
        self.assertEqual(self.panel.stage,"team")

    def test_general_work_skips_foreman(self):
        self.users["1"]["foreman_started_at"] = NOW
        self.before = deepcopy(self.users)
        result = self.click("team0","modes","general","now")
        self.assertEqual([r[0] for r in result.eligible],["2"])
