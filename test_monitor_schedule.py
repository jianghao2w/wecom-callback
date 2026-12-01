from datetime import datetime
import tempfile
import unittest
from pathlib import Path

from monitor_schedule import next_monitor_time, ScheduleStore


def timestamp(day, clock):
    return int(datetime.fromisoformat(f'2026-11-{day}T{clock}+08:00').timestamp())


class QuietHoursTest(unittest.TestCase):
    def test_next_run_defers_midnight_through_eight(self):
        self.assertEqual(next_monitor_time(timestamp(27, '18:00')), timestamp(28, '09:00'))
        self.assertEqual(next_monitor_time(timestamp(28, '02:59')), timestamp(28, '09:00'))
        self.assertEqual(next_monitor_time(timestamp(28, '03:15')), timestamp(28, '09:15'))
        self.assertEqual(next_monitor_time(timestamp(26, '14:46'), timestamp(28, '22:34')), timestamp(29, '09:00'))

    def test_overdue_and_failed_jobs_wait_until_nine(self):
        with tempfile.TemporaryDirectory() as folder:
            store = ScheduleStore(Path(folder) / 'test.db')
            store.register('channels', 'video', timestamp(27, '16:00'), 'group')
            store.complete('channels', 'video', False, timestamp(27, '23:58'))
            self.assertFalse(store.claim_due(timestamp(28, '00:00')))
            self.assertFalse(store.claim_due(timestamp(28, '08:59:59')))
            self.assertEqual(len(store.claim_due(timestamp(28, '09:00'))), 1)
            self.assertFalse(store.claim_due(timestamp(28, '09:00:01')))

    def test_mature_video_uses_only_daily_slots_even_when_completion_is_late(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            store = ScheduleStore(path)
            store.register('channels', 'video', timestamp(25, '08:00'), 'group', timestamp(28, '08:00'))
            self.assertFalse(store.claim_due(timestamp(28, '08:59:59')))
            morning = store.claim_due(timestamp(28, '09:00:20'))[0]['scheduled_at']
            self.assertEqual(morning, timestamp(28, '09:00'))
            store.complete('channels', 'video', True, timestamp(28, '09:03'), scheduled_at=morning)
            store = ScheduleStore(path)
            self.assertFalse(store.claim_due(timestamp(28, '14:59:59')))
            afternoon = store.claim_due(timestamp(28, '15:00'))[0]['scheduled_at']
            self.assertEqual(afternoon, timestamp(28, '15:00'))
            store.complete('channels', 'video', True, timestamp(28, '15:05'), scheduled_at=afternoon)
            self.assertFalse(store.claim_due(timestamp(28, '21:00')))
            self.assertEqual(len(store.claim_due(timestamp(29, '09:00'))), 1)

    def test_maturity_between_slots_waits_for_the_next_slot(self):
        with tempfile.TemporaryDirectory() as folder:
            store = ScheduleStore(Path(folder) / 'test.db')
            store.register('channels', 'video', timestamp(26, '11:00'), 'group', timestamp(26, '11:00'))
            store.complete('channels', 'video', True, timestamp(28, '04:00'))
            self.assertIsNone(store.claim_due(timestamp(28, '10:00'))[0]['scheduled_at'])
            store.complete('channels', 'video', True, timestamp(28, '10:03'))
            self.assertFalse(store.claim_due(timestamp(28, '12:00')))
            self.assertEqual(store.claim_due(timestamp(28, '15:00'))[0]['scheduled_at'], timestamp(28, '15:00'))

    def test_newly_registered_mature_video_waits_and_retries_same_slot(self):
        with tempfile.TemporaryDirectory() as folder:
            store = ScheduleStore(Path(folder) / 'test.db')
            store.register('channels', 'video', timestamp(25, '11:00'), 'group', timestamp(28, '12:00'))
            self.assertFalse(store.claim_due(timestamp(28, '12:00')))
            self.assertEqual(len(store.claim_due(timestamp(28, '15:00'))), 1)
            store.complete('channels', 'video', False, timestamp(28, '15:01'))
            self.assertFalse(store.claim_due(timestamp(28, '15:05')))
            self.assertEqual(store.claim_due(timestamp(28, '15:06'))[0]['scheduled_at'], timestamp(28, '15:00'))
