import io
import os
import json
import sqlite3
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

    def test_upgrade_saves_one_restorable_snapshot_with_uncheckpointed_history(self):
        from contextlib import closing

        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TABLE team_changes")
            db.execute("INSERT INTO history VALUES (1, 10, '[{\"worked\":3600}]')")
            db.commit()
            create_app(db_path=self.path)
            db.execute("UPDATE history SET seen=20")
            db.commit()
            create_app(db_path=self.path)
            self.assertEqual(db.execute("SELECT seen FROM history").fetchone()[0], 20)
        saved, = self.path.parent.glob("dashboard.db.before-teams-*")
        with closing(sqlite3.connect(saved)) as archived:
            self.assertEqual(archived.execute("SELECT seen, body FROM history").fetchone(),
                             (10, '[{"worked":3600}]'))
            self.assertFalse(archived.execute("SELECT name FROM sqlite_master WHERE name='team_changes'").fetchone())

    def log_in(self):
        code = self.client.post("/internal/login", json={"user_id": "123"}, headers=self.auth).json["code"]
        response = self.client.post("/login", base_url=self.base, json={"code": code})
        self.assertEqual(response.status_code, 200)
        return code, response.headers["Set-Cookie"]

    def test_teams_use_closed_ledger_not_capture_segments_and_never_expose_identifiers(self):
        query = "/api/shifts?view=week&date=2026-12-16&teams=1"
        self.assertEqual(self.client.get(query, base_url=self.base).status_code, 401)
        self.log_in()
        row = dict(day="2026-12-14", worker_id="987654321", name="Ігор", capture="Стіна",
                   start=1797228000, end=1797231600, worked=3400, break_seconds=200,
                   roster_name="Кусий", general_work_seconds=200, foreman_seconds=100)
        other = dict(row, worker_id="99", team_excluded=True)
        self.client.post("/internal/history", json={"rows": [row, row, other]}, headers=self.auth)
        result = self.client.get(query, base_url=self.base)
        self.assertNotIn(b"987654321", result.data)
        summary = result.json["team_summary"]
        self.assertEqual((summary["seconds"], summary["shifts"], summary["duplicates"], summary["excluded"]),
                         (3400, 1, 1, 1))
        self.assertEqual(summary["teams"][2]["members"][1]["days"], {"2026-12-14": 3400})
        self.assertEqual(self.client.get(query.replace("12-16", "12-21"), base_url=self.base)
                         .json["team_summary"]["seconds"], 0)
        self.client.post("/internal/history", json={"rows": [row, dict(row, worked=3456)]}, headers=self.auth)
        self.assertIsNone(self.client.get(query, base_url=self.base).json["team_summary"])
        self.assertEqual(len(self.client.get(query.split("&teams")[0], base_url=self.base).json["rows"]), 2)

    def test_second_team_is_membership_only_and_effective_from_monday(self):
        self.log_in()
        rows = [dict(day="2025-12-08", worker_id="76", name="Володимир Сукачов", capture="Стіна 5",
                     start=1765186400, end=1765190000, worked=3600, break_seconds=0)]
        self.client.post("/internal/history", json={"rows": rows}, headers=self.auth)

        def week(day):
            return self.client.get("/api/shifts?teams=1&view=week&date=2025-12-" + day,
                                   base_url=self.base).json["team_summary"]

        def save(also, rev):
            return self.client.post("/api/team-changes", base_url=self.base, headers={"X-RAHUY-Edit":"teams"},
                                    json={"monday":"2025-12-08", "also":{"Сукачов":also}, "revision":rev})

        before = week("08")
        self.assertEqual(before["teams"][0]["lineup"], ["Резуненко", "Сукачов", "Кусий", "Романов"])
        self.assertEqual(save("Сукачова", 0).status_code, 400)
        self.assertEqual(save("Корчинського", 0).status_code, 200)
        after = week("08")
        self.assertEqual(week("01")["also"]["Сукачов"], "Резуненка")
        self.assertIn("Сукачов", after["teams"][1]["lineup"])
        self.assertNotIn("Сукачов", after["teams"][0]["lineup"])
        self.assertEqual([g["members"] for g in after["teams"]], [g["members"] for g in before["teams"]])
        self.assertEqual([g["seconds"] for g in after["teams"]], [0, 0, 3600])
        self.assertEqual((after["seconds"], after["shifts"]), (3600, 1))
        self.assertEqual(save("", 1).status_code, 200)
        self.assertNotIn("Сукачов", week("15")["also"])

    def test_manager_moves_are_weekly_persistent_and_revision_checked(self):
        self.log_in()
        headers = {"X-RAHUY-Edit": "teams"}
        def save(monday, moves, revision=0):
            return self.client.post("/api/team-changes", base_url=self.base, headers=headers,
                                    json=dict(monday=monday, moves=moves, revision=revision))

        rows = [dict(day=day, worker_id="77", name="Чорний", capture="Стіна 5", start=start,
                     end=start + 3600, worked=3600, break_seconds=0)
                for day, start in [("2025-12-07", 1765100000), ("2025-12-08", 1765186400)]]
        self.client.post("/internal/history", json={"rows": rows}, headers=self.auth)
        original = "/api/shifts?view=month&date=2025-12-01"
        before = self.client.get(original, base_url=self.base).json["rows"]
        self.assertEqual(save("2025-12-09", {"Чорний": "Сукачова"}).status_code, 400)
        self.assertEqual(save("2025-12-08", {"Афоня": "Сукачова"}).status_code, 400)
        self.assertEqual(save("2025-12-08", {"Чорний": "Інша"}).status_code, 400)
        self.assertEqual(save("2025-12-08", {"Сукачов": "Резуненка", "Кусий": "Резуненка"}).status_code, 400)
        self.assertEqual(save("2025-12-08", {"Чорний": "Сукачова"}).json["revision"], 1)
        self.assertEqual(save("2025-12-08", {"Чорний": "Резуненка"}).status_code, 409)
        self.client = create_app(db_path=self.path).test_client()
        self.log_in()
        for day, expect in [("01", [0, 3600, 0]), ("08", [0, 0, 3600])]:
            data = self.client.get("/api/shifts?teams=1&view=week&date=2025-12-" + day, base_url=self.base).json
            self.assertTrue(data["can_edit_teams"])
            self.assertEqual([t["seconds"] for t in data["team_summary"]["teams"]], expect)
        month = self.client.get(original + "&teams=1", base_url=self.base).json["team_summary"]
        self.assertEqual([t["seconds"] for t in month["teams"]], [0, 3600, 3600])
        self.assertEqual((month["seconds"], month["shifts"]), (7200, 2))
        self.assertEqual(self.client.get(original, base_url=self.base).json["rows"], before)
        with patch.dict(os.environ, WORK_TIME_ROSTER_KEY="r" * 48):
            path = "/internal/weekly-roster?monday=2025-12-15"
            self.assertEqual(self.client.get(path, headers=self.auth).status_code, 401)
            result = self.client.get(path, headers={"Authorization": "Bearer " + "r" * 48}).json
            self.assertEqual(result["roster"]["Чорний"], "Сукачова")
            self.assertNotIn("rows", result)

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

    def test_retiring_a_team_keeps_history_and_does_not_duplicate_members_or_hours(self):
        rows = []
        for index, day in enumerate((26, 27), start=1):
            start = int(datetime(2026, 12, day, 8, tzinfo=KYIV).timestamp())
            rows.append(dict(day=f"2026-12-{day}", worker_id="76", name="Володимир Сукачов",
                             capture="Стіна 5", start=start, end=start + index * 3600,
                             worked=index * 3600, break_seconds=0))
        self.client.post("/internal/history", json={"rows": rows}, headers=self.auth)
        stamp = datetime(2026, 12, 27, 12, tzinfo=KYIV).timestamp()
        with patch("work_time_dashboard.time.time", return_value=stamp), patch.dict(
                os.environ, WORK_TIME_ROSTER_KEY="r" * 48):
            self.log_in()
            def get(query):
                return self.client.get("/api/shifts?teams=1&view=" + query, base_url=self.base).json

            past = get("yesterday")["team_summary"]
            current = get("day")["team_summary"]
            week = get("week")
            mixed = week["team_summary"]
            self.assertFalse(week["can_edit_teams"])
            self.assertEqual([g["name"] for g in current["teams"]], ["Резуненка", "Корчинського"])
            self.assertEqual([g["seconds"] for g in past["teams"]], [0, 0, 3600])
            self.assertEqual([g["seconds"] for g in mixed["teams"]], [7200, 0, 3600])
            self.assertTrue(mixed["teams"][2]["archived"])
            self.assertFalse(mixed["teams"][2]["lineup"])
            self.assertEqual((mixed["seconds"], mixed["assigned"], mixed["shifts"], mixed["duplicates"]),
                             (10800, 10800, 2, 0))

            path = "/internal/weekly-roster?monday="
            auth = {"Authorization": "Bearer " + "r" * 48}
            old = self.client.get(path + "2026-12-21", headers=auth).json
            new = self.client.get(path + "2026-12-28", headers=auth).json
            self.assertEqual(old["roster"]["Сукачов"], "Сукачова")
            self.assertEqual(new["roster"]["Сукачов"], "Резуненка")
            self.assertEqual(new["roster"]["Кусий"], "Резуненка")
            self.assertEqual(new["also"], {})

    def test_share_link_is_reusable_read_only_and_revocable(self):
        share = "k" * 43
        with patch.dict(os.environ, {"WORK_TIME_SHARE_TOKEN": share}):
            app = create_app(db_path=self.path)
        cookie = None
        for client in (app.test_client(), app.test_client()):
            self.assertEqual(client.get("/api/shifts", base_url=self.base).status_code, 401)
            self.assertEqual(client.post("/share-login", base_url=self.base, json={"code": "a" * 43}).status_code, 401)
            self.assertEqual(client.post("/share-login", base_url=self.base, json={"code": share}).status_code, 200)
            self.assertFalse(client.get("/api/shifts?view=week&teams=1", base_url=self.base).json["can_edit_teams"])
            self.assertEqual(client.post("/api/team-changes", base_url=self.base, headers={"X-RAHUY-Edit":"teams"},
                                         json={"monday":"2025-12-01","moves":{"Чорний":"Резуненка"},"revision":0}).status_code, 403)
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

    def test_shared_goal_titles_do_not_expose_answers_photos_or_change_hours(self):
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
                    goals=[dict(title="План", goal_id="private-goal-key", unit="м²", plan=120, actual=0, percentage=0,
                                answer=dict(status="partial", note="Private note"),
                                completion=dict(status="partial", photos=["https://t.me/c/123456/80"], by="Private ID"))],
                    photos=["https://t.me/c/123456/78"])
        self.assertEqual(self.client.post("/internal/details", json={"rows": [item]}).status_code, 401)
        self.assertEqual(self.client.post("/internal/details", json={"rows": [dict(item, photos=["javascript:alert(1)"])]},
                                          headers=self.auth).status_code, 400)
        invalid = dict(item, goals=[dict(item["goals"][0],
                                        completion={"status": "done", "photos": ["https://example.test/photo"]})])
        self.assertEqual(self.client.post("/internal/details", json={"rows": [invalid]}, headers=self.auth).status_code, 400)
        self.assertEqual(self.client.post("/internal/details", json={"rows": [item]}, headers=self.auth).status_code, 200)
        path = "/api/shifts?view=yesterday"
        self.assertNotIn("details", self.client.get(path, base_url=self.base).json["rows"][0])
        response = self.client.get(path + "&goals=1", base_url=self.base).json
        self.assertTrue(response["can_view_goals"])
        self.assertTrue(response["goals_available"])
        detail = response["rows"][0]["details"]
        self.assertEqual(detail["goals"][0]["percentage"], 0)
        self.assertEqual(detail["goals"][0]["answer"]["note"], "Private note")
        self.assertEqual(detail["goals"][0]["completion"],
                         {"status": "partial", "photos": ["https://t.me/c/123456/80"]})
        self.assertNotIn("worker_id", detail)
        self.assertEqual(response["rows"][0]["worked"], row["worked"])

        public = self.app.test_client()
        public.post("/share-login", base_url=self.base, json={"code": share})
        for url in (path, path + "&goals=1"):
            response = public.get(url, base_url=self.base)
            self.assertFalse(response.json["can_view_goals"])
            self.assertNotIn("details", response.json["rows"][0])
            self.assertEqual(response.json["rows"][0]["goal_titles"], ["План"])
            self.assertNotIn(b"Private", response.data)
            self.assertNotIn(b"private-goal-key", response.data)
            self.assertNotIn(b"t.me", response.data)
            self.assertEqual(response.json["rows"][0]["worked"], row["worked"])
        self.assertEqual(self.app.test_client().get(path, base_url=self.base).status_code, 401)

        duplicate = dict(item, id="other-shift", report="Ambiguous")
        self.client.post("/internal/details", json={"rows": [item, duplicate]}, headers=self.auth)
        self.assertNotIn("details", self.client.get(path + "&goals=1", base_url=self.base).json["rows"][0])

    def test_public_group_tags_link_ledger_details_to_observed_shift_by_exact_times(self):
        share = "r" * 43
        with patch.dict(os.environ, {"WORK_TIME_SHARE_TOKEN": share}):
            self.app = create_app(db_path=self.path)
        public = self.app.test_client()
        public.post("/share-login", base_url=self.base, json={"code": share})
        day = datetime.now(KYIV).date() - timedelta(days=1)
        start = datetime(day.year, day.month, day.day, 10, tzinfo=KYIV).timestamp()
        row = dict(id="actual-shift", start=start, end=start+8*3600, worker_id="456", name="Працівник",
                   capture="Стіна 4", role="master", revision=1, worked=7*3600, break_seconds=3600,
                   open_break=None, breaks=[])
        self.assertEqual(public.post("/internal/shifts", json={"shifts": [row]}, headers=self.auth).status_code, 200)
        item = dict(id="ledger-456-sample", worker_id="456", capture="Стіна 4", start=start, end=row["end"],
                    report="Приватний звіт", photos=[], goals=[
                        dict(title=title, unit="", plan=None, actual=None, percentage=None, shared=True)
                        for title in ("Перша ціль", "Друга ціль")
                    ])
        url = "/api/shifts?view=yesterday"

        def reveal(details):
            response = public.post("/internal/details", json={"rows": [details]}, headers=self.auth)
            self.assertEqual(response.status_code, 200)
            response = public.get(url, base_url=self.base)
            (shift,) = response.json["rows"]
            self.assertEqual(shift["worked"], 7*3600)
            self.assertNotIn("details", shift)
            self.assertNotIn("Приватний звіт", response.text)
            return shift.get("goal_titles", [])

        self.assertEqual(reveal(item), ["Перша ціль", "Друга ціль"])
        self.assertEqual(reveal(dict(item, start=start+15*60)), [])

    def test_week_and_month_timeline_receive_only_archived_goal_titles_without_changing_hours(self):
        share = "a" * 43
        with patch.dict(os.environ, {"WORK_TIME_SHARE_TOKEN": share}):
            self.app = create_app(db_path=self.path)
        public = self.app.test_client()
        self.assertEqual(public.post("/share-login", base_url=self.base, json={"code": share}).status_code, 200)
        day = "2026-12-23"
        start = datetime(2026, 12, 23, 9, tzinfo=KYIV).timestamp()
        shifts = [dict(day=day, worker_id=uid, name="Майстер", capture="Стіна 4", role="master",
                       start=start, end=start+3600, worked=3300, break_seconds=300)
                  for uid in ("123", "456", "789")]
        self.assertEqual(self.client.post("/internal/history", json={"rows": shifts}, headers=self.auth).status_code, 200)
        archive = {"day": day, "rows": [
            {"worker_id": uid, "titles": ["Спільна ціль"], "report": "Приватний звіт", "photos": ["private_photo"]}
            for uid in ("123", "456")
        ]}
        url = "/internal/goal-archive"
        self.assertEqual(public.post(url, json=archive).status_code, 401)
        self.assertEqual(self.client.post(url, json=archive, headers=self.auth).status_code, 200)
        self.assertEqual(self.client.post(url, json={"list": True}, headers=self.auth).json, {"days": [day]})
        self.log_in()
        for client in (public, self.client):
            for view in ("week", "month"):
                result = client.get(f"/api/shifts?view={view}&date={day}&goals=1", base_url=self.base)
                rows = result.json["rows"]
                self.assertEqual([r["worked"] for r in rows], [3300, 3300, 3300])
                self.assertEqual([r.get("goal_titles") for r in rows], [["Спільна ціль"], ["Спільна ціль"], None])
                self.assertTrue(all("details" not in r for r in rows))
                self.assertNotIn("Приватний звіт", result.text)
                self.assertNotIn("private_photo", result.text)
        self.assertEqual(self.client.post(url, json={"day": day, "rows": []}, headers=self.auth).status_code, 200)
        self.assertFalse(self.client.post(url, json={"list": True}, headers=self.auth).json["days"])

    def test_task_counts_one_shared_quantity_preserves_price_and_does_not_touch_time(self):
        self.log_in()
        yesterday = datetime.now(KYIV).date() - timedelta(days=1)
        start = datetime(yesterday.year, yesterday.month, yesterday.day, 8, tzinfo=KYIV).timestamp()
        history = [dict(day=yesterday.isoformat(), worker_id=uid, name="Майстер "+uid, capture="Тераса",
                        start=start, end=start+3600, worked=3540, break_seconds=60) for uid in ("123","456")]
        self.assertEqual(self.client.post("/internal/history", json={"rows": history}, headers=self.auth).status_code, 200)
        goal = dict(title="Перетяжка сіткою", unit="м²", plan=32, actual=None, percentage=None, shared=True,
                    goal_id="joint")
        details = [dict(id="shift-"+r["worker_id"], worker_id=r["worker_id"], capture=r["capture"], end=r["end"],
                        report=r["name"], goals=[goal], photos=[]) for r in history]
        self.assertEqual(self.client.post("/internal/details", json={"rows": details}, headers=self.auth).status_code, 200)
        def post(path, **fields):
            return self.client.post("/api/"+path, json=fields, base_url=self.base, headers={"X-RAHUY-Edit":"tasks"})
        def rows():
            return self.client.get("/api/shifts?view=yesterday&goals=1", base_url=self.base).json["rows"]
        original = rows()
        response = post("processes", revision=0, rates={"P22":"12,50"})
        self.assertEqual(len(response.json["items"]), 34)
        self.assertEqual(post("processes", revision=0, rates={"P22":"99"}).status_code, 409)
        self.assertEqual(post("processes", revision=1, rates={"P22":"-2"}).status_code, 400)
        task = dict(shift="shift-123", goal="joint", code="P22", plan="32", actual="28,125", revision=0, price=1250)
        self.assertEqual(post("tasks", **dict(task, plan="33")).status_code, 409)
        self.assertEqual(post("tasks", **dict(task, price=999)).status_code, 409)
        self.assertEqual(post("tasks", **task).status_code, 200)
        self.assertEqual(post("tasks", **dict(task, shift="shift-456")).status_code, 409)
        self.assertEqual(post("processes", revision=1, rates={"P22":"99"}).status_code, 200)
        after = rows()
        self.assertEqual({r["details"]["goals"][0]["goal_id"]:r["details"]["goals"][0]["amount"]
                          for r in after}, {"joint":35156})
        self.assertEqual([r["details"].pop("goals")[0]["price"] for r in after], [1250,1250])
        for r in original:
            del r["details"]["goals"]
        self.assertEqual(original, after)

    def test_task_photos_are_private_and_follow_shift_through_closure(self):
        from PIL import Image
        from work_tasks import find_task
        from work_time_dashboard import database
        self.log_in()
        edit = {"X-RAHUY-Edit":"tasks"}
        item = dict(id="test", worker_id="123", capture="Стіна", end=None, report="", goals=[], photos=[])
        def refresh():
            self.assertEqual(self.client.post("/internal/details", json={"rows":[item]}, headers=self.auth).status_code, 200)
        refresh()
        task = dict(shift="test", goal=None, code="P09", plan="20", actual="0", revision=0, price=None)
        def save():
            return self.client.post("/api/tasks", json=task, base_url=self.base, headers=edit)
        self.assertEqual(self.client.post("/api/tasks", json=task, base_url=self.base).status_code, 403)
        self.assertEqual(save().status_code, 409)
        task["actual"] = ""
        key = save().json["goal"]
        self.assertEqual(save().status_code, 409)
        def upload(blob, goal=key):
            return self.client.post("/api/task-photos", base_url=self.base, headers=edit,
                                    data={"shift":"test","goal":goal,"photo":(io.BytesIO(blob),"a.png")})
        image = io.BytesIO()
        Image.new("RGB",(12,12)).save(image, format="PNG")
        self.assertEqual(upload(b"not an image").status_code,400)
        self.assertEqual(upload(image.getvalue(),"unknown").status_code,404)
        pid = upload(image.getvalue()).json["photo_id"]
        self.assertEqual(upload(image.getvalue()).json["photo_id"],pid)
        path = "/api/task-photos/"+str(pid)
        self.assertEqual(self.client.get(path, base_url=self.base).mimetype,"image/jpeg")
        untrusted = self.app.test_client()
        for url in (path, "/api/processes"):
            self.assertEqual(untrusted.get(url, base_url=self.base).status_code,403)
        self.assertEqual(untrusted.post("/api/tasks",json=task,headers=edit,base_url=self.base).status_code,403)
        item.update(end=time.time(),report="Відклали")
        refresh()
        task.update(goal=key, actual="0",revision=1)
        self.assertEqual(save().status_code,200)
        with database(self.path) as db:
            shift, goal = find_task(db,"test",key)
        self.assertEqual(shift["report"],"Відклали")
        self.assertEqual(goal["images"],[pid])
        self.assertEqual(goal["actual"],0)
        self.assertIsNone(goal["price"])
        self.assertNotIn("amount",goal)

    def test_live_reported_measure_is_not_reinterpreted_or_billed_automatically(self):
        from work_tasks import find_task, PROCESSES
        from work_time_dashboard import database

        self.log_in()
        code = next(code for code, process in PROCESSES.items() if process["unit"] == "м²")
        goal = dict(goal_id="goal-live", title="Робота", unit="м²", plan=None, actual=12.5, percentage=None,
                    completion={"status": "done", "photos": []})
        item = dict(id="test", worker_id="123", capture="Стіна", end=None, report="", goals=[goal], photos=[])

        def refresh():
            self.assertEqual(self.client.post("/internal/details", json={"rows": [item]}, headers=self.auth).status_code, 200)

        refresh()
        payload = dict(shift=item["id"], goal=goal["goal_id"], code=code, plan="", actual="", revision=0, price=None)
        edit = {"X-RAHUY-Edit": "tasks"}
        self.assertEqual(self.client.post("/api/tasks", json=dict(payload, actual="12.5"),
                                          base_url=self.base, headers=edit).status_code, 409)
        self.assertEqual(self.client.post("/api/tasks", json=payload, base_url=self.base, headers=edit).status_code, 200)
        with database(self.path) as db:
            _, card = find_task(db, "test", goal["goal_id"])
            self.assertEqual(card["actual"], 12.5)
            self.assertNotIn("amount", card)
        goal["unit"] = "м.п."
        refresh()
        with database(self.path) as db:
            _, card = find_task(db, "test", goal["goal_id"])
            self.assertIsNone(card["actual"])
            self.assertEqual(card["completion"]["measurement"], {"actual": 12.5, "unit": "м.п."})
            self.assertNotIn("amount", card)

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

    def test_group_end_can_be_cancelled_until_individual_checkout(self):
        self.log_in()
        start = datetime(2026, 12, 23, 8, tzinfo=KYIV).timestamp()
        snapshot = dict(id="team-1", revision=1, worker_id="5", name="Кусий", capture="Стіна 5",
                        start=start, end=None, breaks=[], open_break=None, worked=None, break_seconds=None)

        def send(**fields):
            return self.client.post("/internal/shifts", json={"shifts":[dict(snapshot, **fields)]},
                                    headers=self.auth).status_code

        def read():
            return self.client.get("/api/shifts?date=2026-12-23", base_url=self.base).json["rows"]

        self.assertEqual(send(pending_end=start-1), 400)
        self.assertEqual(send(pending_end=start+60, end=start+60), 400)
        self.assertEqual(send(pending_end=start+3600), 200)
        self.assertEqual(read()[0]["pending_end"], start+3600)
        self.assertIsNone(read()[0]["end"])
        self.assertEqual(send(revision=2), 200)
        self.assertNotIn("pending_end", read()[0])
        self.assertEqual(send(revision=3, end=start+7200, worked=7200, break_seconds=0), 200)
        self.assertEqual(send(revision=4, pending_end=start+3600), 200)
        self.assertEqual([r["worked"] for r in read()], [7200])
        self.assertNotIn("pending_end", read()[0])

    def test_temporary_help_reaches_timeline_and_team_report_without_extra_shift(self):
        self.log_in()
        start = datetime(2026, 12, 23, 8, tzinfo=KYIV).timestamp()
        a, b, end = start + 14400, start + 21600, start + 36000
        source = dict(day="2026-12-23", worker_id="777", name="Чорний", capture="Тераса 8-9",
                      start=start, end=end, worked=36000, break_seconds=0, breaks=[],
                      general_work=[], general_work_seconds=0, assists=["", "Резуненка", ""],
                      capture_spans=[["Тераса 8-9", start,a,14400],["Стіна 4",a,b,7200],["Тераса 8-9",b,end,14400]])
        def post(row):
            return self.client.post("/internal/history",json={"rows":[row]},headers=self.auth).status_code
        self.assertEqual(post(dict(source,assists=["Резуненка"])),400)
        self.assertEqual(post(source),200)
        path = "/api/shifts?date=2026-12-23"
        row, = self.client.get(path,base_url=self.base).json["rows"]
        self.assertEqual(row["assists"],source["assists"])
        self.assertNotIn("worker_id",row)
        summary = self.client.get(path+"&teams=1",base_url=self.base).json["team_summary"]
        self.assertEqual([g["seconds"] for g in summary["teams"]],[7200,28800,0])
        self.assertEqual((summary["shifts"],summary["seconds"]),(1,36000))
        self.assertEqual(sum(p["home"] for g in summary["teams"] for p in g["members"] if p["name"]=="Чорний"),1)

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
    def test_goal_archive_sync_skips_unchanged_days_and_removes_old_titles(self):
        feed = WorkTimeFeed("https://example.test", "https://example.test", "test_" * 8)
        day, old = "2026-12-23", "2026-12-22"
        rows = [{"worker_id": "123", "titles": ["Ціль"]}]
        read = Mock(side_effect=[([], {day: rows}), ([], {day: rows}), ([], {})])
        feed.request = Mock(side_effect=lambda _, payload: {"days": [old]} if payload.get("list") else {"ok": True})
        with patch("work_time_feed.time.sleep", side_effect=[None, None, KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                feed.sync_goal_details(read)
        sent = [c.args[1] for c in feed.request.call_args_list if c.args[0] == "/internal/goal-archive"]
        self.assertEqual(sent, [{"list": True}, {"day": day, "rows": rows},
                                {"day": old, "rows": []}, {"day": day, "rows": []}])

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
