from datetime import datetime
import tempfile
import unittest
from pathlib import Path

from monitor_schedule import next_monitor_time, ScheduleStore


def timestamp(day, clock):
    return int(datetime.fromisoformat(f'2026-11-{day}T{clock}+08:00').timestamp())


class QuietHoursTest(unittest.TestCase):
    def test_official_scheduling_claims_only_synced_account_works(self):
        now = timestamp(28, '12:00')
        published = timestamp(25, '08:00')
        with tempfile.TemporaryDirectory() as folder:
            store = ScheduleStore(Path(folder) / 'test.db')
            store.register('channels', 'other-account', published, 'group', published)
            store.sync_account_works('account', now - 3600,
                                     [{'id': 'official-work', 'create_time': published}], 'group', now - 3600)
            self.assertEqual([row['content_id'] for row in store.claim_due(now, account_managed_only=True)],
                             ['official-work'])
            self.assertEqual([row['content_id'] for row in store.claim_due(now)], ['other-account'])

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

    def test_mature_video_runs_once_at_noon_even_when_completion_is_late(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            store = ScheduleStore(path)
            store.register('channels', 'video', timestamp(25, '08:00'), 'group', timestamp(28, '08:00'))
            self.assertFalse(store.claim_due(timestamp(28, '11:59:59')))
            noon = store.claim_due(timestamp(28, '12:00:20'))[0]['scheduled_at']
            self.assertEqual(noon, timestamp(28, '12:00'))
            store.complete('channels', 'video', True, timestamp(28, '12:03'), scheduled_at=noon)
            store = ScheduleStore(path)
            self.assertFalse(store.claim_due(timestamp(28, '15:00')))
            self.assertFalse(store.claim_due(timestamp(28, '21:00')))
            self.assertFalse(store.claim_due(timestamp(29, '09:00')))
            self.assertEqual(len(store.claim_due(timestamp(29, '12:00'))), 1)

    def test_maturity_between_slots_waits_for_the_next_slot(self):
        with tempfile.TemporaryDirectory() as folder:
            store = ScheduleStore(Path(folder) / 'test.db')
            store.register('channels', 'video', timestamp(26, '13:00'), 'group', timestamp(26, '13:00'))
            store.complete('channels', 'video', True, timestamp(28, '04:00'))
            self.assertIsNone(store.claim_due(timestamp(28, '10:00'))[0]['scheduled_at'])
            store.complete('channels', 'video', True, timestamp(28, '10:03'))
            self.assertFalse(store.claim_due(timestamp(28, '13:00')))
            self.assertEqual(store.claim_due(timestamp(29, '12:00'))[0]['scheduled_at'], timestamp(29, '12:00'))

    def test_newly_registered_mature_video_waits_and_retries_same_slot(self):
        with tempfile.TemporaryDirectory() as folder:
            store = ScheduleStore(Path(folder) / 'test.db')
            store.register('channels', 'video', timestamp(25, '11:00'), 'group', timestamp(28, '13:00'))
            self.assertFalse(store.claim_due(timestamp(28, '15:00')))
            self.assertEqual(len(store.claim_due(timestamp(29, '12:00'))), 1)
            store.complete('channels', 'video', False, timestamp(29, '12:01'))
            self.assertFalse(store.claim_due(timestamp(29, '12:05')))
            self.assertEqual(store.claim_due(timestamp(29, '12:06'))[0]['scheduled_at'], timestamp(29, '12:00'))
