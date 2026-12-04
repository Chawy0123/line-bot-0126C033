from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import re
import secrets
import sqlite3
from typing import NamedTuple


TAIPEI = timezone(timedelta(hours=8))
MEAL_MINUTES = 90
TABLES = {
    2: tuple(f"S{number:02}" for number in range(1, 7)),
    4: tuple(f"L{number:02}" for number in range(1, 7)),
}
OPENING_HOURS = ((690, 870), (1020, 1200))
LAST_ENTRY = tuple(end - MEAL_MINUTES for _, end in OPENING_HOURS)
START_TIMES = tuple(
    minute
    for (opening, _), last in zip(OPENING_HOURS, LAST_ENTRY)
    for minute in range(opening, last + 1, 30)
)


def local_now():
    return datetime.now(TAIPEI)


def clock(minutes):
    hours, remainder = divmod(minutes, 60)
    return f"{hours:02}:{remainder:02}"


def booking_time(day, start):
    return datetime.fromisoformat(f"{day}T{clock(start)}").replace(tzinfo=TAIPEI)


class Booking(NamedTuple):
    code: str
    day: str
    start: int
    party: int
    table: str

    @property
    def period(self):
        return f"{clock(self.start)}～{clock(self.start + MEAL_MINUTES)}"

    @property
    def table_size(self):
        return 2 if self.table.startswith("S") else 4


class Slot(NamedTuple):
    time: str
    small: int
    large: int


def free_tables(bookings, start):
    occupied = {
        booking.table for booking in bookings
        if abs(booking.start - start) < MEAL_MINUTES
    }
    return {
        size: [table for table in tables if table not in occupied]
        for size, tables in TABLES.items()
    }


def table_for(bookings, start, party):
    available = free_tables(bookings, start)
    candidates = available[2] + available[4] if party <= 2 else available[4]
    return next(iter(candidates), None)


class BookingStore:
    def __init__(self, path):
        self.path = path

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            db.execute("""
                CREATE TABLE IF NOT EXISTS bookings (
                    code TEXT PRIMARY KEY,
                    customer TEXT NOT NULL,
                    day TEXT NOT NULL,
                    start INTEGER NOT NULL,
                    party INTEGER NOT NULL CHECK (party BETWEEN 1 AND 4),
                    expires INTEGER NOT NULL,
                    table_id TEXT
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS by_booking_day ON bookings(day, start)")
        except sqlite3.Error:
            db.close()
            raise
        return db

    @staticmethod
    def booked(db, day):
        rows = db.execute("""
            SELECT code, day, start, party, table_id FROM bookings
            WHERE day = ? AND table_id IS NOT NULL ORDER BY start, table_id
        """, (day,))
        return [Booking(*row) for row in rows]

    def propose(self, customer, day, start, party):
        now = local_now()
        with closing(self.connect()) as db, db:
            bookings = self.booked(db, day)
            table = table_for(bookings, start, party)
            if table is None:
                choices = [
                    clock(slot) for slot in START_TIMES
                    if slot != start and booking_time(day, slot) > now
                    and table_for(bookings, slot, party)
                ]
                return None, choices[:3]

            db.execute("DELETE FROM bookings WHERE table_id IS NULL AND expires <= ?", (int(now.timestamp()),))
            code = secrets.token_hex(5).upper()
            db.execute("""
                INSERT INTO bookings (code, customer, day, start, party, expires)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (code, customer, day, start, party, int(now.timestamp()) + 900))
            return code, []

    def confirm(self, customer, code):
        with closing(self.connect()) as db, db:
            # Serialize the availability check and save across all Flask workers.
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT day, start, party, expires, table_id FROM bookings
                WHERE code = ? AND customer = ?
            """, (code, customer)).fetchone()
            if row is None:
                return "expired", None
            day, start, party, expires, table = row
            if table is not None:
                return "booked", Booking(code, day, start, party, table)
            now = local_now()
            if expires <= now.timestamp() or booking_time(day, start) <= now:
                return "expired", None
            table = table_for(self.booked(db, day), start, party)
            if table is None:
                return "full", None
            db.execute("UPDATE bookings SET table_id = ? WHERE code = ?", (table, code))
            return "booked", Booking(code, day, start, party, table)

    def day_view(self, day):
        with closing(self.connect()) as db:
            bookings = self.booked(db, day)
        slots = []
        for start in START_TIMES:
            tables = free_tables(bookings, start)
            slots.append(Slot(clock(start), len(tables[2]), len(tables[4])))
        return bookings, slots


BOOKING_FORMAT = re.compile(r"訂位\s+(\d{4}-\d{2}-\d{2})\s+(\d{2}):(\d{2})\s+(\d{1,3})\s*人?")
CONFIRM_FORMAT = re.compile(r"確認訂位\s+([0-9A-F]{10})", re.IGNORECASE)
BOOKING_HOURS = "營業時間 11:30～14:30、17:00～20:00｜用餐 90 分鐘，最晚入座 13:00／18:30。"


def booking_reply(text, customer, store):
    """Return None for messages handled by the other LINE bot features."""
    if not re.match(r"^(?:確認訂位|訂位)(?:\s|$)", text):
        return None
    if not customer:
        return "請在餐廳 LINE 的一對一聊天室操作訂位。"
    if text.startswith("確認訂位"):
        match = CONFIRM_FORMAT.fullmatch(text)
        if not match:
            return "請使用機器人給你的完整確認指令。"
        status, booking = store.confirm(customer, match[1].upper())
        if status == "full":
            return "這個時段的適用桌型已客滿，請重新輸入訂位指令，選擇其他時段。"
        if status == "expired":
            return "找不到可確認的訂位，或確認時間已逾期。請重新輸入訂位指令。"
        return (
            f"訂位成功｜{booking.code}\n{booking.day} {booking.period}\n"
            f"{booking.party} 人｜{booking.table_size} 人桌 {booking.table}"
        )

    match = BOOKING_FORMAT.fullmatch(text)
    if not match:
        example_day = (local_now().date() + timedelta(days=1)).isoformat()
        return (
            f"請依格式輸入：訂位 {example_day} 12:00 2\n"
            f"依序輸入日期、時間、人數（1～4 人）。\n{BOOKING_HOURS}"
        )
    day, hours, minutes, party = match.groups()
    try:
        date.fromisoformat(day)
    except ValueError:
        return "請輸入有效日期，格式為 YYYY-MM-DD。"
    start = int(hours) * 60 + int(minutes)
    if int(hours) > 23 or int(minutes) > 59:
        return "請輸入有效時間，格式為 HH:MM。"
    if not any(opening <= start <= last for (opening, _), last in zip(OPENING_HOURS, LAST_ENTRY)):
        return f"此時段無法訂位。{BOOKING_HOURS}"
    if start not in START_TIMES:
        return "每 30 分鐘開放入座，請選整點或半點。"
    if booking_time(day, start) <= local_now():
        return "訂位時間已過，請選擇未來的日期與時段。"
    if not 1 <= int(party) <= 4:
        return "目前每筆訂位接受 1～4 人。"
    code, alternatives = store.propose(customer, day, start, int(party))
    if code is None:
        suggestion = f"同日可改訂 {'、'.join(alternatives)}。" if alternatives else "請試試其他日期。"
        return f"客滿｜{day} {clock(start)} 的 {party} 人訂位已無適用桌型。\n{suggestion}"
    return (
        f"請確認訂位資料\n{day} {clock(start)}～{clock(start + MEAL_MINUTES)}｜{party} 人\n"
        f"請於 15 分鐘內回覆：確認訂位 {code}\n確認時才會保留桌位。"
    )
