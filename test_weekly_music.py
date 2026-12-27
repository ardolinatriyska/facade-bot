import asyncio
import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import suno_music as suno
import weekly_music as music
from weekly_teams import CHAT, canonical, week_start, weekly_data
from team_roster import ALSO_IN, TEAMS, TEAM_OF, assignments_on

ROSTER = {"roster": TEAM_OF, "also": ALSO_IN}
HOURS = {team: [n for n in names if TEAM_OF[n] == team] for team, names in TEAMS.items()}
LEGACY_FILES = music.track_files("2026-W51")


def tables():
    day, start, end = "14.12.2026", "14.12.2026 08:00:00", "14.12.2026 15:30:00"
    ledger = [["дата", "працівник", "роль", "чистий час", "захватка", "обʼєкт", "бригада",
               "початок зміни", "кінець зміни", "загальна тривалість", "перерви", "години",
               "telegram_user_id", "telegram_chat_id", "timestamp", "години", "telegram_user_id",
               "telegram_chat_id", "timestamp", "Статус табеля"]]
    roster = [["", "ПІБ"]]
    reports = [["shift_id", "дата", "telegram_user_id", "telegram_chat_id", "кінець зміни", "що зроблено", "цілі"]]
    for uid, name in [("1001", "Марк"), ("1002", "Корчинський"), ("1003", "Резуненко"), ("1004", "Володимир Сукачов")]:
        ledger.append([day, name, "Майстер", "06:30:30", "Стіна", "", "Резуненко",
                       start, end, "07:30:00", "01:00:00", "6,51", uid, CHAT])
        roster.append([uid, name])
        reports.append(["s" + uid, day, uid, CHAT, end, "Наклеїли сітку", ""])
    goals = [
        ["goal_id", "shift_id", "дата", "participant_ids", "підпроцес", "факт", "план", "статус"],
        ["g1", "s1001", day, "1001;1003", "Перший ряд\nПеревірити планку", "", "", "Заплановано"],
        ["g2", "s1002", day, "1002", "Монтаж", "0", "20", "Частково"],
    ]
    tasks = [
        ["17.серпня", "Тема ", "Об'єкт", "Питання", "", "", "Адресат / виконавець"],
        [day, "Завдання", "Well Place", "Доставити піну", "Виконано", "", "Марк"],
        [day, "Завдання", "Well Place", "Ще план", "Активне", "", "Марк"],
        [day, "Питання", "Well Place", "Уточнити", "Виконано", "", "Марк"],
    ]
    return ledger, roster, goals, reports, tasks


def summary():
    return weekly_data(tables(), week_start("2026-W51"))


def gpt_response(roster=HOURS):
    songs = {k: {
        "opening": "[Verse]\nНаші стіни тримають ритм!\n[Chorus]\nГей, фасад!",
        "hours_verse": {name: {"lead": "Бас підхопив: ", "link": "!\nНа рахунку ", "tail": "!"}
                        for name in members},
        "finale": "[Chorus]\nЗнову чуємо ритм!",
    } for k, members in zip(("rezunenko", "korchynskyi", "sukachov"), roster.values())}
    return Mock(status_code=200, json=lambda: {"status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": json.dumps(songs)}]}]})


