"""Determine when a registered work is eligible for comment monitoring."""
import sqlite3
import time
from contextlib import contextmanager

HOUR = 3600
DAY = 24 * HOUR
BEIJING_OFFSET = 8 * HOUR
QUIET_END = 9 * HOUR
MATURE_AGE = 48 * HOUR
MATURITY_SLOTS = (9 * HOUR, 15 * HOUR)


def resume_after_quiet_hours(timestamp):
    """Return the same time, or 09:00 Beijing time on that day."""
    second_of_day = (timestamp + BEIJING_OFFSET) % DAY
    return timestamp + max(0, QUIET_END - second_of_day)


def next_monitor_time(published_at, last_run_at=None):
    """Return the earliest next run; the first run starts six hours after publication."""
    published_at = int(published_at)
    if published_at <= 0:
        raise ValueError('作品发布时间无效')
    first = published_at + 6 * HOUR
    if last_run_at is None:
        return resume_after_quiet_hours(first)
    last_run_at = int(last_run_at)
    if last_run_at < first:
        return resume_after_quiet_hours(first)
    if last_run_at < published_at + 12 * HOUR:
        return resume_after_quiet_hours(last_run_at + HOUR)
    return resume_after_quiet_hours(last_run_at + 6 * HOUR)


def due_for_monitoring(published_at, now, last_run_at=None):
    now = int(now)
    return now == resume_after_quiet_hours(now) and now >= next_monitor_time(published_at, last_run_at)


def mature_monitor_slot(published_at, registered_at, now, last_run_at=None):
    """Return today's latest eligible slot, collapsing missed slots into one run."""
    local_midnight = now - (now + BEIJING_OFFSET) % DAY
    earliest = max(published_at + MATURE_AGE, registered_at)
    for hour in reversed(MATURITY_SLOTS):
        slot = local_midnight + hour
        if earliest <= slot <= now and (last_run_at is None or last_run_at < slot):
            return slot
    return None


class ScheduleStore:
    def __init__(self, path):
        self.path = path
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('''CREATE TABLE IF NOT EXISTS monitor_schedule (
                platform TEXT NOT NULL, content_id TEXT NOT NULL, published_at INTEGER NOT NULL,
                chat_id TEXT NOT NULL, last_success INTEGER, lease_until INTEGER NOT NULL DEFAULT 0,
                registered_at INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(platform,content_id))''')
            if 'registered_at' not in {row[1] for row in db.execute('PRAGMA table_info(monitor_schedule)')}:
                db.execute('ALTER TABLE monitor_schedule ADD COLUMN registered_at INTEGER NOT NULL DEFAULT 0')

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def register(self, platform, content_id, published_at, chat_id, now=None):
        next_monitor_time(published_at)
        if not chat_id:
            raise ValueError('缺少群聊标识')
        with self._connect() as db:
            db.execute('''INSERT INTO monitor_schedule(platform,content_id,published_at,chat_id,registered_at)
                          VALUES(?,?,?,?,?) ON CONFLICT(platform,content_id) DO UPDATE SET
                          published_at=excluded.published_at, chat_id=excluded.chat_id''',
                       (platform,content_id,int(published_at),chat_id,int(time.time() if now is None else now)))

    def claim_due(self, now=None):
        now=int(time.time() if now is None else now)
        if now != resume_after_quiet_hours(now):
            return []
        with self._connect() as db:
            db.row_factory=sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            rows=db.execute('SELECT * FROM monitor_schedule WHERE lease_until<=?',(now,)).fetchall()
            selected=[]
            for row in rows:
                mature = row['platform'] == 'channels' and now >= row['published_at'] + MATURE_AGE
                slot = mature_monitor_slot(row['published_at'], row['registered_at'], now, row['last_success']) if mature else None
                due = slot is not None if mature else due_for_monitoring(row['published_at'], now, row['last_success'])
                if due:
                    db.execute('UPDATE monitor_schedule SET lease_until=? WHERE platform=? AND content_id=?',
                               (now+1800,row['platform'],row['content_id']))
                    selected.append({**dict(row), 'scheduled_at': slot})
            return selected

    def complete(self, platform, content_id, success, now=None, *, scheduled_at=None):
        now=int(time.time() if now is None else now)
        with self._connect() as db:
            if success:
                db.execute('UPDATE monitor_schedule SET last_success=?,lease_until=0 WHERE platform=? AND content_id=?',
                           (now if scheduled_at is None else scheduled_at,platform,content_id))
            else:
                db.execute('UPDATE monitor_schedule SET lease_until=? WHERE platform=? AND content_id=?',
                           (now+300,platform,content_id))
