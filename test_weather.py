"""Offline: fake bot, fake tables and weather fixtures. No polling or outbound messages."""
import json
import unittest
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
from telebot.apihelper import convert_input_media_array

from test_bot_events import load_bot_module
import weather_cards as cards
import weather_data as data
import weather_delivery as delivery


def fixture():
    now = datetime.now(data.KYIV)
    start = data.midnight(now.date())
    hours = tuple(data.Hour(datetime.fromtimestamp(t*3600, data.KYIV), -1.5, 2, 3,
                            0.5 if i in (12, 13, 18) else 0, 20)
                  for i, t in enumerate(data.ticks(start, start+timedelta(days=1))))
    days = tuple(data.Day(start+timedelta(days=i), -7, 2, 0, 3, 20) for i in range(1, 8))
    return data.Forecast(now, {key: now for key in data.CELLS}, hours, days)


class WeatherTests(unittest.TestCase):
    def setUp(self):
        self.b = load_bot_module()
        self.b.EVENTS_CHAT_ID = self.b.WEATHER_ALBUM_CHAT_ID = self.b.BOT_TOPIC_CHAT_ID = "-123456"
        self.b.EVENTS_THREAD_ID = "1"
        self.b.BOT_TOPIC_THREAD_ID = "42"
        self.bot = self.b.bot
        self.bot.send_media_group = Mock()
        self.msg = SimpleNamespace(chat=SimpleNamespace(id=-123456, type="supergroup"),
                                   message_thread_id=42, from_user=SimpleNamespace(id=123))
        self.f = fixture()
        mocked = patch.object(delivery, "forecast", return_value=self.f)
        self.fetch = mocked.start()
        self.addCleanup(mocked.stop)

    def test_one_album_with_two_decodable_png_files_no_thread_for_general(self):
        self.b.send_weather_forecast()
        self.bot.send_media_group.assert_called_once()
        args, options = self.bot.send_media_group.call_args
        self.assertEqual((args[0], options), (-123456, {}))
        media, files = convert_input_media_array(args[1])
        payload = json.loads(media)
        self.assertEqual([m["type"] for m in payload], ["photo", "photo"])
        for photo in payload:
            self.assertNotIn("caption", photo)
        self.assertEqual([file.name for file in files.values()], ["today.png", "week.png"])
        for file in files.values():
            with Image.open(BytesIO(file.getvalue())) as im:
                self.assertEqual((im.format, im.size), ("PNG", (1440, 1584)))
                im.verify()
        self.assertFalse(self.bot.sent)

    def test_each_card_includes_attribution_without_a_telegram_caption(self):
        for draw in (cards.today, cards.week):
            with patch.object(cards, "label", wraps=cards.label) as label:
                draw(self.f)
            text = "\n".join(call.args[3] for call in label.call_args_list)
            for credit in (data.SOURCE, data.LICENSE, "Open-Meteo", "Обробка: Рахуй", delivery.NOTICE):
                self.assertIn(credit, text)

    def test_manual_matches_incoming_topic_and_does_not_write_shifts(self):
        self.b.users["123"] = {"shift_started": True, "shift_id": "untouched"}
        self.b.show_remaining_weather_forecast(self.msg)
        self.assertEqual(self.bot.send_media_group.call_args.kwargs, {"message_thread_id": 42})
        self.assertEqual(self.b.users["123"], {"shift_started": True, "shift_id": "untouched"})
        self.msg.message_thread_id = 1
        self.b.show_remaining_weather_forecast(self.msg)
        self.assertEqual(self.bot.send_media_group.call_args.kwargs, {})
        self.assertFalse(self.bot.sent)
        for call in self.bot.send_media_group.call_args_list:
            payload, _ = convert_input_media_array(call.args[1])
            self.assertNotIn("caption", payload)

    def test_wrong_group_never_falls_back_to_default(self):
        self.b.WEATHER_ALBUM_CHAT_ID = "-999"
        with self.assertRaises(ValueError):
            self.b.send_weather_forecast()
        self.b.show_remaining_weather_forecast(self.msg)
        self.fetch.assert_not_called()
        self.bot.send_media_group.assert_not_called()
        self.assertFalse(self.bot.sent)

    def test_second_image_error_keeps_text_and_keyboard(self):
        with patch.object(cards, "week", side_effect=OSError):
            self.b.show_remaining_weather_forecast(self.msg)
        self.bot.send_media_group.assert_not_called()
        [(chat, text, opts)] = self.bot.sent
        self.assertEqual((chat, opts["message_thread_id"]), (-123456, 42))
        self.assertIn("reply_markup", opts)
        self.assertIn("пориви", text)
        self.assertIn(delivery.NOTICE, text)
        self.assertLess(len(text), 4096)

    def test_album_error_falls_back_to_single_text(self):
        self.bot.send_media_group.side_effect = RuntimeError
        self.b.send_weather_forecast()
        self.bot.send_media_group.assert_called_once()
        [(chat, text, opts)] = self.bot.sent
        self.assertEqual(chat, -123456)
        self.assertNotIn("message_thread_id", opts)
        self.assertIn("06:00", text)
        self.assertIn("21:00", text)

    def test_missing_primary_uses_met_and_caches_until_expiry(self):
        self.fetch.side_effect = ValueError
        now = self.f.fetched
        instant = now.replace(minute=0, second=0, microsecond=0).isoformat()
        props = {"meta": {"updated_at": instant}, "timeseries": [
            {"time": instant, "data": {"instant": {"details": {"air_temperature": 9, "wind_speed": 4}},
                                       "next_1_hours": {"details": {"precipitation_amount": 1.4}}}}
        ]}
        with patch.object(delivery, "_backup", delivery.TextBackup()), patch("requests.get") as get:
            get.return_value.status_code = 200
            get.return_value.headers = {}
            get.return_value.json.return_value = {"properties": props}
            for _ in range(2):
                self.b.show_remaining_weather_forecast(self.msg)
            get.assert_called_once()
            self.assertEqual(get.call_args.kwargs["params"], {"lat": 49.8246, "lon": 24.1554})
        self.assertIn("MET Norway", self.bot.sent[0][1])
        self.assertIn("1.4 мм", self.bot.sent[0][1])
        self.bot.send_media_group.assert_not_called()

    def test_both_sources_down_do_not_send_demo(self):
        self.fetch.side_effect = TimeoutError
        with patch.object(delivery._backup, "read", side_effect=TimeoutError):
            self.b.send_weather_forecast()
        self.assertEqual(self.bot.sent[0][1], delivery.NO_DATA)
        self.bot.send_media_group.assert_not_called()

    def test_precipitation_intervals_group_only_consecutive_hours(self):
        wet = [h for h in self.f.hours if h.mm]
        self.assertEqual(cards.windows(wet), "12:00–14:00, 18:00–19:00")

    def test_kyiv_spring_and_fall_use_elapsed_hours(self):
        for month, day, count in [(3, 29, 23), (10, 25, 25)]:
            start = datetime(2026, month, day, tzinfo=data.KYIV)
            self.assertEqual(len(data.ticks(start, start+timedelta(days=1))), count)

    def test_stale_model_is_rejected(self):
        with patch("requests.get") as get:
            get.return_value.json.return_value = {
                "last_run_availability_time": self.f.fetched.timestamp()-86400,
                "update_interval_seconds": 21600,
            }
            with self.assertRaises(ValueError):
                data._metadata(data.ALADIN, self.f.fetched)

    def test_hour_end_fields_and_seven_local_days(self):
        now = self.f.fetched
        start = int(data.midnight(now.date()).timestamp() // 3600)
        meta = {"chunk_time_length": 24, "last_run_availability_time": now.timestamp(),
                "data_end_time": (start+200)*3600}
        def read(job):
            model, field, n, chunk, _ = job
            values = [1 if chunk*n + i == start+24 else 0 for i in range(n)]
            return (model, field, chunk), values
        with patch.object(data, "_metadata", return_value=meta), patch.object(data, "_read", read):
            f = data._load.__wrapped__(now.date(), 0)
        self.assertEqual((f.hours[-1].mm, f.hours[-1].gust, f.hours[-1].probability), (1, 1, 1))
        self.assertEqual(f.hours[-1].wind, 0)
        self.assertEqual(len(f.days), 7)
        self.assertEqual(f.days[0].mm, 0)
        self.assertEqual(f.days[0].high, 1)
        self.assertEqual(f.days[-1].date.date(), now.date()+timedelta(days=7))

    def test_incomplete_horizon_prevents_reading_old_chunks(self):
        meta = {"chunk_time_length": 24, "data_end_time": 0}
        with patch.object(data, "_metadata", return_value=meta), patch.object(data, "_read") as read:
            with self.assertRaises(ValueError):
                data._load.__wrapped__(self.f.fetched.date(), 0)
            read.assert_not_called()

    def test_bad_cell_is_not_treated_as_dry_weather(self):
        now = self.f.fetched
        meta = {"chunk_time_length": 120, "last_run_availability_time": now.timestamp(),
                "data_end_time": now.timestamp()+10*86400}
        def bad(job):
            model, field, n, chunk, _ = job
            return (model, field, chunk), [float("nan") if field == data.MM else 0] * n
        with patch.object(data, "_metadata", return_value=meta), patch.object(data, "_read", bad):
            with self.assertRaises(ValueError):
                data._load.__wrapped__(now.date(), 0)