class WeeklyTests(unittest.TestCase):
    def test_help_moves_net_time_but_does_not_repeat_personal_time(self):
        from work_time_history import parse_datetime
        data = tables()
        row = data[0][1]
        start, end = parse_datetime(row[7]), parse_datetime(row[8])
        row.extend([""] * (22 - len(row)))
        row.append(json.dumps(dict(general=[], general_seconds=0, breaks=[[start, start+3600]],
                                   captures=[["A",start,end-3600,19830],["B",end-3600,end,3600]],
                                   assists=["","Корчинського"])))
        groups = weekly_data(data,week_start("2026-W51"))["teams"]
        self.assertEqual(groups["Резуненка"]["hours"]["Романов"],"6:30:30")
        self.assertNotIn("Романов",groups["Корчинського"]["hours"])
        self.assertEqual(groups["Корчинського"]["total"],"7:30:30")
        self.assertEqual(groups["Корчинського"]["assistance"],[{"worker":"Романов","time":"1:00:00"}])

    def test_shared_members_in_two_lineups_with_hours_in_one_verse(self):
        data = summary()
        with patch.dict(os.environ, OPENAI_API_KEY="test"), patch.object(
                music.requests, "post", return_value=gpt_response()) as post:
            music.write_songs(data)
        teams = json.loads(post.call_args.kwargs["json"]["input"])["teams"]
        for worker in ("Сукачов", "Кусий"):
            self.assertIn(worker, teams["rezunenko"]["lineup"])
            self.assertIn(worker, teams["sukachov"]["lineup"])
            self.assertEqual([key for key, team in teams.items() if worker in team["spoken_hours"]], ["sukachov"])
        self.assertEqual(data["accounting"]["assigned"], 4 * 23430)

    def test_transfer_applies_once_to_hours_reports_plans_tasks_and_lyrics(self):
        rows = tables()
        rows[0][3][1] = rows[1][3][1] = "Чорний"
        rows[4][1][6] = "Чорний"
        monday = week_start("2026-W51")
        original = weekly_data(rows, monday)
        self.assertEqual(original["teams"]["Корчинського"]["hours"]["Чорний"], "6:30:30")
        self.assertNotIn("Чорний", original["teams"]["Резуненка"]["hours"])
        updated = dict(TEAM_OF, Чорний="Сукачова")
        data = weekly_data(rows, monday, roster=updated)
        self.assertEqual(data["accounting"]["seconds"], original["accounting"]["seconds"])
        roster = {name: team["hours"] for name, team in data["teams"].items()}
        with patch.dict(os.environ, OPENAI_API_KEY="local"), patch.object(
                music.requests, "post", return_value=gpt_response(roster)):
            tracks = music.write_songs(data)["tracks"]
        for (name, team), track in zip(data["teams"].items(), tracks):
            expected = name == "Сукачова"
            self.assertEqual("Чорний" in team["hours"], expected)
            self.assertEqual(any(r["worker"] == "Чорний" for r in team["reports"]), expected)
            self.assertEqual(any(r["worker"] == "Чорний" for r in team["completed_tasks"]), expected)
            self.assertEqual(any("Чорний" in r["members"] for r in team["plans"]), expected)
            self.assertEqual("Чорний" in track["request"]["lyrics"], expected)

    def test_roster_source_fails_closed_on_stale_or_partial_response(self):
        monday = week_start("2026-W51")
        with patch.dict(os.environ, WORK_TIME_ROSTER_URL="https://local.invalid", WORK_TIME_ROSTER_KEY="r"*45), \
                patch.object(music.requests, "get") as get:
            get.return_value.status_code = 200
            for date, roster in (("2026-12-07", TEAM_OF), ("2026-12-14", {})):
                get.return_value.json.return_value = {"monday":date, "roster":roster}
                with self.assertRaises(music.MusicError):
                    music.fetch_roster(monday)
            get.return_value.json.return_value = {"monday":"2026-12-14", **ROSTER}
            self.assertEqual(music.fetch_roster(monday), ROSTER)

    def test_sung_ukrainian_duration_without_rounding(self):
        for clock, words in {
            "0:00:00": "у табелі нуль годин",
            "0:01:00": "одна хвилина",
            "0:00:04": "чотири секунди",
            "1:02:13": "одна година, дві хвилини й тринадцять секунд",
            "12:11:00": "дванадцять годин і одинадцять хвилин",
            "21:00:01": "двадцять одна година й одна секунда",
            "54:32:00": "п’ятдесят чотири години й тридцять дві хвилини",
            "79:00:00": "сімдесят дев’ять годин",
            "92:00:00": "дев’яносто дві години",
            "100:00:00": "сто годин",
            "114:14:00": "сто чотирнадцять годин і чотирнадцять хвилин",
        }.items():
            with self.subTest(clock=clock):
                self.assertEqual(music.spoken_time(clock), words)
        with self.assertRaises(music.MusicError):
            music.spoken_time("01:99:00")

    def test_each_person_gets_their_own_time_in_their_teams_verse(self):
        data = summary()
        data["teams"]["Резуненка"]["hours"]["Резуненко"] = "54:32:00"
        with patch.dict(os.environ, OPENAI_API_KEY="test"), patch.object(music.requests, "post", return_value=gpt_response()):
            jobs = music.write_songs(data)["tracks"]
        for name, job in zip(TEAMS, jobs):
            lyrics = job["request"]["lyrics"]
            verse = lyrics.split("[Verse]\n")[-1].split("[Chorus]")[0]
            self.assertEqual(verse.count("Бас підхопив:"), len(HOURS[name]))
            for person in HOURS[name]:
                expected = music.spoken_time(data["teams"][name]["hours"][person])
                self.assertEqual(verse.count(f"Бас підхопив: {person}!\nНа рахунку {expected}!"), 1)
            self.assertNotRegex(verse, r"\d")
        self.assertNotIn("Корчинський", jobs[0]["request"]["lyrics"])
        self.assertNotIn("Романов", jobs[1]["request"]["lyrics"])

    def test_missing_or_conflicting_personal_times_are_rejected(self):
        song = {"opening": "А", "hours_verse": {}, "finale": "Б"}
        with self.assertRaises(music.MusicError):
            music.compose_lyrics(song, {"Майба": "одна година"})
        song["hours_verse"]["Майба"] = {"lead": "Три години", "link": "!", "tail": ""}
        with self.assertRaises(music.MusicError):
            music.compose_lyrics(song, {"Майба": "одна година"})

    def test_teams_net_seconds_shared_plans_and_done_tasks(self):
        ledger, roster, goals, reports, tasks = tables()
        ledger.extend([ledger[1], ledger[1][:13] + ["-123"], ["13.12.2026"] + ledger[2][1:]])
        reports.append(reports[1])
        goals.extend([goals[1], ["g3", "s1002", "14.12.2026", "1002", "Тест 3", "", "", ""]])
        data = weekly_data((ledger, roster, goals, reports, tasks), week_start("2026-W51"))
        a, b, c = data["teams"].values()
        self.assertEqual(c["hours"], {"Сукачов": "6:30:30", "Кусий": "0:00:00"})
        self.assertEqual((a["total"], b["total"]), ("13:01:00", "6:30:30"))
        self.assertEqual(a["hours"]["Романов"], "6:30:30")
        self.assertEqual(a["hours"]["Резуненко"], "6:30:30")
        self.assertEqual(a["shifts"], 2)
        self.assertEqual(len(a["reports"]), 2)
        self.assertEqual(len(a["plans"]), 1)
        self.assertTrue(a["plans"][0]["shared"])
        self.assertIn("\n", a["plans"][0]["plan"])
        self.assertIsNone(a["plans"][0]["actual"])
        self.assertEqual(len(b["plans"]), 1)
        self.assertEqual(b["plans"][0]["actual"], "0")
        self.assertEqual(len(a["completed_tasks"]), 1)
        self.assertEqual(canonical("Корчинський Микола"), "Корчинський молодший")
        self.assertEqual(canonical("Володимир Сукачов"), "Сукачов")
        self.assertEqual(sum(map(len, HOURS.values())), 8)
        self.assertEqual(a["lineup"], ["Резуненко", "Сукачов", "Кусий", "Романов"])
        self.assertEqual(c["lineup"], ["Сукачов", "Кусий"])
        self.assertNotIn("Сукачов", a["hours"])
        self.assertNotIn("Кусий", a["hours"])

    def test_exclusions_without_orphan_report_or_goal(self):
        rows = tables()
        rows[0].append(rows[0][1] + [""] * 5 + ["ВИКЛЮЧИТИ"])
        data = weekly_data(rows, week_start("2026-W51"))["teams"]["Резуненка"]
        self.assertEqual(data["total"], "6:30:30")
        self.assertFalse(data["plans"])
        self.assertEqual(len(data["reports"]), 1)

    def test_three_teams_reconcile_outside_and_shared_work_without_writes(self):
        rows = tables()
        ledger, roster, goals, _, tasks = rows
        for uid, name in (("1005", "Ігор"), ("1006", "Майба"), ("1007", "Афоня"),
                          ("1008", "Корчинський Микола")):
            ledger.append(ledger[1][:1] + [name] + ledger[1][2:12] + [uid, CHAT])
            roster.append([uid, "Кусий" if name == "Ігор" else name])
        goals[1][3] = "1001;1003;1004;1004;1007"
        goals[1][5] = "42"
        ledger.append(ledger[1])
        tasks.append(tasks[1])
        initial = json.dumps(rows)
        result = weekly_data(rows, week_start("2026-W51"))
        self.assertEqual(json.dumps(rows), initial)
        a, b, c = result["teams"].values()
        self.assertEqual(a["plans"][0]["members"], ["Резуненко", "Романов"])
        self.assertEqual(a["plans"][0]["actual"], "42")
        self.assertEqual(c["plans"][0]["members"], ["Сукачов"])
        self.assertIsNone(c["plans"][0]["actual"])
        self.assertEqual(len(a["completed_tasks"]), 1)
        self.assertEqual(c["hours"]["Кусий"], "6:30:30")
        self.assertEqual(b["hours"]["Майба Павло"], "6:30:30")
        self.assertEqual(result["unassigned"], ["Афоня"])
        self.assertEqual(b["hours"]["Корчинський молодший"], "6:30:30")
        self.assertEqual(b["hours"]["Корчинський"], "6:30:30")
        self.assertEqual(b["total"], "19:31:30")
        self.assertEqual(b["reports"][0]["place"], "Стіна")
        totals = result["accounting"]
        self.assertEqual((totals["duplicates"], totals["shifts"]), (1, 8))
        self.assertEqual(totals["seconds"], 8 * 23430)
        self.assertEqual(totals["assigned"], 7 * 23430)
        self.assertEqual(totals["outside"]["seconds"], 23430)
        self.assertEqual([t["area"] for t in totals["teams"]], ["Стіна 4", "Тераса 8-9", "Стіна 5 (Павла)"])

    def test_ambiguous_shifts_stop_the_draft(self):
        for index, value in ((3, "6:00:00"), (8, "14.12.2026 16:00:00"), (12, "")):
            data = tables()
            extra = data[0][1].copy()
            extra[index] = value
            data[0].append(extra)
            with self.assertRaises(ValueError):
                weekly_data(data, week_start("2026-W51"))

    def test_old_account_and_current_account_match_on_closing_time(self):
        data = tables()
        data[0].append(data[0][1][:12] + ["2001", CHAT])
        with patch.dict(os.environ, WORK_TIME_PERSON_ALIASES='{"2001":"1001"}'):
            result = weekly_data(data, week_start("2026-W51"))
        self.assertEqual(result["accounting"]["duplicates"], 1)
        self.assertEqual(result["teams"]["Резуненка"]["hours"]["Романов"], "6:30:30")

    def test_legacy_albums_never_regenerated(self):
        args = SimpleNamespace(action="tick", week=None, confirm_download_credit=False)
        now = datetime(2026, 12, 20, 10, tzinfo=music.KYIV)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True,
                WEEKLY_MUSIC_ENABLED="1", WEEKLY_MUSIC_GENERATION_LIMIT="3",
                WEEKLY_MUSIC_EXPORT_LIMIT="3", WEEKLY_MUSIC_FIRST_WEEK="2026-W51"), \
                patch.object(music, "connect") as connect, patch.object(music.requests, "post") as post:
            folder = Path(tmp) / "2026-W51"
            folder.mkdir()
            state = {"week": folder.name, "tracks": [{"file": f} for f in LEGACY_FILES[:2]]}
            suno.save_json(folder / "album.json", state)
            with self.assertRaises(music.MusicError):
                asyncio.run(music.run(args, Path(tmp), now))
            state["delivery"] = "sent"
            suno.save_json(folder / "album.json", state)
            asyncio.run(music.run(args, Path(tmp), now))
            post.assert_not_called()
            connect.assert_not_called()

    def test_third_mp3_must_be_unique(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, audio in zip(LEGACY_FILES, (b"one", b"two", b"one")):
                (Path(tmp) / name).write_bytes(audio)
            with self.assertRaises(music.MusicError):
                music.verify_audio(Path(tmp), {"week": "2026-W51", "tracks": [{"file": f} for f in LEGACY_FILES]})

    def test_two_team_release_keeps_hours_and_limits_both_delivery_paths(self):
        monday = week_start("2026-W53")
        roster, also = assignments_on((), monday.isoformat())
        rows = [[[str(value).replace("14.12.2026", "28.12.2026") for value in row] for row in table]
                for table in tables()]
        figures = weekly_data(rows, monday, roster=roster, also=also)
        self.assertEqual(tuple(figures["teams"]), ("Резуненка", "Корчинського"))
        self.assertEqual(figures["teams"]["Резуненка"]["hours"]["Сукачов"], "6:30:30")
        self.assertEqual(figures["accounting"]["seconds"], 4 * 23430)
        self.assertEqual(figures["accounting"]["assigned"], figures["accounting"]["seconds"])
        hours = {name: team["hours"] for name, team in figures["teams"].items()}
        now = datetime(2027, 1, 3, 10, tzinfo=music.KYIV)
        args = SimpleNamespace(action="tick", week=None, confirm_download_credit=False)

        @asynccontextmanager
        async def fake_connect(_home):
            yield None

        async def fake_render(_session, track, save, *, links_only, **_kwargs):
            suffix = "1" if track["file"] == "rezunenko.mp3" else "2"
            clip = "00000000-0000-4000-8000-00000000000" + suffix
            track.update(clips=[clip], selected=clip)
            save()
            return None if links_only else "test audio"

        for enough in (True, False):
            with self.subTest(enough=enough), tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "BOT_TOKEN": "test", "OPENAI_API_KEY": "test", "WEEKLY_MUSIC_ENABLED": "1",
                "WEEKLY_MUSIC_FIRST_WEEK": "2026-W52", "WEEKLY_MUSIC_GENERATION_LIMIT": "3",
                "WEEKLY_MUSIC_EXPORT_LIMIT": "3",
            }, clear=True), patch.object(music, "fetch_roster", return_value={"roster": roster, "also": also}), \
                    patch.object(music, "read_tables", return_value=rows), patch.object(music, "connect", fake_connect), \
                    patch.object(music, "preflight", AsyncMock(return_value=enough)) as preflight, \
                    patch.object(music, "render", AsyncMock(side_effect=fake_render)) as render, \
                    patch.object(music, "download_mp3", side_effect=lambda _, path: path.write_bytes(path.name.encode())), \
                    patch.object(music, "verify_audio"), patch.object(music.requests, "post") as post:
                delivered = [{"message_id": 1}, {"message_id": 2}] if enough else {"message_id": 1}
                post.side_effect = [gpt_response(hours), Mock(json=lambda: {"ok": True, "result": delivered})]
                asyncio.run(music.run(args, Path(tmp), now))
                asyncio.run(music.run(args, Path(tmp), now))
                self.assertEqual(preflight.call_args_list[0].kwargs["required_downloads"], 2)
                self.assertEqual(render.await_count, 2)
                self.assertEqual(post.call_count, 2)
                self.assertNotIn("Сукачова", json.dumps(post.call_args.kwargs["data"], ensure_ascii=False))
                if enough:
                    self.assertEqual(len(post.call_args.kwargs["files"]), 2)
                else:
                    self.assertEqual(post.call_args.kwargs["data"]["text"].count("suno.com/song/"), 2)

    def test_official_start_links_goal_without_report(self):
        rows = tables()
        rows[3].pop(1)
        rows[2][0].extend(["responsible_id", "початок зміни"])
        rows[2][1].extend(["1001", "14.12.2026 08:00:00"])
        data = weekly_data(rows, week_start("2026-W51"))["teams"]["Резуненка"]
        self.assertEqual(len(data["plans"]), 1)
        self.assertEqual(len(data["reports"]), 1)
        self.assertEqual(data["shifts"], 2)

    def test_dst_and_week_boundary(self):
        for date, hour in [("2026-12-20", 8), ("2026-06-21", 7)]:
            def when(h, minute):
                return datetime.fromisoformat(date).replace(hour=h, minute=minute, tzinfo=timezone.utc)
            self.assertEqual(music.phase(when(hour - 1, 29)), "idle")
            self.assertEqual(music.phase(when(hour - 1, 30)), "prepare")
            self.assertEqual(music.phase(when(hour, 0)), "publish")
            self.assertEqual(music.phase(when(hour + 2, 0)), "idle")
        self.assertEqual(str(week_start("2026-W01")), "2025-12-29")
        self.assertEqual(music.phase(datetime(2026, 12, 21, 10, tzinfo=music.KYIV)), "idle")

    def test_gpt_request_no_identifiers_and_three_full_length_styles(self):
        with patch.dict(os.environ, OPENAI_API_KEY="test"), patch.object(music.requests, "post", return_value=gpt_response()) as post:
            jobs = music.write_songs(summary())["tracks"]
            payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "gpt-6.3-astra")
        self.assertNotIn(CHAT, payload["input"])
        self.assertNotIn("1001", payload["input"])
        self.assertIn("13:01:00", payload["input"])
        model_teams = json.loads(payload["input"])["teams"]
        self.assertEqual([t["area"] for t in model_teams.values()], ["Стіна 4", "Тераса 8-9", "Стіна 5 (Павла)"])
        self.assertIn("Корчинський молодший", model_teams["korchynskyi"]["spoken_hours"])
        self.assertNotIn("Афоня", payload["input"])
        self.assertFalse(payload["store"])
        self.assertEqual(len({job["request"]["style"] for job in jobs}), 3)
        for job in jobs:
            self.assertNotIn("duration", job["request"])
            self.assertLessEqual(len(job["request"]["style"]), 1000)
            self.assertIn("148 BPM", job["request"]["style"])
            self.assertIn("raw Ukrainian male vocals", job["request"]["style"])
            self.assertIn("no humming", job["request"]["style"])

    def test_incomplete_week_does_not_invent_output(self):
        data = summary()
        data["teams"]["Корчинського"]["shifts"] = 0
        with patch.object(music.requests, "post") as post, self.assertRaises(music.MusicError):
            music.write_songs(data)
        post.assert_not_called()

    def test_resume_checks_existing_clips_and_does_not_spend_download_credit(self):
        job = {"request": {"idempotency_key": "fixed"}}
        call = AsyncMock(side_effect=[{"clip_ids": ["a", "b"]}, {"status": "error"}, {"status": "complete"},
                                      {"status": "requires_credit"}, {"url": "https://cdn1.suno.ai/song.mp3"}])
        with patch.object(suno, "call", call):
            with self.assertRaises(music.MusicError):
                asyncio.run(suno.render(None, job, Mock()))
            self.assertEqual(job["selected"], "b")
            self.assertIn("song.mp3", asyncio.run(suno.render(None, job, Mock())))
        self.assertEqual(sum(c.args[1] == "audio-create" for c in call.call_args_list), 1)
        self.assertFalse(any(c.kwargs.get("confirm") for c in call.call_args_list))

    def test_preflight_checks_only_account_and_refuses_missing_access(self):
        for usage in ({"features": []}, {"features": ["audio.download"], "suno_account": {"credits_remaining": 0}}):
            with patch.object(suno, "call", AsyncMock(return_value=usage)) as usage_call:
                with self.assertRaises(music.MusicError):
                    asyncio.run(suno.preflight(None))
                usage_call.assert_awaited_once_with(None, "account-usage")

    def test_download_confirmation_is_reserved_before_spending(self):
        job = {"clips": ["a"], "selected": "a"}
        pending = {"status": "requires_credit"}
        save = Mock()
        with patch.object(suno, "call", AsyncMock(side_effect=[pending, TimeoutError(), pending,
                                                             {"url": "https://cdn1.suno.ai/a.mp3"}])) as call:
            with self.assertRaises(TimeoutError):
                asyncio.run(suno.render(None, job, save, confirm_download=True))
            save.assert_called_once()
            self.assertEqual(job["credit_requested"], "a")
            with self.assertRaises(music.MusicError):
                asyncio.run(suno.render(None, job, save, confirm_download=True))
            self.assertTrue(asyncio.run(suno.render(None, job, save, confirm_download=True)))
            self.assertEqual(sum(bool(c.kwargs.get("confirm")) for c in call.call_args_list), 1)

    def test_download_balance_is_distinct_from_generation_balance(self):
        account = {"credits_remaining": 100}
        info = {"features": ["audio.download"], "suno_account": account}
        with patch.object(suno, "call", AsyncMock(return_value=info)):
            with self.assertRaises(music.MusicError):
                asyncio.run(suno.preflight(None, required_downloads=2))
            for count in (0, 1, 2):
                account["download_credits_remaining"] = count
                self.assertEqual(asyncio.run(suno.preflight(None, required_downloads=2)), count >= 2)
            account["credits_remaining"] = 0
            with self.assertRaises(music.MusicError):
                asyncio.run(suno.preflight(None, required_downloads=2))

    def test_download_balance_changed_before_confirmation(self):
        job = {"clips": ["a"], "selected": "a"}
        pending = {"status": "requires_credit", "credits_remaining": 1}
        with patch.object(suno, "call", AsyncMock(return_value=pending)) as call:
            self.assertIsNone(asyncio.run(suno.render(None, job, Mock(), confirm_download=True, required_downloads=2)))
            call.assert_awaited_once_with(None, "audio-download", id="a", format="mp3")
            self.assertNotIn("credit_requested", job)

    def test_audio_check_rejects_duplicate_or_silent_tracks(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(music.subprocess, "run") as decode:
            directory = Path(tmp)
            state = {"week": "2026-W53", "tracks": [{"file": name} for name in music.track_files("2026-W53")]}
            for track in state["tracks"]:
                (directory / track["file"]).write_bytes(b"same")
            with self.assertRaises(music.MusicError):
                music.verify_audio(directory, state)
            decode.assert_not_called()
            (directory / state["tracks"][1]["file"]).write_bytes(b"different")
            decode.return_value = Mock(returncode=0, stderr="max_volume: -91.0 dB")
            with self.assertRaises(music.MusicError):
                music.verify_audio(directory, state)
            decode.assert_called_once()

    def test_untrusted_download_rejected(self):
        with patch.object(suno.requests, "get") as get:
            for host in ("suno.com.example.com", "other.s3.amazonaws.com", "suno-data-uploads.s3.amazonaws.com.example.com"):
                with self.subTest(host=host), self.assertRaises(music.MusicError):
                    suno.download_mp3(f"https://{host}/a.mp3", Path("unused"))
            get.assert_not_called()

    def test_suno_signed_download(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(suno.requests, "get") as get:
            response = get.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_content.return_value = [b"ID3audio"]
            path = Path(tmp) / "track.mp3"
            suno.download_mp3("https://suno-data-uploads.s3.amazonaws.com/a.mp3?signature=example", path)
            self.assertEqual(path.read_bytes(), b"ID3audio")
            self.assertFalse(get.call_args.kwargs["allow_redirects"])

    def test_preparation_publication_and_second_tick(self):
        patcher = patch.object(music, "fetch_roster", return_value=ROSTER)
        patcher.start()
        self.addCleanup(patcher.stop)
        @asynccontextmanager
        async def fake_connect(home):
            yield None

        def download(url, path):
            path.write_bytes(b"ID3audio")

        def tick(hour, minute):
            args = SimpleNamespace(action="tick", week=None, confirm_download_credit=False)
            asyncio.run(music.run(args, home, datetime(2026, 12, 20, hour, minute, tzinfo=music.KYIV)))

        delivered = Mock(json=lambda: {"ok": True, "result": [{"message_id": 1}, {"message_id": 2}, {"message_id": 3}]})
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True, BOT_TOKEN="test", OPENAI_API_KEY="test"), \
                patch.object(music, "read_tables", return_value=tables()) as read, \
                patch.object(music, "connect", fake_connect), patch.object(music, "preflight", AsyncMock()), \
                patch.object(music, "download_mp3", download), patch.object(music, "verify_audio") as verify, \
                patch.object(music, "render", AsyncMock(return_value="audio")) as render, \
                patch.object(music.requests, "post", side_effect=[gpt_response(), delivered]) as post:
            home = Path(tmp)
            tick(10, 0)
            read.assert_not_called()
            os.environ["WEEKLY_MUSIC_ENABLED"] = "1"
            with self.assertRaises(music.MusicError):
                tick(9, 30)
            os.environ.update(WEEKLY_MUSIC_FIRST_WEEK="2026-W52", WEEKLY_MUSIC_EXPORT_LIMIT="2")
            with self.assertRaises(music.MusicError):
                tick(9, 30)
            os.environ.update(WEEKLY_MUSIC_GENERATION_LIMIT="3", WEEKLY_MUSIC_EXPORT_LIMIT="3")
            tick(9, 30)
            tick(10, 0)
            read.assert_not_called()
            post.assert_not_called()
            render.assert_not_awaited()
            os.environ["WEEKLY_MUSIC_FIRST_WEEK"] = "2026-W51"
            tick(9, 30)
            tick(9, 55)
            self.assertEqual(post.call_count, 1)
            tick(10, 0)
            tick(10, 5)
            self.assertEqual(render.await_count, 3)
            self.assertTrue(all(c.kwargs["confirm_download"] for c in render.call_args_list))
            verify.assert_called_once()
            self.assertEqual(post.call_count, 2)
            self.assertTrue(post.call_args.args[0].endswith("/sendMediaGroup"))
            data = post.call_args.kwargs["data"]
            self.assertEqual(data["chat_id"], CHAT)
            self.assertNotIn("disable_notification", data)
            self.assertNotIn("message_thread_id", data)
            self.assertEqual(len(json.loads(data["media"])), 3)

    def test_each_sunday_uses_its_dashboard_roster_exactly_once(self):
        @asynccontextmanager
        async def fake_connect(home):
            yield None

        moved = dict(TEAM_OF, Романов="Сукачова")
        new_hours = {t: [n for n, dest in moved.items() if dest == t] for t in TEAMS}
        following = json.loads(json.dumps(tables()).replace("14.12.2026", "21.12.2026"))
        args = SimpleNamespace(action="tick", week=None, confirm_download_credit=False)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
                os.environ, clear=True, OPENAI_API_KEY="test", WEEKLY_MUSIC_ENABLED="1",
                WEEKLY_MUSIC_FIRST_WEEK="2026-W51", WEEKLY_MUSIC_GENERATION_LIMIT="3",
                WEEKLY_MUSIC_EXPORT_LIMIT="3"), \
                patch.object(music, "read_tables", side_effect=[tables(), following]), \
                patch.object(music, "fetch_roster", side_effect=[ROSTER, dict(ROSTER, roster=moved)]) as fetch, \
                patch.object(music, "connect", fake_connect), patch.object(music, "preflight", AsyncMock()), \
                patch.object(music, "render", AsyncMock(return_value="fake")) as render, \
                patch.object(music, "download_mp3", side_effect=lambda url, p: p.touch()), \
                patch.object(music.requests, "post", side_effect=[gpt_response(), gpt_response(new_hours)]) as post:
            for day in (20, 27):
                for minute in (30, 55):
                    now = datetime(2026, 12, day, 9, minute, tzinfo=music.KYIV)
                    asyncio.run(music.run(args, Path(tmp), now))
            self.assertEqual([c.args[0] for c in fetch.call_args_list],
                             [week_start("2026-W51"), week_start("2026-W52")])
            self.assertEqual(post.call_count, 2)
            self.assertEqual(render.await_count, 6)
            for call, expected in zip(post.call_args_list, ("rezunenko", "sukachov")):
                teams = json.loads(call.kwargs["json"]["input"])["teams"]
                self.assertEqual([key for key, team in teams.items() if "Романов" in team["hours"]], [expected])

    def test_short_balance_or_zero_limit_publishes_three_links_without_downloading(self):
        patcher = patch.object(music, "fetch_roster", return_value=ROSTER)
        patcher.start()
        self.addCleanup(patcher.stop)
        @asynccontextmanager
        async def fake_connect(home):
            yield None

        def tick(hour, minute):
            args = SimpleNamespace(action="tick", week=None, confirm_download_credit=False)
            asyncio.run(music.run(args, home, datetime(2026, 12, 20, hour, minute, tzinfo=music.KYIV)))

        ids = ["00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002", "00000000-0000-4000-8000-000000000003"]
        delivered = Mock(json=lambda: {"ok": True, "result": {"message_id": 42}})
        for balance, limit in ((0, "3"), (1, "3"), (2, "3"), (18, "0")):
            responses = [{"features": ["audio.download"], "suno_account": {
                "credits_remaining": 200, "download_credits_remaining": balance}}]
            for clip in ids:
                responses.extend([{"clip_ids": [clip]}, {"status": "complete"}])
            with self.subTest(balance=balance), tempfile.TemporaryDirectory() as tmp, \
                    patch.dict(os.environ, clear=True, BOT_TOKEN="test", OPENAI_API_KEY="test",
                               WEEKLY_MUSIC_ENABLED="1", WEEKLY_MUSIC_GENERATION_LIMIT="3", WEEKLY_MUSIC_EXPORT_LIMIT=limit, WEEKLY_MUSIC_FIRST_WEEK="2026-W51"), \
                    patch.object(music, "read_tables", return_value=tables()), \
                    patch.object(music, "connect", fake_connect), patch.object(music, "download_mp3") as download, \
                    patch.object(suno, "call", AsyncMock(side_effect=responses)) as call, \
                    patch.object(music.requests, "post", side_effect=[gpt_response(), delivered]) as post:
                home = Path(tmp)
                tick(9, 30)
                tick(9, 55)
                post.assert_called_once()
                tick(10, 0)
                tick(10, 5)
                self.assertEqual([c.args[1] for c in call.await_args_list],
                                 ["account-usage"] + ["audio-create", "audio-retrieve"] * 3)
                download.assert_not_called()
                self.assertEqual(post.call_count, 2)
                self.assertTrue(post.call_args.args[0].endswith("/sendMessage"))
                self.assertIsNone(post.call_args.kwargs["files"])
                data = post.call_args.kwargs["data"]
                self.assertEqual(data["chat_id"], CHAT)
                self.assertNotIn("message_thread_id", data)
                self.assertEqual(data["parse_mode"], "HTML")
                for team, clip in zip(TEAMS, ids):
                    self.assertIn(f'<a href="https://suno.com/song/{clip}">Команда {team}</a>', data["text"])
                state = json.loads((home / "2026-W51" / "album.json").read_text())
                self.assertEqual((state["delivery"], state["messages"]), ("sent", [42]))

    def test_resume_with_one_mp3_uses_three_existing_clips_if_balance_ran_out(self):
        @asynccontextmanager
        async def fake_connect(home):
            yield None

        args = SimpleNamespace(action="tick", week=None, confirm_download_credit=False)
        now = datetime(2026, 12, 20, 10, tzinfo=music.KYIV)
        first, second = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
        state = {"week": "2026-W51", "tracks": [
            {"file": "rezunenko.mp3", "clips": [first], "selected": first, "credit_requested": first},
            {"file": "korchynskyi.mp3", "clips": [second]},
            {"file": "sukachov.mp3", "clips": [first[:-1] + "3"]}]}
        usage = {"features": ["audio.download"], "suno_account": {"credits_remaining": 0, "download_credits_remaining": 0}}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True, BOT_TOKEN="test",
                WEEKLY_MUSIC_ENABLED="1", WEEKLY_MUSIC_GENERATION_LIMIT="3", WEEKLY_MUSIC_EXPORT_LIMIT="3", WEEKLY_MUSIC_FIRST_WEEK="2026-W51"), \
                patch.object(music, "connect", fake_connect), \
                patch.object(suno, "call", AsyncMock(side_effect=[usage, {"status": "complete"}, {"status": "complete"}])) as call, \
                patch.object(music.requests, "post", return_value=Mock(json=lambda: {
                    "ok": True, "result": {"message_id": 43}})) as post:
            home = Path(tmp)
            folder = home / state["week"]
            folder.mkdir()
            (folder / "rezunenko.mp3").write_bytes(b"ID3audio")
            suno.save_json(folder / "album.json", state)
            asyncio.run(music.run(args, home, now))
            self.assertEqual([c.args[1] for c in call.await_args_list], ["account-usage", "audio-retrieve", "audio-retrieve"])
            post.assert_called_once()
            self.assertTrue(post.call_args.args[0].endswith("/sendMessage"))
            for clip in (first, second, first[:-1] + "3"):
                self.assertIn(clip, post.call_args.kwargs["data"]["text"])

    def test_links_only_send_three_distinct_confirmed_song_pages_once(self):
        clip = "00000000-0000-4000-8000-000000000001"
        state = {"week": "2026-W51", "tracks": [{"clips": [clip], "selected": clip}, {},
                   {"clips": [clip[:-1] + "3"], "selected": clip[:-1] + "3"}]}
        with patch.dict(os.environ, clear=True, BOT_TOKEN="test"), \
                patch.object(music.requests, "post", side_effect=TimeoutError) as post:
            for other in (None, clip, "https://suno-data-uploads.s3.amazonaws.com/temp?signature=private"):
                state["tracks"][1] = {"clips": [other], "selected": other}
                with self.assertRaises(music.MusicError):
                    music.send_links(state, Mock())
            post.assert_not_called()
            other = clip[:-1] + "2"
            state["tracks"][1] = {"clips": [other], "selected": other}
            with self.assertRaises(TimeoutError):
                music.send_links(state, Mock())
            self.assertEqual(state["delivery"], "unconfirmed")
            music.send_links(state, Mock())
            post.assert_called_once()

    def test_paid_steps_do_not_repeat_on_uncertain_result(self):
        patcher = patch.object(music, "fetch_roster", return_value=ROSTER)
        patcher.start()
        self.addCleanup(patcher.stop)
        @asynccontextmanager
        async def fake_connect(home):
            yield None

        args = SimpleNamespace(action="tick", week=None, confirm_download_credit=False)
        now = datetime(2026, 12, 20, 10, tzinfo=music.KYIV)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True, OPENAI_API_KEY="test",
                WEEKLY_MUSIC_ENABLED="1", WEEKLY_MUSIC_GENERATION_LIMIT="3", WEEKLY_MUSIC_EXPORT_LIMIT="3", WEEKLY_MUSIC_FIRST_WEEK="2026-W51"), \
                patch.object(music, "connect", fake_connect), patch.object(music, "preflight", AsyncMock()), \
                patch.object(music, "read_tables", return_value=tables()), \
                patch.object(music.requests, "post", side_effect=TimeoutError) as post:
            home = Path(tmp)
            with self.assertRaises(TimeoutError):
                asyncio.run(music.run(args, home, now))
            with self.assertRaises(music.MusicError):
                asyncio.run(music.run(args, home, now))
            post.assert_called_once()
            (home / "2026-W51" / "album.json").unlink()
            post.side_effect = [gpt_response()]
            with patch.object(suno, "call", AsyncMock(side_effect=TimeoutError)) as create:
                with self.assertRaises(TimeoutError):
                    asyncio.run(music.run(args, home, now))
                with self.assertRaises(music.MusicError):
                    asyncio.run(music.run(args, home, now))
                create.assert_awaited_once()
                self.assertEqual(create.call_args.args[1], "audio-create")

    def test_ambiguous_telegram_timeout_is_not_automatically_repeated(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True, BOT_TOKEN="test"), \
                patch.object(music.requests, "post", side_effect=TimeoutError) as post:
            home = Path(tmp)
            jobs = [{"file": key, "request": {"title": key}} for key in LEGACY_FILES]
            for j in jobs:
                (home / j["file"]).write_bytes(b"ID3audio")
            state = {"week": "2026-W51", "tracks": jobs}
            with self.assertRaises(TimeoutError):
                music.send_album(home, state, Mock(), silent=True)
            self.assertEqual(post.call_args.kwargs["data"]["disable_notification"], "true")
            self.assertEqual(state["delivery"], "unconfirmed")
            music.send_album(home, state, Mock())
            post.assert_called_once()
