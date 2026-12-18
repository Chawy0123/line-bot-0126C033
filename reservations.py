from collections import defaultdict, deque
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from heapq import heapify, heappop, heappush
import hmac
import re
import secrets
import sqlite3
from threading import RLock
from typing import NamedTuple
from uuid import uuid4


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
REMINDER_SECONDS = 60 * 60
HOLD_SECONDS = 10 * 60
PROMPT_SECONDS = 15 * 60
PHONE_STATUSES = {"booked", "waiting", "held"}
PROMPT_STATUSES = {"duplicate", "offer", "held"}


def local_now():
    return datetime.now(TAIPEI)


def clock(minutes):
    hours, remainder = divmod(minutes, 60)
    return f"{hours:02}:{remainder:02}"


def booking_time(day, start):
    return datetime.fromisoformat(f"{day}T{clock(start)}").replace(tzinfo=TAIPEI)


def time_label(timestamp):
    return datetime.fromtimestamp(timestamp, TAIPEI).strftime("%Y-%m-%d %H:%M")


def overlaps(first, second):
    return abs(first - second) < MEAL_MINUTES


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


class Entry(NamedTuple):
    code: str
    customer: str
    day: str
    start: int
    party: int
    expires: int = 0
    table_id: str | None = None
    status: str = "draft"
    phone: str | None = None
    name: str = ""
    recipient: str | None = None
    wait_order: int = 0
    reminded: int = 0

    @property
    def size(self):
        return 2 if self.party <= 2 else 4

    @property
    def queue_key(self):
        return self.day, self.start, self.size

    @property
    def arrival(self):
        return int(booking_time(self.day, self.start).timestamp())

    @property
    def booking(self):
        return Booking(self.code, self.day, self.start, self.party, self.table_id)


def free_tables(bookings, start):
    occupied = {booking.table for booking in bookings if overlaps(booking.start, start)}
    return {
        size: [table for table in tables if table not in occupied]
        for size, tables in TABLES.items()
    }


def table_for(bookings, start, party, *, legacy=False):
    available = free_tables(bookings, start)
    size = 2 if party <= 2 else 4
    candidates = available[2] + available[4] if legacy and size == 2 else available[size]
    return next(iter(candidates), None)


class ReservationIndexes:
    def __init__(self, rows):
        self.by_code = {}
        self.by_phone = defaultdict(dict)
        self.occupied = defaultdict(dict)
        self.prompts = defaultdict(dict)
        self.queues = defaultdict(deque)
        self.jobs = []
        for entry in rows:
            self.update(entry, rebuilding=True)
        heapify(self.jobs)

    def update(self, entry, *, rebuilding=False):
        old = self.by_code.get(entry.code)
        if old and old.status != entry.status:
            if old.phone and old.status in PHONE_STATUSES:
                bucket = self.by_phone[old.phone]
                bucket.pop(old.code)
                if not bucket:
                    del self.by_phone[old.phone]
            if old.status in PROMPT_STATUSES:
                self.prompts[old.customer].pop(old.code)
            if old.table_id and entry.table_id is None:
                self.occupied[old.day].pop(old.code)
        self.by_code[entry.code] = entry
        if entry.phone and entry.status in PHONE_STATUSES:
            self.by_phone[entry.phone][entry.code] = entry
        if entry.table_id:
            self.occupied[entry.day][entry.code] = entry.booking
        if entry.status in PROMPT_STATUSES:
            self.prompts[entry.customer][entry.code] = entry
        if old and old.status == entry.status:
            return
        if entry.status == "waiting":
            self.queues[entry.queue_key].append(entry.code)
        job = self.job_for(entry)
        if job:
            if rebuilding:
                self.jobs.append(job)
            else:
                heappush(self.jobs, job)

    @staticmethod
    def job_for(entry):
        if entry.status == "held":
            return entry.expires, 0, entry.code
        if entry.status == "booked" and entry.recipient and not entry.reminded:
            return entry.arrival - REMINDER_SECONDS, 1, entry.code
        return None


