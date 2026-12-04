from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import re
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from test_meeting import app, webhook
from reservations import BookingStore, local_now


class ReservationTest(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = BookingStore(temporary.name + "/bookings.sqlite3")
        store_patch = patch("app.booking_store", self.store)
        store_patch.start()
        self.addCleanup(store_patch.stop)
        self.day = (local_now().date() + timedelta(days=1)).isoformat()
        self.next_day = (date.fromisoformat(self.day) + timedelta(days=1)).isoformat()
        reply_patch = patch("app.line_bot_api.reply_message")
        self.reply = reply_patch.start()
        self.addCleanup(reply_patch.stop)

    def send(self, text):
        self.assertEqual(webhook(text).status_code, 200)
        return self.reply.call_args.args[1].text

    def request_booking(self, party, time="11:30"):
        prompt = self.send(f"訂位 {self.day} {time} {party}人")
        return re.search(r"確認訂位 [A-Z0-9]+", prompt).group()

    def test_webhook_confirmation_updates_only_the_selected_day(self):
        command = self.request_booking(2)
        self.assertEqual(len(self.store.day_view(self.day)[0]), 0)
        answer = self.send(command)
        self.assertIn("訂位成功", answer)
        self.assertIn("2 人桌", answer)
        self.assertEqual(self.send(command), answer)
        self.assertEqual(len(self.store.day_view(self.day)[0]), 1)
        other = self.send(f"訂位 {self.next_day} 17:00 3")
        self.assertIn("訂位成功", self.send(re.search(r"確認訂位 [A-Z0-9]+", other).group()))
        client = app.test_client()
        first_html = client.get("/reservations", query_string={"date": self.day}).get_data(as_text=True)
        next_html = client.get("/reservations", query_string={"date": self.next_day}).get_data(as_text=True)
        self.assertIn("S01", first_html)
        self.assertNotIn("L01", first_html)
        self.assertIn("L01", next_html)
        self.assertNotIn("S01", next_html)
        self.assertNotIn("Utest", first_html)

    def test_validation(self):
        for time in ["11:00", "14:00", "14:30", "16:30", "20:00"]:
            self.assertIn("營業時間", self.send(f"訂位 {self.day} {time} 2"))
        self.assertIn("每 30 分鐘", self.send(f"訂位 {self.day} 11:45 2"))
        self.assertIn("有效日期", self.send("訂位 2026-02-30 11:30 2"))
        self.assertIn("1～4 人", self.send(f"訂位 {self.day} 11:30 5"))

    def test_six_tables_overlap_and_other_table_type_stays_available(self):
        for _ in range(6):
            self.assertIn("4 人桌", self.send(self.request_booking(4)))
        self.assertIn("客滿", self.send(f"訂位 {self.day} 12:00 4"))
        self.assertIn("2 人桌", self.send(self.request_booking(2, "12:00")))
        self.assertIn("4 人桌", self.send(self.request_booking(4, "13:00")))
        _, slots = self.store.day_view(self.day)
        noon = next(slot for slot in slots if slot.time == "12:00")
        self.assertEqual((noon.small, noon.large), (5, 0))

    def test_concurrent_confirmations_never_allocate_a_seventh_large_table(self):
        codes = [self.store.propose(f"customer-{i}", self.day, 690, 4)[0] for i in range(8)]
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(
                lambda pair: self.store.confirm(f"customer-{pair[0]}", pair[1]),
                enumerate(codes),
            ))
        self.assertEqual(sum(status == "booked" for status, _ in results), 6)
        self.assertEqual(sum(status == "full" for status, _ in results), 2)
        self.assertEqual(len({booking.table for status, booking in results if status == "booked"}), 6)
