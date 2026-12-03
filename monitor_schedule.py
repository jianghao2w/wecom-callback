"""Determine when a registered work is eligible for comment monitoring."""
import sqlite3
import time
import json
from contextlib import contextmanager

HOUR = 3600
DAY = 24 * HOUR
BEIJING_OFFSET = 8 * HOUR
QUIET_END = 9 * HOUR
MATURE_AGE = 48 * HOUR
MATURE_RUN_HOUR = 13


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
    """Return today's daily slot if the work was eligible and has not finished it."""
    local_midnight = now - (now + BEIJING_OFFSET) % DAY
    earliest = max(published_at + MATURE_AGE, registered_at)
    slot = local_midnight + MATURE_RUN_HOUR * HOUR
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
            db.execute('''CREATE TABLE IF NOT EXISTS account_works (
                content_id TEXT PRIMARY KEY, metadata TEXT NOT NULL, added_at INTEGER NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS account_sync (
                username TEXT PRIMARY KEY, last_slot INTEGER NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS account_sync_notices (
                username TEXT NOT NULL, slot INTEGER NOT NULL, added INTEGER NOT NULL,
                total INTEGER NOT NULL, PRIMARY KEY(username,slot))''')
            db.execute('''CREATE TABLE IF NOT EXISTS account_comment_media (
                content_id TEXT NOT NULL, comment_id TEXT NOT NULL, analysis TEXT NOT NULL,
                PRIMARY KEY(content_id,comment_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS official_rerun (
                content_id TEXT PRIMARY KEY, state TEXT NOT NULL, lease_until INTEGER NOT NULL DEFAULT 0)''')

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

    def last_account_sync(self, username):
        with self._connect() as db:
            row = db.execute('SELECT last_slot FROM account_sync WHERE username=?', (username,)).fetchone()
            return row[0] if row else 0

    def sync_account_works(self, username, slot, works, chat_id, now=None):
        now = int(time.time() if now is None else now)
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            prior = db.execute('SELECT last_slot FROM account_sync WHERE username=?', (username,)).fetchone()
            if prior and prior[0] >= slot:
                return 0
            added = self._register_account_works(db, works, chat_id, now)
            db.execute('''INSERT INTO account_sync VALUES(?,?) ON CONFLICT(username)
                DO UPDATE SET last_slot=excluded.last_slot''', (username, slot))
            if added:
                db.execute('INSERT INTO account_sync_notices VALUES(?,?,?,?)', (username, slot, added, len(works)))
            return added

    @staticmethod
    def _register_account_works(db, works, chat_id, now):
        added = 0
        for work in works:
            content_id, published_at = work['id'], work['create_time']
            added += db.execute('''INSERT OR IGNORE INTO monitor_schedule
                (platform,content_id,published_at,chat_id,registered_at) VALUES('channels',?,?,?,?)''',
                (content_id, published_at, chat_id, now)).rowcount
            db.execute('''INSERT INTO account_works VALUES(?,?,?) ON CONFLICT(content_id)
                DO UPDATE SET metadata=excluded.metadata''',
                (content_id, json.dumps(work, ensure_ascii=False), now))
        return added

    def sync_and_queue_missing_official(self, username, works, chat_id, now):
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM official_rerun WHERE state IN ('queued','running')").fetchone():
                return None
            added = self._register_account_works(db, works, chat_id, now)
            done = {row[0] for row in db.execute("SELECT content_id FROM official_rerun WHERE state='done'")}
            missing = [(work['id'],) for work in works if work['id'] not in done]
            db.executemany("""INSERT INTO official_rerun(content_id,state) VALUES(?,'queued')
                ON CONFLICT(content_id) DO UPDATE SET state='queued',lease_until=0""", missing)
            if added:
                db.execute('INSERT INTO account_sync_notices VALUES(?,?,?,?)', (username, now, added, len(works)))
            return added, len(missing)

    def pending_account_notices(self, username):
        with self._connect() as db:
            return db.execute('SELECT slot,added,total FROM account_sync_notices WHERE username=? ORDER BY slot',
                              (username,)).fetchall()

    def mark_account_notice_sent(self, username, slot):
        with self._connect() as db:
            db.execute('DELETE FROM account_sync_notices WHERE username=? AND slot=?', (username, slot))

    def account_targets(self):
        with self._connect() as db:
            return [{'platform': 'channels', 'id': cid, 'added_at': added_at}
                    for cid, added_at in db.execute('SELECT content_id,added_at FROM account_works')]

    def account_metadata(self, content_id):
        with self._connect() as db:
            row = db.execute('SELECT metadata FROM account_works WHERE content_id=?', (content_id,)).fetchone()
            return json.loads(row[0]) if row else {}

    def account_work_metadata(self):
        with self._connect() as db:
            return [json.loads(row[0]) for row in db.execute('SELECT metadata FROM account_works')]

    def account_media(self, content_id):
        with self._connect() as db:
            return {cid: json.loads(data) for cid, data in db.execute(
                'SELECT comment_id,analysis FROM account_comment_media WHERE content_id=?', (content_id,))}

    def save_account_media(self, content_id, records):
        with self._connect() as db:
            db.executemany('''INSERT OR REPLACE INTO account_comment_media VALUES(?,?,?)''',
                           [(content_id, cid, json.dumps(record, ensure_ascii=False)) for cid, record in records.items()])

    def start_official_rerun(self, content_ids):
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM official_rerun WHERE state IN ('queued','running')").fetchone():
                return False
            db.execute('DELETE FROM official_rerun')
            db.executemany("INSERT INTO official_rerun(content_id,state) VALUES(?,'queued')",
                           [(cid,) for cid in content_ids])
            return True

    def official_rerun_status(self):
        with self._connect() as db:
            return dict(db.execute('SELECT state,COUNT(*) FROM official_rerun GROUP BY state'))

    def claim_official_rerun(self, now):
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM official_rerun WHERE state='running' AND lease_until>?", (now,)).fetchone():
                return None
            db.execute("UPDATE official_rerun SET state='queued' WHERE state='running' AND lease_until<=?", (now,))
            row = db.execute("SELECT content_id FROM official_rerun WHERE state='queued' AND lease_until<=? ORDER BY rowid LIMIT 1", (now,)).fetchone()
            if row is None:
                return None
            db.execute("UPDATE official_rerun SET state='running',lease_until=? WHERE content_id=?", (now + HOUR, row[0]))
            return row[0]

    def complete_official_rerun(self, content_id, state, now=None):
        if state not in ('done', 'failed', 'queued'):
            raise ValueError('invalid rerun state')
        now = int(time.time() if now is None else now)
        with self._connect() as db:
            db.execute("UPDATE official_rerun SET state=?,lease_until=? WHERE content_id=? AND state='running'",
                       (state, now + 300 if state == 'queued' else 0, content_id))

    def claim_due(self, now=None, *, limit=None, account_managed_only=False):
        now=int(time.time() if now is None else now)
        if now != resume_after_quiet_hours(now):
            return []
        with self._connect() as db:
            db.row_factory=sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            rows=db.execute('''SELECT s.*, a.content_id IS NOT NULL AS account_managed FROM monitor_schedule s
                LEFT JOIN account_works a ON s.platform='channels' AND a.content_id=s.content_id
                WHERE s.lease_until<=? AND (NOT ? OR a.content_id IS NOT NULL)
                ORDER BY s.last_success, s.published_at DESC''', (now, account_managed_only)).fetchall()
            selected=[]
            for row in rows:
                mature = row['platform'] == 'channels' and now >= row['published_at'] + MATURE_AGE
                slot = mature_monitor_slot(row['published_at'], row['registered_at'], now, row['last_success']) if mature else None
                due = slot is not None if mature else due_for_monitoring(row['published_at'], now, row['last_success'])
                if due:
                    db.execute('UPDATE monitor_schedule SET lease_until=? WHERE platform=? AND content_id=?',
                               (now+1800,row['platform'],row['content_id']))
                    selected.append({**dict(row), 'scheduled_at': slot})
                    if limit is not None and len(selected) >= limit:
                        break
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