class BookingStore:
    FIELDS = ", ".join(Entry._fields)

    def __init__(self, path, *, simulation=False, phone_secret=b""):
        self.path = path
        self.simulation = simulation
        self.phone_secret = phone_secret
        self.lock = RLock()
        self.version = None
        self.indexes = None
        self.initialized = False

    def _initialize(self, db):
        db.execute("""
            CREATE TABLE IF NOT EXISTS bookings (
                code TEXT PRIMARY KEY, customer TEXT NOT NULL, day TEXT NOT NULL,
                start INTEGER NOT NULL, party INTEGER NOT NULL CHECK (party BETWEEN 1 AND 4),
                expires INTEGER NOT NULL, table_id TEXT, status TEXT NOT NULL DEFAULT 'draft',
                phone TEXT, name TEXT NOT NULL DEFAULT '', recipient TEXT,
                wait_order INTEGER NOT NULL DEFAULT 0, reminded INTEGER NOT NULL DEFAULT 0
            )
        """)
        columns = {row[1] for row in db.execute("PRAGMA table_info(bookings)")}
        if "status" not in columns:
            for column in (
                "status TEXT NOT NULL DEFAULT 'draft'", "phone TEXT", "name TEXT NOT NULL DEFAULT ''",
                "recipient TEXT", "wait_order INTEGER NOT NULL DEFAULT 0",
                "reminded INTEGER NOT NULL DEFAULT 0",
            ):
                db.execute(f"ALTER TABLE bookings ADD COLUMN {column}")
            db.execute("UPDATE bookings SET status = 'booked' WHERE table_id IS NOT NULL")
        db.execute("""
            CREATE TABLE IF NOT EXISTS booking_state (
                id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL,
                simulation INTEGER, now INTEGER
            )
        """)
        db.execute(
            "INSERT OR IGNORE INTO booking_state VALUES (1, 0, ?, NULL)",
            (int(self.simulation),),
        )
        db.execute("""
            CREATE TABLE IF NOT EXISTS booking_test_operator (
                id INTEGER PRIMARY KEY CHECK (id = 1), customer TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS booking_notices (
                id INTEGER PRIMARY KEY, kind TEXT NOT NULL, code TEXT NOT NULL,
                recipient TEXT NOT NULL, message TEXT NOT NULL, retry_key TEXT NOT NULL,
                next_attempt INTEGER NOT NULL, expires INTEGER NOT NULL, sent_at INTEGER,
                UNIQUE(kind, code)
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS pending_notices
            ON booking_notices(next_attempt, id) WHERE sent_at IS NULL
        """)

    @contextmanager
    def transaction(self):
        with self.lock, closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if not self.initialized:
                    self._initialize(db)
                version, simulation, simulated_now = db.execute(
                    "SELECT version, simulation, now FROM booking_state WHERE id = 1"
                ).fetchone()
                if simulation != self.simulation:
                    raise ValueError("正式與模擬模式必須使用不同的訂位資料庫。")
                if self.version != version:
                    self.indexes = ReservationIndexes(
                        Entry(*row) for row in db.execute(
                            f"SELECT {self.FIELDS} FROM bookings ORDER BY wait_order"
                        )
                    )
                now = (
                    int(local_now().timestamp()) if simulated_now is None else simulated_now
                )
                changes = db.total_changes
                yield db, now, version
                if db.total_changes != changes:
                    version += 1
                    db.execute("UPDATE booking_state SET version = ? WHERE id = 1", (version,))
                db.commit()
            except BaseException:
                self.version = None
                self.initialized = False
                raise
            self.version = version
            self.initialized = True

    def _save(self, db, entry):
        assignments = ", ".join(f"{field} = excluded.{field}" for field in Entry._fields[1:])
        placeholders = ", ".join("?" for _ in entry)
        db.execute(f"""
            INSERT INTO bookings ({self.FIELDS}) VALUES ({placeholders})
            ON CONFLICT(code) DO UPDATE SET {assignments}
        """, entry)
        self.indexes.update(entry)
        return entry

    def _code(self, prefix):
        while True:
            code = prefix + secrets.token_hex(5).upper()
            if code not in self.indexes.by_code:
                return code

    def phone_key(self, phone):
        return hmac.digest(self.phone_secret, f"phone:{phone}".encode(), "sha256").hex()

    def _table_for(self, entry, *, legacy=False):
        occupied = self.indexes.occupied.get(entry.day, {})
        return table_for(occupied.values(), entry.start, entry.party, legacy=legacy)

    def _notice(self, db, entry, kind, message, now, expires):
        if entry.recipient:
            db.execute("""
                INSERT OR IGNORE INTO booking_notices
                (kind, code, recipient, message, retry_key, next_attempt, expires)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (kind, entry.code, entry.recipient, message, str(uuid4()), now, expires))

    def _finish(self, db, entry, table):
        return self._save(db, entry._replace(
            code=entry.code if entry.status == "draft" else self._code("R"),
            status="booked", expires=0, table_id=table,
        ))

    def _queue_entries(self, key, now):
        return [
            entry for code in self.indexes.queues.get(key, ())
            if (entry := self.indexes.by_code[code]).status == "waiting" and entry.arrival > now
        ]

    def _promote(self, db, released, now):
        size = released.booking.table_size
        day = released.day
        while True:
            candidates = []
            occupied = self.indexes.occupied.get(day, {}).values()
            for start in START_TIMES:
                if not overlaps(start, released.start):
                    continue
                key = day, start, size
                queue = self.indexes.queues.get(key)
                if not queue:
                    continue
                while queue:
                    head = self.indexes.by_code[queue[0]]
                    if head.status == "waiting" and head.arrival > now:
                        break
                    queue.popleft()
                    if head.status == "waiting":
                        self._save(db, head._replace(status="expired"))
                if queue and released.table_id in free_tables(occupied, start)[size]:
                    candidates.append(head)
            if not candidates:
                return
            first = min(candidates, key=lambda entry: entry.wait_order)
            self.indexes.queues[first.queue_key].popleft()
            held = self._save(db, first._replace(
                status="held", table_id=released.table_id, expires=min(now + HOLD_SECONDS, first.arrival),
            ))
            self._notice(
                db, held, "hold",
                f"候補遞補｜{held.name} {held.code}\n{held.day} {clock(held.start)} 有空位，"
                f"已保留 {held.size} 人桌 {held.table_id}。\n請在 10 分鐘內回覆「確認」，"
                f"可回覆「放棄」。截止 {time_label(held.expires)}。",
                now, held.expires,
            )

    def _release(self, db, entry, status, now):
        self._save(db, entry._replace(status=status, table_id=None))
        if entry.status == "held":
            message = "已放棄保留" if status == "cancelled" else "保留已逾時"
            self._notice(db, entry, "release", f"{message}｜{entry.name} {entry.code}", now, now + 3600)
        if entry.table_id:
            self._promote(db, entry, now)

    def _run_due(self, db, now):
        jobs = self.indexes.jobs
        while jobs and jobs[0][0] <= now:
            job = heappop(jobs)
            _, kind, code = job
            entry = self.indexes.by_code[code]
            # Cancellation and hold confirmation invalidate their old jobs.
            if job != self.indexes.job_for(entry):
                continue
            if kind == 0:
                self._release(db, entry, "expired", now)
            else:
                if now < entry.arrival:
                    self._notice(
                        db, entry, "reminder",
                        f"用餐提醒｜{entry.name} {code}\n{entry.day} {entry.booking.period}｜"
                        f"{entry.party} 人｜{entry.booking.table_size} 人桌 {entry.table_id}",
                        now, entry.arrival,
                    )
                self._save(db, entry._replace(reminded=1))

    def _book_or_offer(self, db, entry, now):
        table = self._table_for(entry)
        if table:
            if entry.status == "duplicate":
                self._save(db, entry._replace(status="closed"))
            return "booked", self._finish(db, entry, table)
        offer = entry._replace(status="offer", expires=min(now + PROMPT_SECONDS, entry.arrival))
        return "full", self._save(db, offer)

    def request(self, customer, day, start, party, name, phone, recipient):
        with self.transaction() as (db, now, _):
            self._run_due(db, now)
            entry = Entry(self._code("D"), customer, day, start, party, status="request",
                          phone=self.phone_key(phone), name=name, recipient=recipient)
            if entry.arrival <= now:
                return "past", None
            matches = [
                item for item in self.indexes.by_phone.get(entry.phone, {}).values()
                if item.day == day and (
                    (item.status == "booked" and overlaps(start, item.start))
                    or (item.status in {"waiting", "held"} and start == item.start)
                )
            ]
            if matches:
                self._save(db, entry._replace(status="duplicate", expires=min(now + PROMPT_SECONDS, entry.arrival)))
                # Show details only to the LINE account that created each matching entry.
                return "duplicate", (entry, [item for item in matches if item.customer == customer])
            return self._book_or_offer(db, entry, now)

    def _eligible_prompts(self, customer, statuses, now, code=None):
        return [
            entry for entry in self.indexes.prompts.get(customer, {}).values()
            if entry.status in statuses and entry.expires > now
            and (code is None or entry.code == code)
        ]

    def join(self, customer):
        with self.transaction() as (db, now, version):
            self._run_due(db, now)
            offers = self._eligible_prompts(customer, {"offer"}, now)
            if not offers:
                return "missing", None
            offer = offers[-1]
            self._save(db, offer._replace(status="closed"))
            table = self._table_for(offer)
            if table:
                return "booked", self._finish(db, offer, table)
            waiting = self._save(db, offer._replace(
                code=self._code("W"), status="waiting", expires=0, wait_order=version + 1,
            ))
            return "waiting", (waiting, len(self._queue_entries(waiting.queue_key, now)))

    def resolve(self, customer, action, code=None):
        with self.transaction() as (db, now, _):
            self._run_due(db, now)
            statuses = {"held", "duplicate"} if action == "確認" else (
                {"held"} if action == "放棄" else {"duplicate", "offer"}
            )
            prompts = self._eligible_prompts(customer, statuses, now, code)
            if not prompts:
                return "missing", None
            if len(prompts) > 1:
                return "ambiguous", prompts
            entry = prompts[0]
            if action != "確認":
                self._release(db, entry, "cancelled", now)
                return "cancelled", entry
            if entry.status == "held":
                self._save(db, entry._replace(status="promoted", table_id=None))
                return "booked", self._finish(db, entry, entry.table_id)
            return self._book_or_offer(db, entry, now)

    def lookup(self, customer, *, code=None, phone=None):
        with self.transaction() as (db, now, _):
            self._run_due(db, now)
            if code is not None:
                entry = self.indexes.by_code.get(code)
                entries = [entry] if entry and entry.status in PHONE_STATUSES | {
                    "cancelled", "promoted", "expired"
                } and not re.fullmatch(r"D[A-F0-9]{10}", code) else []
            else:
                entries = self.indexes.by_phone.get(self.phone_key(phone), {}).values()
            return [
                (entry, self._rank(entry, now)) for entry in entries if entry.customer == customer
            ]

    def _rank(self, entry, now):
        if entry.status == "waiting":
            return next(
                (rank for rank, item in enumerate(self._queue_entries(entry.queue_key, now), 1)
                 if item.code == entry.code), None,
            )
        return None

    def cancel(self, customer, code):
        with self.transaction() as (db, now, _):
            self._run_due(db, now)
            entry = self.indexes.by_code.get(code)
            if not entry or entry.customer != customer:
                return "missing"
            if entry.status == "cancelled" and not re.fullmatch(r"D[A-F0-9]{10}", code):
                return "already"
            if entry.status not in PHONE_STATUSES or entry.arrival <= now:
                return "closed"
            self._release(db, entry, "cancelled", now)
            return "cancelled"

    def now(self):
        with self.transaction() as (_, now, __):
            return datetime.fromtimestamp(now, TAIPEI)

    def test_operator(self):
        with self.transaction() as (db, _, __):
            row = db.execute("SELECT customer FROM booking_test_operator WHERE id = 1").fetchone()
            return row[0] if row else None

    def pair_test_operator(self, customer):
        with self.transaction() as (db, _, __):
            db.execute("INSERT OR IGNORE INTO booking_test_operator VALUES (1, ?)", (customer,))
            return db.execute("SELECT customer FROM booking_test_operator WHERE id = 1").fetchone()[0] == customer

    def set_time(self, moment):
        if not self.simulation:
            raise ValueError("模擬時間只在測試模式開放。")
        target = int(moment.timestamp())
        with self.transaction() as (db, now, _):
            previous = db.execute("SELECT now FROM booking_state WHERE id = 1").fetchone()[0]
            if previous is not None and target < now:
                raise ValueError("模擬時間只可向前調整。")
            db.execute("UPDATE booking_state SET now = ? WHERE id = 1", (target,))
            self._run_due(db, target)

    def tick(self):
        with self.transaction() as (db, now, _):
            self._run_due(db, now)

    def deliver(self, send):
        """Drain due notices under the same write lock used by cancellation."""
        for _ in range(30):
            with self.transaction() as (db, now, _):
                row = db.execute("""
                    SELECT id, kind, code, recipient, message, retry_key, expires
                    FROM booking_notices WHERE sent_at IS NULL AND next_attempt <= ?
                    ORDER BY next_attempt, id LIMIT 1
                """, (now,)).fetchone()
                if not row:
                    return
                notice_id, kind, code, recipient, message, retry_key, expires = row
                entry = self.indexes.by_code[code]
                valid = kind == "release" or entry.status == {"hold": "held", "reminder": "booked"}[kind]
                if not valid or now >= expires:
                    db.execute("DELETE FROM booking_notices WHERE id = ?", (notice_id,))
                    continue
                if send(recipient, message, retry_key):
                    db.execute("UPDATE booking_notices SET sent_at = ? WHERE id = ?", (now, notice_id))
                else:
                    db.execute(
                        "UPDATE booking_notices SET next_attempt = ? WHERE id = ?", (now + 60, notice_id),
                    )

    def dashboard(self, day):
        with self.transaction() as (db, now, _):
            self._run_due(db, now)
            occupied = list(self.indexes.occupied.get(day, {}).values())
            occupied.sort(key=lambda b: (b.start, b.table))
            confirmed, held = [], []
            for booking in occupied:
                entry = self.indexes.by_code[booking.code]
                if entry.status == "booked":
                    confirmed.append(booking)
                else:
                    held.append((booking, self._public_alias(entry), time_label(entry.expires)))
            slots = []
            waiting = []
            for start in START_TIMES:
                tables = free_tables(occupied, start)
                slots.append(Slot(clock(start), len(tables[2]), len(tables[4])))
                for size in TABLES:
                    for rank, entry in enumerate(self._queue_entries((day, start, size), now), 1):
                        waiting.append((clock(start), size, rank, self._public_alias(entry)))
            notices = []
            if self.simulation:
                notices = [
                    (time_label(sent_at), message)
                    for sent_at, message in db.execute("""
                        SELECT n.sent_at, n.message FROM booking_notices n
                        JOIN bookings b ON b.code = n.code
                        WHERE b.day = ? AND n.sent_at IS NOT NULL ORDER BY n.id
                    """, (day,))
                ]
            return confirmed, slots, held, waiting, notices

    def _public_alias(self, entry):
        if self.simulation and entry.name in {f"測試{i:02}" for i in range(1, 10)}:
            return "P" + entry.name[-2:]
        return "候補顧客"

    def day_view(self, day):
        return self.dashboard(day)[:2]

    # The original 11/27 text command retains its confirmation and table rules.
    def propose(self, customer, day, start, party, recipient=None):
        with self.transaction() as (db, now, _):
            self._run_due(db, now)
            entry = Entry(self._code(""), customer, day, start, party,
                          expires=now + PROMPT_SECONDS, recipient=recipient)
            if self._table_for(entry, legacy=True) is None:
                choices = [
                    clock(slot) for slot in START_TIMES if slot != start
                    and booking_time(day, slot).timestamp() > now
                    and self._table_for(entry._replace(start=slot), legacy=True)
                ]
                return None, choices[:3]
            self._save(db, entry)
            return entry.code, []

    def confirm(self, customer, code):
        with self.transaction() as (db, now, _):
            self._run_due(db, now)
            entry = self.indexes.by_code.get(code)
            if entry is None or entry.customer != customer:
                return "expired", None
            if entry.status == "booked":
                return "booked", entry.booking
            if entry.status != "draft" or entry.expires <= now or entry.arrival <= now:
                return "expired", None
            table = self._table_for(entry, legacy=True)
            if table is None:
                return "full", None
            return "booked", self._finish(db, entry, table).booking
BOOKING_FORMAT = re.compile(
    r"訂位\s+([0-9]{4}[-/][0-9]{2}[-/][0-9]{2}|[0-9]{1,2}/[0-9]{1,2})"
    r"\s+([0-9]{2}):([0-9]{2})\s+([0-9]{1,3})\s*人?(?:\s+(.+))?"
)
CONFIRM_FORMAT = re.compile(r"確認訂位\s+([0-9A-F]{10})", re.IGNORECASE)
PHONE_FORMAT = re.compile(r"09[0-9]{8}|\+8869[0-9]{8}")
CODE_FORMAT = re.compile(r"(?:[RWD][A-Z0-9]{4,16}|[0-9A-F]{10})")
BOOKING_HOURS = "營業時間 11:30～14:30、17:00～20:00｜用餐 90 分鐘，最晚入座 13:00／18:30。"


def normalize_phone(text):
    phone = text.replace("-", "")
    if PHONE_FORMAT.fullmatch(phone):
        return "0" + phone[4:] if phone.startswith("+886") else phone
    return None


def format_booking(entry, heading="訂位成功"):
    booking = entry.booking if isinstance(entry, Entry) else entry
    name = f"{entry.name}｜" if isinstance(entry, Entry) and entry.name else ""
    return (
        f"{heading}｜{booking.code}\n{name}{booking.day} {booking.period}\n"
        f"{booking.party} 人｜{booking.table_size} 人桌 {booking.table}"
    )


def full_reply(entry):
    return (
        f"客滿｜{entry.day} {clock(entry.start)} 的 {entry.size} 人桌已滿。"
        "\n要登記候補嗎？請在 15 分鐘內回覆「候補」。"
    )


def entry_reply(entry, rank):
    match entry.status:
        case "booked":
            return format_booking(entry, "訂位資料")
        case "waiting" if rank:
            return (
                f"候補資料｜{entry.code}\n{entry.name}｜{entry.day} {clock(entry.start)}｜"
                f"{entry.size} 人桌，第 {rank} 位"
            )
        case "held":
            return f"保留中｜{entry.code}\n{entry.name}｜桌位 {entry.table_id}｜截止 {time_label(entry.expires)}"
        case "promoted":
            return f"已遞補｜{entry.code}"
        case "cancelled":
            return f"已取消｜{entry.code}"
        case _:
            return f"已逾時｜{entry.code}"


def _booking_request(text, customer, recipient, store):
    match = BOOKING_FORMAT.fullmatch(text)
    now = store.now()
    if not match:
        example_day = (now.date() + timedelta(days=1)).isoformat()
        return (
            f"請依格式輸入：訂位 {example_day} 12:00 2 姓名 手機\n"
            f"依序輸入日期、時間、人數（1～4 人）、姓名與手機。\n{BOOKING_HOURS}"
        )
    raw_day, hours, minutes, party, contact = match.groups()
    try:
        parts = raw_day.replace("/", "-").split("-")
        if len(parts) == 2:
            parts.insert(0, str(now.year))
        day = date(*map(int, parts)).isoformat()
    except ValueError:
        return "請輸入有效日期，格式為 YYYY-MM-DD。"
    start = int(hours) * 60 + int(minutes)
    if int(hours) > 23 or int(minutes) > 59:
        return "請輸入有效時間，格式為 HH:MM。"
    if not any(opening <= start <= last for (opening, _), last in zip(OPENING_HOURS, LAST_ENTRY)):
        return f"此時段無法訂位。{BOOKING_HOURS}"
    if start not in START_TIMES:
        return "每 30 分鐘開放入座，請選整點或半點。"
    if booking_time(day, start) <= now:
        return "訂位時間已過，請選擇未來的日期與時段。"
    if not 1 <= int(party) <= 4:
        return "目前每筆訂位接受 1～4 人。"
    if contact:
        name_phone = contact.rsplit(maxsplit=1)
        if len(name_phone) != 2 or len(name_phone[0]) > 40 or not (phone := normalize_phone(name_phone[1])):
            return "請提供 40 字以內的姓名與有效手機號碼，並以空格分隔。"
        name = name_phone[0]
        if store.simulation and not any(
            (name, phone) == (f"測試{i:02}", f"0900000{i:03}") for i in range(1, 10)
        ):
            return "作業測試請使用 P01～P09 的指定假姓名與手機。"
        status, result = store.request(customer, day, start, int(party), name, phone, recipient)
        if status == "duplicate":
            entry, matches = result
            descriptions = [
                f"{clock(item.start)}（{item.code}，{item.party} 人，"
                f"{'已訂位' if item.status == 'booked' else '候補中'}）"
                for item in matches[:5]
            ]
            detail = "、".join(descriptions) or "已有重疊的訂位或候補"
            return (
                f"這支電話在 {day} {detail}，與這次 {clock(start)} 重疊，請問是重複訂位嗎？\n"
                f"15 分鐘內可回覆「確認」或「取消」。指令代碼 {entry.code}。"
            )
        if status == "full":
            return full_reply(result)
        if status == "past":
            return "訂位時間已過，請選擇未來的日期與時段。"
        return format_booking(result)

    code, alternatives = store.propose(customer, day, start, int(party), recipient)
    if code is None:
        suggestion = f"同日可改訂 {'、'.join(alternatives)}。" if alternatives else "請試試其他日期。"
        return (
            f"客滿｜{day} {clock(start)} 的 {party} 人訂位已無適用桌型。\n"
            f"如要候補，請以「訂位 日期 時間 人數 姓名 手機」輸入資料。\n{suggestion}"
        )
    return (
        f"請確認訂位資料\n{day} {clock(start)}～{clock(start + MEAL_MINUTES)}｜{party} 人\n"
        f"請於 15 分鐘內回覆：確認訂位 {code}\n確認時才會保留桌位。"
    )


def booking_reply(text, customer, store, *, recipient=None, clock_allowed=False):
    """Return None for messages handled by the other LINE bot features."""
    if not re.match(r"^(確認訂位|訂位|候補|查詢|取消|確認|放棄|設定時間|模擬時間)(?:\s|$)", text):
        return None
    if not customer:
        return "請在餐廳 LINE 的一對一聊天室操作訂位。"
    parts = text.split(maxsplit=1)
    command = parts[0]
    argument = parts[1] if len(parts) == 2 else ""
    code = argument.upper()
    if command in {"設定時間", "模擬時間"}:
        if not store.simulation or not clock_allowed:
            return "模擬時間只提供給授權測試帳號。"
        try:
            if command == "設定時間":
                moment = datetime.strptime(argument, "%Y-%m-%d %H:%M").replace(tzinfo=TAIPEI)
                store.set_time(moment)
            elif argument:
                raise ValueError()
        except ValueError as error:
            return str(error) if str(error) == "模擬時間只可向前調整。" else (
                "請使用「設定時間 YYYY-MM-DD HH:MM」。"
            )
        return f"目前模擬時間｜{store.now():%Y-%m-%d %H:%M}"
    if command == "訂位":
        return _booking_request(text, customer, recipient, store)
    if command == "確認訂位":
        match = CONFIRM_FORMAT.fullmatch(text)
        if not match:
            return "請使用機器人給你的完整確認指令。"
        status, booking = store.confirm(customer, match[1].upper())
        if status == "booked":
            return format_booking(booking)
        if status == "full":
            return "這個時段的適用桌型已客滿，請重新輸入訂位指令，選擇其他時段。"
        return "找不到可確認的訂位，或確認時間已逾期。請重新輸入訂位指令。"
    if command == "查詢":
        phone = normalize_phone(argument)
        if phone:
            matches = store.lookup(customer, phone=phone)
        elif CODE_FORMAT.fullmatch(code):
            matches = store.lookup(customer, code=code)
        else:
            return "請輸入「查詢 訂位編號」、「查詢 候補編號」或「查詢 手機」。"
        if not matches:
            return "查無此訂位或候補。"
        shown = "\n\n".join(entry_reply(entry, rank) for entry, rank in matches[:30])
        return shown if len(matches) <= 30 else shown + "\n\n其餘資料可用編號查詢。"
    if command == "候補":
        status, result = store.join(customer)
        if status == "waiting":
            entry, rank = result
            return (
                f"已登記候補｜{entry.code}\n{entry.name}｜{entry.day} {clock(entry.start)}｜"
                f"{entry.size} 人桌，目前第 {rank} 位"
            )
        if status == "booked":
            return format_booking(result)
        return "找不到可登記的候補，請先輸入訂位資料。"
    if command == "取消" and code and not re.fullmatch(r"D[A-F0-9]{10}", code):
        if not CODE_FORMAT.fullmatch(code):
            return "請輸入「取消 訂位編號」或「取消 候補編號」。"
        status = store.cancel(customer, code)
        return {
            "cancelled": f"已取消｜{code}",
            "already": f"這筆已取消｜{code}",
            "missing": "查無此訂位或候補。",
            "closed": "這筆訂位或候補目前無法取消。",
        }[status]
    status, result = store.resolve(customer, command, code or None)
    if status == "booked":
        return format_booking(result)
    if status == "full":
        return full_reply(result)
    if status == "ambiguous":
        choices = "、".join(f"{command} {entry.code}" for entry in result)
        return f"有多筆等待操作，請附上編號：{choices}"
    if status == "cancelled":
        return "已放棄這次保留。" if command == "放棄" else "已取消本次申請，原本的訂位及候補保留。"
    return "沒有等待處理的申請，或確認時間已逾期。"
