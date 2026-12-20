import os
import json
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from work_time_feed import WorkTimeFeed
from work_time_history import KYIV, sheet_rows

try:
    from work_time_dashboard import COOKIE, VIEW_COOKIE, VIEW_SECONDS, create_app, period_bounds
except ModuleNotFoundError as error:
    if error.name != "flask":
        raise
    create_app = None


@unittest.skipIf(create_app is None, "Install requirements-dashboard.txt to test the web service")
class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "dashboard.db"
        self.key = "test_" * 8
        env = patch.dict(os.environ, {"WORK_TIME_INGEST_KEY": self.key, "WORK_TIME_MANAGER_IDS": "123",
                                      "WORK_TIME_SHARE_TOKEN": "", "WORK_TIME_PERSON_ALIASES": ""})
        env.start()
        self.addCleanup(env.stop)
        self.app = create_app(db_path=self.path)
        self.client = self.app.test_client()
        self.auth = {"Authorization": f"Bearer {self.key}"}
        self.base = "https://example.test"

    def log_in(self):
        code = self.client.post("/internal/login", json={"user_id": "123"}, headers=self.auth).json["code"]
        response = self.client.post("/login", base_url=self.base, json={"code": code})
        self.assertEqual(response.status_code, 200)
        return code, response.headers["Set-Cookie"]

    def test_private_one_time_login_and_role_revocation(self):
        self.assertEqual(self.client.get("/api/shifts").status_code, 401)
        self.assertEqual(self.client.post("/internal/login", json={"user_id": "123"}).status_code, 401)
        self.assertEqual(self.client.post("/internal/login", json={"user_id": "456"}, headers=self.auth).status_code, 403)
        code, cookie = self.log_in()
        self.assertIn(COOKIE, cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Secure", cookie)
        self.assertEqual(self.client.post("/login", base_url=self.base, json={"code": code}).status_code, 401)
        self.assertEqual(self.client.get("/api/shifts", base_url=self.base).status_code, 200)
        with patch.dict(os.environ, {"WORK_TIME_MANAGER_IDS": ""}):
            self.assertEqual(self.client.get("/api/shifts", base_url=self.base).status_code, 401)
        self.client.post("/logout", base_url=self.base)
        self.assertEqual(self.client.get("/api/shifts", base_url=self.base).status_code, 401)

    def test_share_link_is_reusable_read_only_and_revocable(self):
        share = "k" * 43
        with patch.dict(os.environ, {"WORK_TIME_SHARE_TOKEN": share}):
            app = create_app(db_path=self.path)
        cookie = None
        for client in (app.test_client(), app.test_client()):
            self.assertEqual(client.get("/api/shifts", base_url=self.base).status_code, 401)
            self.assertEqual(client.post("/share-login", base_url=self.base, json={"code": "a" * 43}).status_code, 401)
            self.assertEqual(client.post("/share-login", base_url=self.base, json={"code": share}).status_code, 200)
            self.assertEqual(client.get("/api/shifts?view=yesterday", base_url=self.base).status_code, 200)
            self.assertEqual(client.post("/internal/shifts", base_url=self.base, json={"shifts": []}).status_code, 401)
            cookie = client.get_cookie(COOKIE, domain="example.test").value
        self.client.set_cookie(COOKIE, cookie, domain="example.test")
        self.assertEqual(self.client.get("/api/shifts", base_url=self.base).status_code, 401)
        self.assertEqual(self.client.post("/share-login", base_url=self.base, json={"code": share}).status_code, 401)

    def test_saved_chart_survives_restart_and_downgrades_after_manager_expiry(self):
        with patch.dict(os.environ, {"WORK_TIME_SHARE_TOKEN": "w" * 43}):
            self.app = create_app(db_path=self.path)
            self.client = self.app.test_client()
            self.log_in()
            first = self.client.get("/api/shifts", base_url=self.base)
            self.assertTrue(first.json["can_view_goals"])
            self.assertIn("HttpOnly", first.headers["Set-Cookie"])
            self.assertIn("Secure", first.headers["Set-Cookie"])
            self.assertIn(f"Max-Age={VIEW_SECONDS}", first.headers["Set-Cookie"])
            client = create_app(db_path=self.path).test_client()
            for name in (COOKIE, VIEW_COOKIE):
                client.set_cookie(name, self.client.get_cookie(name, domain="example.test").value, domain="example.test")
            with patch("work_time_dashboard.time.time", return_value=time.time()+9*3600):
                data = client.get("/api/shifts?goals=1", base_url=self.base)
                self.assertEqual(data.status_code, 200)
                self.assertFalse(data.json["can_view_goals"])
                self.assertNotIn("Set-Cookie", data.headers)
                self.assertEqual(client.post("/internal/shifts", base_url=self.base, json={"shifts":[]}).status_code, 401)

    def test_saved_view_renews_and_can_be_revoked(self):
        share = "k" * 43
        with patch.dict(os.environ, {"WORK_TIME_SHARE_TOKEN": share}):
            client = create_app(db_path=self.path).test_client()
        client.post("/share-login", base_url=self.base, json={"code": share})
        client.get("/api/shifts", base_url=self.base)
        saved = client.get_cookie(VIEW_COOKIE, domain="example.test").value
        client.delete_cookie(COOKIE, domain="example.test")
        now = time.time()
        with patch("work_time_dashboard.time.time", return_value=now+VIEW_SECONDS-3600):
            renewed = client.get("/api/shifts", base_url=self.base)
            self.assertEqual(renewed.status_code, 200)
            self.assertIn(VIEW_COOKIE, renewed.headers["Set-Cookie"])
        with patch("work_time_dashboard.time.time", return_value=now+VIEW_SECONDS+3600):
            self.assertEqual(client.get("/api/shifts", base_url=self.base).status_code, 200)
        with patch.dict(os.environ, {"WORK_TIME_SHARE_TOKEN": "n" * 43}):
            rotated = create_app(db_path=self.path).test_client()
            rotated.set_cookie(VIEW_COOKIE, saved, domain="example.test")
            self.assertEqual(rotated.get("/api/shifts", base_url=self.base).status_code, 401)
        client.post("/logout", base_url=self.base)
        self.assertIsNone(client.get_cookie(VIEW_COOKIE, domain="example.test"))
        client.set_cookie(VIEW_COOKIE, saved, domain="example.test")
        self.assertEqual(client.get("/api/shifts", base_url=self.base).status_code, 401)

    def test_goals_and_photos_are_manager_only_and_do_not_change_hours(self):
        share = "k" * 43
        with patch.dict(os.environ, {"WORK_TIME_SHARE_TOKEN": share}):
            self.app = create_app(db_path=self.path)
        self.client = self.app.test_client()
        self.log_in()
        yesterday = datetime.now(KYIV).date() - timedelta(days=1)
        start = datetime(yesterday.year, yesterday.month, yesterday.day, 8, tzinfo=KYIV).timestamp()
        row = dict(day=yesterday.isoformat(), worker_id="123", name="Майстер", capture="АТБ 1",
                   start=start, end=start+2400, worked=2160, break_seconds=300, role="master")
        self.client.post("/internal/history", json={"rows": [row]}, headers=self.auth)
        item = dict(id="shift-closed", worker_id="123", capture="АТБ 1", end=row["end"], report="Private report",
                    goals=[dict(title="Private goal", unit="м²", plan=120, actual=0, percentage=0)],
                    photos=["https://t.me/c/123456/78"])
        self.assertEqual(self.client.post("/internal/details", json={"rows": [item]}).status_code, 401)
        self.assertEqual(self.client.post("/internal/details", json={"rows": [dict(item, photos=["javascript:alert(1)"])]},
                                          headers=self.auth).status_code, 400)
        self.assertEqual(self.client.post("/internal/details", json={"rows": [item]}, headers=self.auth).status_code, 200)
        path = "/api/shifts?view=yesterday"
        self.assertNotIn("details", self.client.get(path, base_url=self.base).json["rows"][0])
        response = self.client.get(path + "&goals=1", base_url=self.base).json
        self.assertTrue(response["can_view_goals"])
        self.assertTrue(response["goals_available"])
        detail = response["rows"][0]["details"]
        self.assertEqual(detail["goals"][0]["percentage"], 0)
        self.assertNotIn("worker_id", detail)
        self.assertEqual(response["rows"][0]["worked"], row["worked"])

        public = self.app.test_client()
        public.post("/share-login", base_url=self.base, json={"code": share})
        response = public.get(path + "&goals=1", base_url=self.base)
        self.assertFalse(response.json["can_view_goals"])
        self.assertNotIn("details", response.json["rows"][0])
        self.assertNotIn(b"Private", response.data)
        self.assertNotIn(b"t.me", response.data)
        self.assertEqual(response.json["rows"][0]["worked"], row["worked"])

        duplicate = dict(item, id="other-shift", report="Ambiguous")
        self.client.post("/internal/details", json={"rows": [item, duplicate]}, headers=self.auth)
        self.assertNotIn("details", self.client.get(path + "&goals=1", base_url=self.base).json["rows"][0])

    def test_live_goal_is_matched_by_shift_id_without_inventing_actual(self):
        self.log_in()
        start = int(time.time())
        snapshot = dict(id="shift-live", revision=1, worker_id="123", name="Майстер", capture="АТБ 1",
                        start=start, end=None, breaks=[], open_break=None, worked=None, break_seconds=None,
                        untrusted_extra="Not public")
        self.client.post("/internal/shifts", json={"shifts": [snapshot]}, headers=self.auth)
        details = dict(id=snapshot["id"], worker_id="123", capture="АТБ 1", end=None, report="", photos=[],
                       goals=[dict(title="План", unit="м²", plan=120, actual=None, percentage=None)])
        self.client.post("/internal/details", json={"rows": [details]}, headers=self.auth)
        response = self.client.get("/api/shifts?goals=1", base_url=self.base).json["rows"][0]
        self.assertNotIn("untrusted_extra", response)
        self.assertEqual(response["state"], "open")
        self.assertIsNone(response["details"]["goals"][0]["actual"])
        self.assertNotIn("details", self.client.get("/api/shifts?view=week&goals=1", base_url=self.base).json["rows"][0])

    def test_durable_observation_matches_the_official_closed_row_once(self):
        self.log_in()
        start = int(time.time()) - 3000
        end = start + 2400
        snapshot = dict(
            id="shift-1", revision=1, worker_id="123", name="Майстер", capture="АТБ 1",
            start=start, end=None, breaks=[[start+600, start+900]], open_break=None, worked=None, break_seconds=None,
        )
        day = datetime.fromtimestamp(start, KYIV).date().isoformat()
        feed = {"shifts": [snapshot]}
        self.assertEqual(self.client.post("/internal/shifts", json=feed).status_code, 401)
        self.assertEqual(self.client.post("/internal/shifts", json=feed, headers=self.auth).status_code, 200)
        url = "/api/shifts?view=day&date=" + day
        rows = self.client.get(url, base_url=self.base).json["rows"]
        self.assertEqual(rows[0]["state"], "open")
        self.assertNotIn("worker_id", rows[0])

        close = dict(snapshot, revision=2, end=end, worked=2100, break_seconds=300)
        self.client.post("/internal/shifts", json={"shifts":[close]}, headers=self.auth)
        self.client.post("/internal/shifts", json=feed, headers=self.auth)
        end_day = datetime.fromtimestamp(end, KYIV).date().isoformat()
        history = dict(day=end_day, worker_id="123", name="Майстер", capture="АТБ 1",
                       start=start, end=end, worked=2160, break_seconds=300, role="master")
        self.assertEqual(self.client.post("/internal/history", json={"rows":[history]}, headers=self.auth).status_code, 200)
        reopened = create_app(db_path=self.path).test_client()
        reopened.set_cookie(COOKIE, self.client.get_cookie(COOKIE, domain="example.test").value, domain="example.test")
        for _ in range(2):
            rows = reopened.get("/api/shifts?date=" + end_day, base_url=self.base).json["rows"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["state"], "closed")
            self.assertEqual(rows[0]["worked"], 2160)
            self.assertEqual(rows[0]["breaks"], [[start+600, start+900]])
            self.assertEqual(rows[0]["role"], "master")

    def test_stale_shift_does_not_disappear_or_become_closed(self):
        self.log_in()
        now = int(time.time())
        snapshot = dict(id="shift-2", revision=100, worker_id="123", name="Майстер", capture="Поле",
                        start=now-600, end=None, breaks=[], open_break=now-90, worked=None, break_seconds=None)
        self.client.post("/internal/shifts", json={"shifts":[snapshot]}, headers=self.auth)
        day = datetime.fromtimestamp(snapshot["start"], KYIV).date().isoformat()
        with patch("work_time_dashboard.time.time", return_value=now+60):
            row = self.client.get("/api/shifts?date="+day, base_url=self.base).json["rows"][0]
        self.assertEqual(row["state"], "stale")
        self.assertIsNone(row["end"])

    def test_account_replacement_groups_old_new_and_unlinked_hours_without_rewriting_them(self):
        self.log_in()
        first_day = date(2026, 12, 1)
        rows = [
            dict(day=(first_day + timedelta(days=offset)).isoformat(), worker_id=worker_id, name="Працівник",
                 capture="Поле", start=None, end=None, worked=worked, break_seconds=0)
            for offset, worker_id, worked in [(0, "456", 3600), (1, "789", 7200), (1, "", 1800), (2, "999", 900)]
        ]
        self.assertEqual(self.client.post("/internal/history", json={"rows": rows}, headers=self.auth).status_code, 200)
        query = "/api/shifts?view=week&date=2026-12-01"
        original = self.client.get(query, base_url=self.base).json["rows"]
        self.assertEqual(len({r["person"] for r in original}), 4)
        with patch.dict(os.environ, {"WORK_TIME_PERSON_ALIASES": '{"789":"456","працівник":"456"}'}):
            client = create_app(db_path=self.path).test_client()
        client.set_cookie(COOKIE, self.client.get_cookie(COOKIE, domain="example.test").value, domain="example.test")
        result = client.get(query, base_url=self.base).json["rows"]
        self.assertEqual([r["worked"] for r in result], [3600, 7200, 1800, 900])
        self.assertEqual(len({r["person"] for r in result[:3]}), 1)
        self.assertNotEqual(result[2]["person"], result[3]["person"])

    def test_sheet_source_keeps_existing_hours_without_inventing_breaks(self):
        rows = list(sheet_rows([
            ["2.12.2026", "Майстер", "", "05:20:00", "Тераса", "", "", "", "", "", "01:00:00"],
            ["02.12.2026", "Інша група", "", "03:30:00", "", "", "", "", "", "", "", "", "", "-2"],
        ], "-1"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["worked"], 19200)
        self.assertIsNone(rows[0]["start"])
        self.assertFalse(rows[0]["detailed"])
        self.assertEqual(rows[0]["breaks"], [])
        self.assertEqual(period_bounds("week", None, date(2026, 12, 2)), (date(2026, 11, 30), date(2026, 12, 7)))

    def test_history_preserves_general_work_segments_and_single_shift_total(self):
        date_text = "02.12.2026"
        stamp = lambda hour, minute=0: datetime(2026, 12, 2, hour, minute, tzinfo=KYIV).timestamp()
        timeline = {"general": [[stamp(10,20), stamp(11,35)]], "breaks": [[stamp(12), stamp(12,30)]],
                    "general_seconds": 4500}
        row = [date_text, "Майстер", "Майстер", "08:30:00", "АТБ 3", "Well Place", "", f"{date_text} 08:00:00",
               f"{date_text} 17:00:00", "09:00:00", "00:30:00", 8.5, "123", "-1"] + [""] * 6 + [7.25, 1.25, json.dumps(timeline)]
        records = list(sheet_rows([row], "-1"))
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["worked"], 30600)
        self.assertEqual(records[0]["general_work_seconds"], 4500)
        self.assertEqual(records[0]["general_work"], timeline["general"])
        self.assertEqual(records[0]["breaks"], timeline["breaks"])
        self.assertTrue(records[0]["detailed"])
        self.log_in()
        self.assertEqual(self.client.post("/internal/history", json={"rows": records}, headers=self.auth).status_code, 200)
        shown = self.client.get("/api/shifts?date=2026-12-02", base_url=self.base).json["rows"]
        self.assertEqual(len(shown), 1)
        self.assertEqual(shown[0]["general_work"], timeline["general"])
        self.assertEqual(shown[0]["general_work_seconds"], 4500)
        self.assertEqual(shown[0]["worked"], 30600)

    def test_capture_spans_live_history_and_merged_keep_one_worker_total(self):
        self.log_in()
        t = datetime(2026, 12, 2, 8, tzinfo=KYIV).timestamp()
        spans = [["АТБ", t, t+3600, 3600], ["Стіна 5", t+3600, t+10800, 7200]]
        timeline = dict(captures=spans, general=[], breaks=[], general_seconds=0)
        row = ["02.12.2026", "Майстер", "Майстер", "03:00:00", "Стіна 5", "Well Place", "",
               "02.12.2026 08:00:00", "02.12.2026 11:00:00", "03:00:00", "00:00:00", 3,
               "123", "-1"] + [""] * 6 + [3, 0, json.dumps(timeline)]
        records = list(sheet_rows([row], "-1"))
        self.assertEqual(records[0]["capture_spans"], spans)
        with patch.dict(os.environ, {"WORK_TIME_CHAT_ID": "-1"}):
            feed = WorkTimeFeed("https://example.test", "", self.key)
        feed.record(dict(shift_id="shift", shift_chat_id=-1, shift_start_time=datetime.fromtimestamp(t, KYIV),
                         shift_capture={"name": "Стіна 5"}, capture_switches=[(datetime.fromtimestamp(t+3600, KYIV), "АТБ")]),
                    dict(telegram_user_id="123", name="Майстер", role="Майстер"))
        live = feed.pending["shift"]
        post = lambda item: self.client.post("/internal/shifts", json={"shifts":[item]}, headers=self.auth)
        view = lambda: self.client.get("/api/shifts?date=2026-12-02", base_url=self.base).json["rows"]
        self.assertEqual(post(live).status_code, 200)
        self.assertEqual(view()[0]["capture_spans"], live["capture_spans"])
        self.assertEqual(post(dict(live, capture_spans=[["АТБ",t,None,999]])).status_code, 400)
        self.assertEqual(post(dict(records[0], id="shift", revision=live["revision"]+1)).status_code, 200)
        self.assertEqual(self.client.post("/internal/history", json={"rows": records}, headers=self.auth).status_code, 200)
        self.assertEqual(len(view()), 1)
        self.assertEqual(view()[0]["worked"], 10800)
        self.assertEqual(view()[0]["capture_spans"], spans)
        row[-1] = json.dumps(dict(timeline, captures=[["bad",t,t+10800,21600]]))
        self.assertNotIn("capture_spans", next(sheet_rows([row], "-1")))

    def test_duty_subset_is_preserved_in_history_but_never_added_to_hours(self):
        self.log_in()
        t = datetime(2026, 12, 2, 8, tzinfo=KYIV).timestamp()
        record = dict(day="2026-12-02", name="Бригадир", worker_id="123", role="foreman",
                      start=t, end=t+10800, capture="АТБ 2", worked=10800, break_seconds=0,
                      breaks=[], general_work=[[t,t+3600]], foreman_work=[[t,t+1800]],
                      general_work_seconds=3600, foreman_seconds=1800)
        post = lambda r: self.client.post("/internal/history", json={"rows": [r]}, headers=self.auth)
        self.assertEqual(post(record).status_code, 200)
        self.assertEqual(post(dict(record, foreman_seconds=7200)).status_code, 400)
        for view in ("day", "week", "month"):
            result = self.client.get(f"/api/shifts?date=2026-12-02&view={view}", base_url=self.base).json
            self.assertEqual(len(result["rows"]), 1)
            row = result["rows"][0]
            self.assertEqual(row["foreman_work"], record["foreman_work"])
            self.assertEqual([row["worked"], row["general_work_seconds"], row["foreman_seconds"]], [10800,3600,1800])
            self.assertNotIn("worker_id", row)

    def test_yesterday_uses_kyiv_calendar_day_and_excludes_today(self):
        self.assertEqual(period_bounds("yesterday", None, date(2026, 12, 1)),
                         (date(2026, 11, 30), date(2026, 12, 1)))
        demo = create_app(db_path=self.path, demo=True).test_client()
        response = demo.get("/api/shifts?view=yesterday")
        self.assertEqual(response.status_code, 200)
        payload = response.json
        self.assertEqual((payload["start"], payload["end"]), ("2026-12-01", "2026-12-02"))
        self.assertTrue(payload["rows"])
        self.assertTrue(all(row["day"] == "2026-12-01" and row["state"] == "closed" for row in payload["rows"]))

    def test_history_uses_role_on_shift_then_looks_up_missing_roles(self):
        rows = list(sheet_rows([
            ["2.12.2026", "Майстер", "Бригадир", "05:20:00"] + [""] * 8 + ["10"],
            ["2.12.2026", "Підсобник", "", "05:20:00"] + [""] * 8 + ["11"],
            ["2.12.2026", "Мовчан", "", "05:20:00"],
            ["2.12.2026", "Двоє з одним іменем", "", "05:20:00"],
        ], roster=[
            ["10", "Майстер", "Майстер"],
            ["11", "Підсобник", "ПІДСОБНИК"],
            ["12", "Мовчан", "Адміністратор"],
            ["13", "Двоє з одним іменем", "Майстер"],
            ["14", "Двоє з одним іменем", "Підсобник"],
        ]))
        self.assertEqual([row["role"] for row in rows], ["foreman", "helper", "admin", ""])


class WorkTimeFeedTests(unittest.TestCase):
    def test_failed_sync_does_not_drop_the_final_shift_or_write_on_record(self):
        with patch.dict(os.environ, {"WORK_TIME_CHAT_ID": "-1"}):
            feed = WorkTimeFeed("https://example.test", "https://example.test", "test_" * 8)
        start = datetime(2026, 12, 2, 8, tzinfo=KYIV)
        user = {"shift_start_time":start, "shift_id":"shift-test", "shift_chat_id":-1,
                "dashboard_breaks":[(start+timedelta(hours=3), start+timedelta(hours=4))],
                "total_break":timedelta(hours=1), "full_name":"Майстер", "shift_worker":{"role":"Майстер"}}
        worker = {"telegram_user_id":"123"}
        feed.request = Mock(side_effect=TimeoutError)
        feed.record(user, worker)
        feed.request.assert_not_called()
        feed.record(user, worker, end=start+timedelta(hours=8), total=timedelta(hours=8), work=timedelta(hours=7))
        with self.assertRaises(TimeoutError):
            feed.flush()
        self.assertEqual(feed.pending["shift-test"]["worked"], 25200)
        self.assertEqual(feed.pending["shift-test"]["role"], "master")
        feed.request.side_effect = None
        feed.flush()
        self.assertEqual(feed.pending, {})

    def test_no_group_means_no_feed(self):
        with patch.dict(os.environ, {"WORK_TIME_CHAT_ID": ""}):
            feed = WorkTimeFeed("https://example.test", "https://example.test", "test_" * 8)
        self.assertFalse(feed.enabled)
