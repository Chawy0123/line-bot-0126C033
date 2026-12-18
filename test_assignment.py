"""Run the assignment scenarios with a fresh SQLite file and signed LINE events."""
from contextlib import closing
from datetime import datetime
import hmac
import json
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

from test_meeting import webhook
import app as bot
from reservations import BookingStore, TAIPEI


DAY = "2026-12-24"
NEXT = "2026-12-25"
EVIDENCE = None


class AssignmentScenario(TestCase):
    def new_store(self, folder):
        return BookingStore(Path(folder) / "test.sqlite3", simulation=True, phone_secret=b"test-secret")

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = temporary.name
        self.store = self.new_store(self.folder)
        self.stack = [
            patch.object(bot, "booking_store", BookingStore(Path(self.folder) / "live.sqlite3")),
            patch.object(bot, "simulation_store", self.store),
            patch.object(bot, "SIMULATION_USER", "Utest"),
            patch.object(bot, "SIMULATION_PUSH", False),
            patch.object(bot.line_bot_api, "reply_message", side_effect=self.capture_reply),
            patch.object(bot.line_bot_api, "push_message", side_effect=AssertionError("Unexpected real push")),
        ]
        for mock in self.stack:
            mock.start()
            self.addCleanup(mock.stop)
        self.trace = []
        self.cases = []
        self.client = bot.app.test_client()
        self.send("設定時間 2026-12-24 09:00")
        self.trace.clear()

    def capture_reply(self, token, message):
        self.trace.append(("bot 回覆", message.text))

    def send(self, text):
        self.trace.append(("測試輸入", text))
        self.assertEqual(webhook(text).status_code, 200)
        self.assertEqual(self.trace[-1][0], "bot 回覆")
        response = self.trace[-1][1]
        bot.run_booking_jobs()
        return response

    def book(self, number, time="18:00", party=2):
        return self.send(f"訂位 {DAY} {time} {party} 測試{number:02} 0900-000-{number:03}")

    def code(self, answer, prefix="R"):
        match = re.search(rf"\b{prefix}[A-F0-9]{{10}}\b", answer)
        self.assertIsNotNone(match, answer)
        return match.group()

    def status(self, time="18:00"):
        bookings, slots, held, waiting, notices = self.store.dashboard(DAY)
        slot = next(slot for slot in slots if slot.time == time)
        return 6 - slot.small, 6 - slot.large, bookings, held, waiting, notices

    def notifications(self, time):
        return [text for ts, text in self.status()[-1] if ts == f"{DAY} {time}"]

    def record(self, id_, goal, expected, observed, day=DAY):
        response = self.client.get("/reservations", query_string={"date": day, "simulation": 1})
        self.assertEqual(response.status_code, 200)
        self.cases.append({
            "id": id_, "day": day, "goal": goal, "expected": expected,
            "observed": observed, "trace": self.trace.copy(), "dashboard": response.get_data(as_text=True),
        })
        self.trace.clear()

    def test_official_sequence(self):
        first = self.book(1)
        p01 = self.code(first)
        self.assertIn("2 人桌 S01", first)
        self.record("T01", "依 2 人需求安排座位", "成立訂位並回覆編號、2 人桌。",
                    "訂位一覽在 18:00 顯示 2 人桌 1/6，已確認清單有 S01。")

        second = self.book(2, party=3)
        self.assertIn("4 人桌 L01", second)
        self.record("T02", "驗證 3 人使用 4 人桌", "成立訂位並分到 4 人桌。",
                    "18:00 的 4 人桌使用量為 1/6，已確認清單出現 L01（4 人桌）。")

        self.assertIn("營業時間", self.book(2, "15:00"))
        self.assertEqual(len(self.status()[2]), 2)
        self.record("T03", "拒絕 15:00 的訂位", "說明營業時間，維持原訂位數。",
                    "已確認訂位維持 2 筆，清單只有 18:00～19:30 的兩筆。")

        other = {i: self.code(self.book(i)) for i in range(3, 8)}
        cancelled = other[3]
        self.assertEqual(self.status()[:2], (6, 1))
        self.record("T04", "以 P03～P07 補滿 18:00 的 2 人桌", "2 人桌使用量達六張。",
                    "18:00 顯示 2 人桌 6/6 · 滿、4 人桌 1/6，S01～S06 都有訂位。")

        self.assertIn("要登記候補嗎", self.book(8))
        p08_reply = self.send("候補")
        p08_wait = self.code(p08_reply, "W")
        self.assertIn("第 1 位", p08_reply)
        self.record("T05", "滿桌時讓 P08 自行登記候補", "詢問是否候補，接受後排第一。",
                    "候補區顯示 18:00、2 人桌、P08 第 1 位。")

        self.assertIn("客滿", self.book(9))
        p09_reply = self.send("候補")
        self.assertIn("第 2 位", p09_reply)
        p09 = self.code(p09_reply, "W")
        self.record("T06", "把第二位候補 P09 加到尾端", "P09 第 2 位，P08 保持第 1 位。",
                    "候補區依序列出 P08 第 1 位及 P09 第 2 位。")

        self.assertIn("第 2 位", self.send(f"查詢 {p09}"))
        self.record("T07", "用 W 編號查 P09 的候補順位", "查到同號的候補並顯示第二位。",
                    "bot 回覆 P09 的候補資料，頁面上 P09 也排第 2 位。")

        answer = self.send(f"查詢 {cancelled}")
        self.assertIn("測試03", answer)
        self.assertIn("2 人桌 S02", answer)
        self.record("T08", "用 X 編號查 P03 的訂位", "直接找到 P03 的日期、時段、人數及桌位。",
                    "訂位一覽仍有 18:00～19:30 的 S02。")

        self.assertIn(p01, self.send("查詢 0900-000-001"))
        self.record("T09", "用指定假電話查 P01", "回傳 P01 的已確認訂位。",
                    "bot 的訂位編號與 T01 相同，頁面 S01 的時段為 18:00～19:30。")

        self.assertIn("查無此訂位", self.send("查詢 R9999"))
        self.assertEqual(len(self.status()[2]), 7)
        self.record("T10", "查詢不存在的 R9999", "提示查無資料，原訂位無變動。",
                    "已確認訂位維持 7 筆。")

        prompt = self.book(1, "18:30", 4)
        self.assertIn(p01, prompt)
        self.assertIn("重複訂位嗎", prompt)
        self.assertEqual(self.status("18:30")[:2], (6, 1))
        self.assertIn("已取消本次申請", self.send("取消"))
        self.assertEqual(self.status("18:30")[:2], (6, 1))
        self.record("T11", "遇到重疊訂位時拒絕第二筆", "提示 P01 的原訂位，取消後桌數維持。",
                    "18:30 的 4 人桌維持 1/6，原訂位仍在 S01。截圖為回覆取消後。")

        self.assertIn(p01, self.book(1, "18:30", 4))
        self.assertEqual(self.status("18:30")[1], 1)
        late = self.send("確認")
        p01_late = self.code(late)
        self.assertIn("4 人桌 L02", late)
        self.assertEqual(self.status("18:30")[1], 2)
        self.record("T12", "重疊訂位經本人確認後成立", "確認前不占位，確認後新增 18:30 的 4 人桌。",
                    "18:30 的 4 人桌由 1/6 變為 2/6，清單新增 18:30～20:00 的 L02。")

        noon = self.book(1, "12:00")
        p01_noon = self.code(noon)
        self.assertIn("訂位成功", noon)
        self.assertNotIn("重複", noon)
        self.record("T13", "同電話但午晚餐時段不重疊", "直接建立午餐訂位。",
                    "已確認清單新增 12:00～13:30 的 S01，晚餐同一桌仍可使用。")

        self.assertIn("已取消", self.send(f"取消 {cancelled}"))
        self.assertEqual(self.status()[4], [("18:00", 2, 1, "P09")])
        self.assertEqual(self.status()[3][0][1], "P08")
        hold = self.notifications("09:00")
        self.assertEqual(len(hold), 1)
        self.assertIn(p08_wait, hold[0])
        self.trace.append(("模擬推播", hold[0]))
        p08 = self.code(self.send("確認"))
        self.assertEqual(self.status()[3], [])
        self.record("T14", "取消 X 並驗證加分版候補遞補", "P08 收到 10 分鐘保留通知，確認後取得訂位。",
                    "P08 確認後接手 S02，保留區清空，18:00 的 2 人桌維持 6/6。")

        self.assertIn("第 1 位", self.send(f"查詢 {p09}"))
        self.assertEqual(self.status()[:2], (6, 2))
        self.record("T15", "確認下一位 P09 往前一格", "P09 改排第一，2 人桌仍為六張。",
                    "18:00 仍是 2 人桌 6/6 · 滿，候補區只剩 P09 第 1 位。")

        self.send(f"設定時間 {DAY} 11:00")
        pushes = self.notifications("11:00")
        self.assertEqual(len(pushes), 1)
        self.assertIn(p01_noon, pushes[0])
        self.trace.extend(("模擬推播", item) for item in pushes)
        self.record("T16", "把時間推到 11:00，確認堆積先取午餐", "只出現 T13 的用餐提醒。",
                    "頁首顯示 2026-12-24 11:00。本步只有一筆用餐提醒，內容為 12:00～13:30。")

        self.send(f"設定時間 {DAY} 17:00")
        pushes = self.notifications("17:00")
        self.assertEqual(len(pushes), 7)
        self.assertEqual({self.code(item) for item in pushes}, {p01, self.code(second), p08, *(other[i] for i in range(4, 8))})
        self.trace.extend(("模擬推播", item) for item in pushes)
        self.record("T17", "發送 18:00 的有效提醒，略過已取消和等待中的項目",
                    "提醒 P01、P02、P04～P08，省略 X、P09 及 18:30 的追加訂位。",
                    f"頁首顯示 17:00，本步共 7 筆。遞補成功的 P08（{p08}）有通知。"
                    f"已取消的 X（{cancelled}）、P09 及 18:30 的訂位皆沒有出現在本步紀錄。")

        self.send(f"設定時間 {DAY} 17:30")
        pushes = self.notifications("17:30")
        self.assertEqual(len(pushes), 1)
        self.assertIn(p01_late, pushes[0])
        self.trace.extend(("模擬推播", item) for item in pushes)
        self.record("T18", "驗證 18:30 的提醒在 17:30 才出現", "本步只提醒 T12 的追加訂位。",
                    "頁首顯示 17:30，本步只新增 P01 的 18:30～20:00 提醒。")

        self.assertEqual(len(self.status()[2]), 9)
        self.record("T19-1", "查看 12/24 的訂位看板", "看得到當日訂位、桌位使用量與候補名單。",
                    "日期為 2026-12-24、已確認 9 筆，18:00 的 2 人桌為 6/6，候補 P09 排第一。")
        self.assertEqual(self.store.day_view(NEXT)[0], [])
        self.record("T19-2", "切換看板到 12/25", "隔天看板沒有訂位或候補。",
                    "日期為 2026-12-25、已確認 0 筆，各時段兩種桌型皆為 0/6，頁面顯示沒有候補。", day=NEXT)

        self.assertIn("已取消", self.send(f"取消 {other[4]}"))
        pushes = self.notifications("17:30")
        self.assertEqual(len(pushes), 2)
        self.assertIn(p09, pushes[-1])
        self.trace.append(("模擬推播", pushes[-1]))
        self.assertEqual(self.status()[3][0][1], "P09")
        self.assertIn("客滿", self.book(3))
        self.record("B1", "取消 P04，檢查替 P09 保留的桌位", "P09 收到保留通知，桌位無法重複訂出。",
                    "保留區顯示 S03 保留給 P09，截止 17:40。P03 再試訂，bot 仍回覆客滿。")

        self.send(f"設定時間 {DAY} 17:41")
        pushes = self.notifications("17:41")
        self.assertEqual(len(pushes), 1)
        self.assertIn("保留已逾時", pushes[0])
        self.trace.extend(("模擬推播", item) for item in pushes)
        self.assertEqual(self.status()[:2], (5, 2))
        self.assertEqual(self.status()[3:5], ([], []))
        self.record("B2", "模擬 P09 逾時且無人候補", "通知 P09 逾時並把桌位釋回。",
                    "頁首顯示 17:41，候補及保留區皆空，18:00 的 2 人桌用量變成 5/6。")

        if EVIDENCE:
            EVIDENCE.mkdir(parents=True, exist_ok=True)
            (EVIDENCE / "results.json").write_text(json.dumps(self.cases, ensure_ascii=False), encoding="utf-8")

    def test_table_types_have_independent_queues(self):
        small = [self.code(self.book(i)) for i in range(1, 7)]
        for i in range(1, 7):
            self.assertIn("重複訂位嗎", self.book(i, party=4))
            self.code(self.send("確認"))
        self.assertIn("客滿", self.book(7))
        p07 = self.code(self.send("候補"), "W")
        self.assertIn("客滿", self.book(8, party=4))
        p08 = self.code(self.send("候補"), "W")
        self.assertIn("第 1 位", self.send(f"查詢 {p07}"))
        self.assertIn("第 1 位", self.send(f"查詢 {p08}"))
        self.assertIn("已取消", self.send(f"取消 {small[0]}"))
        self.assertIn("保留中", self.send(f"查詢 {p07}"))
        self.assertIn("第 1 位", self.send(f"查詢 {p08}"))

    def test_same_phone_waiting_and_isolation_after_restart(self):
        bookings = [self.code(self.book(i, party=4)) for i in range(1, 7)]
        self.assertIn("客滿", self.book(7, party=4))
        p07 = self.code(self.send("候補"), "W")
        self.assertIn(p07, self.book(7, party=4))
        self.assertIn("已取消本次申請", self.send("取消"))
        self.assertIn("客滿", self.book(8, party=4))
        p08 = self.code(self.send("候補"), "W")
        self.assertIn("客滿", self.book(9, party=4))
        p09 = self.code(self.send("候補"), "W")
        self.assertIn("已取消", self.send(f"取消 {p08}"))
        self.assertIn("第 2 位", self.send(f"查詢 {p09}"))
        reopened = self.new_store(self.folder)
        with patch.object(bot, "simulation_store", reopened):
            self.assertIn("已取消", self.send(f"取消 {bookings[0]}"))
            self.assertIn("保留中", self.send(f"查詢 {p07}"))
            self.assertEqual(webhook(f"設定時間 {DAY} 10:00", user_id="Uother").status_code, 200)
            self.assertEqual(self.store.now().hour, 9)
            self.assertIn("模擬時間", self.send(f"設定時間 {DAY} 09:11"))
            self.assertIn("保留中", self.send(f"查詢 {p09}"))
            self.assertIn("已放棄", self.send("放棄"))
            self.assertEqual(self.status()[1], 5)
            self.assertIn("模擬時間只可向前", self.send(f"設定時間 {DAY} 09:00"))

    def test_cancel_after_reminder_maturity_before_delivery(self):
        code = self.code(self.book(1, "12:00"))
        self.store.set_time(datetime(2026, 12, 24, 11, tzinfo=TAIPEI))
        self.assertEqual(self.store.cancel(self.owner(), code), "cancelled")
        bot.run_booking_jobs()
        self.assertEqual(self.notifications("11:00"), [])

    def test_opt_in_line_push_and_previously_accepted_retry(self):
        self.book(1, "12:00")
        self.store.set_time(datetime(2026, 12, 24, 11, tzinfo=TAIPEI))
        with patch.object(bot, "SIMULATION_PUSH", True), patch.object(bot.line_bot_api, "push_message") as push:
            error = SimpleNamespace(message="simulated API error")
            push.side_effect = bot.LineBotApiError(500, {}, error=error)
            bot.run_booking_jobs()
            self.assertEqual(self.notifications("11:00"), [])
            first_key = push.call_args.kwargs["retry_key"]
            self.store.set_time(datetime(2026, 12, 24, 11, 1, tzinfo=TAIPEI))
            push.side_effect = bot.LineBotApiError(
                409, {}, accepted_request_id="accepted-test", error=error,
            )
            bot.run_booking_jobs()
            self.assertEqual(push.call_args.args[0], "Utest")
            self.assertEqual(push.call_args.kwargs["retry_key"], first_key)
            self.assertEqual(len(self.notifications("11:01")), 1)

    def test_one_time_chat_pairing(self):
        with patch.object(bot, "SIMULATION_USER", None), patch.object(bot, "SIMULATION_PAIR_CODE", "test-code"):
            self.assertIn("授權測試帳號", self.send("模擬時間"))
            self.assertIn("正確", self.send("作業測試 wrong"))
            self.assertIn("已開啟", self.send("作業測試 test-code"))
            self.assertIn("09:00", self.send("模擬時間"))
            self.assertEqual(webhook("作業測試 test-code", user_id="Uother").status_code, 200)
            self.assertIn("正確", self.trace[-1][1])
            self.assertIn("指定假姓名", self.send(f"訂位 {DAY} 18:00 2 測試01 0900-000-009"))
            self.assertIn("訂位成功", self.book(1))
            self.assertEqual(bot.booking_store.day_view(DAY)[0], [])
            with patch.object(bot, "SIMULATION_PUSH", True), patch.object(bot.line_bot_api, "push_message") as push:
                self.send(f"設定時間 {DAY} 17:00")
                self.assertEqual(push.call_args.args[0], "Utest")
                self.assertIn("用餐提醒", push.call_args.args[1].text)

    def test_legacy_database_migration_keeps_existing_booking(self):
        legacy_path = Path(self.folder) / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy_path)) as db, db:
            db.execute("""
                CREATE TABLE bookings (code TEXT PRIMARY KEY, customer TEXT NOT NULL,
                    day TEXT NOT NULL, start INTEGER NOT NULL, party INTEGER NOT NULL,
                    expires INTEGER NOT NULL, table_id TEXT)
            """)
            db.execute("INSERT INTO bookings VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("A012345678", self.owner(), DAY, 1080, 2, 0, "S01"))
        migrated = BookingStore(legacy_path, simulation=True, phone_secret=b"test-secret")
        migrated.set_time(datetime(2026, 12, 24, 9, tzinfo=TAIPEI))
        with patch.object(bot, "simulation_store", migrated):
            self.assertIn("2 人桌 S01", self.send("查詢 A012345678"))
            self.assertIn("2 人桌 S02", self.book(1))
        self.assertEqual(migrated.lookup("other-account", code="A012345678"), [])

    @staticmethod
    def owner():
        return hmac.digest(b"test-secret", b"Utest", "sha256").hex()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--evidence":
        EVIDENCE = Path(sys.argv[2])
        sys.argv[1:] = ["AssignmentScenario.test_official_sequence"]
    main()
