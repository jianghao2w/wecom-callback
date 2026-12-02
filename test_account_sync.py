import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
from monitor_schedule import ScheduleStore
from test_monitor_schedule import timestamp


class AccountSyncTest(unittest.TestCase):
    def test_pages_and_atomically_registers_distinct_works(self):
        now = timestamp(28, '18:00')
        published = timestamp(28, '08:00')

        def row(index):
            return {'id': str(15000000000000000000 + index), 'username': app.MONITORED_CHANNEL,
                    'create_time': published, 'description': f'work {index}'}

        pages = [list(map(row, range(15))), [row(14), row(15)]]

        def query(url, params):
            page = pages[1 if params.get('last_buffer') == 'next' else 0]
            return {'data': {'username': app.MONITORED_CHANNEL, 'videos': page, 'last_buffer': 'next'}}

        with patch.object(app, 'tikhub_json', side_effect=query) as fetch:
            works = app.fetch_monitored_channel_works(now)
        self.assertEqual((fetch.call_count, len(works)), (2, 16))

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            store = ScheduleStore(path)
            store.register('channels', works[0]['id'], published, 'original-group', published)
            self.assertEqual(store.sync_account_works(app.MONITORED_CHANNEL, now, works, 'group', now), 15)
            store = ScheduleStore(path)
            self.assertEqual(store.last_account_sync(app.MONITORED_CHANNEL), now)
            self.assertEqual(store.sync_account_works(app.MONITORED_CHANNEL, now, works, 'group', now), 0)
            self.assertEqual(len(store.account_targets()), 16)
            self.assertEqual(store.account_metadata(works[0]['id']), works[0])
            self.assertEqual(store.claim_due(now, limit=1)[0]['chat_id'], 'original-group')
            self.assertEqual(store.sync_account_works(app.MONITORED_CHANNEL, now + 1, works, 'group', now + 1), 0)
            self.assertEqual(store.pending_account_notices(app.MONITORED_CHANNEL), [(now, 15, 16)])
            with patch.object(app, 'WECOM_BOT_WEBHOOK', 'configured'), patch.object(app, 'send_approval_message') as send:
                send.side_effect = RuntimeError('temporary failure')
                with self.assertRaises(RuntimeError):
                    app.send_account_sync_notices(store)
                self.assertEqual(store.pending_account_notices(app.MONITORED_CHANNEL), [(now, 15, 16)])
                send.side_effect = None
                app.send_account_sync_notices(store)
                app.send_account_sync_notices(store)
                self.assertEqual(send.call_count, 2)
            self.assertEqual(store.pending_account_notices(app.MONITORED_CHANNEL), [])

    def test_sync_slots_are_beijing_nine_and_eighteen(self):
        self.assertIsNone(app.channel_sync_slot(timestamp(28, '08:59')))
        self.assertEqual(app.channel_sync_slot(timestamp(28, '17:59')), timestamp(28, '09:00'))
        self.assertEqual(app.channel_sync_slot(timestamp(28, '18:00')), timestamp(28, '18:00'))

    def test_full_rerun_resumes_after_a_cloud_login_failure(self):
        now = timestamp(28, '09:00')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            store = ScheduleStore(path)
            self.assertTrue(store.start_official_rerun(['new', 'old']))
            self.assertEqual(store.claim_official_rerun(now), 'new')
            self.assertFalse(store.start_official_rerun(['other']))
            store = ScheduleStore(path)
            self.assertIsNone(store.claim_official_rerun(now))
            store.complete_official_rerun('new', 'queued', now)
            self.assertEqual(store.claim_official_rerun(now), 'old')
            store.complete_official_rerun('old', 'done', now)
            self.assertIsNone(store.claim_official_rerun(now + 299))
            self.assertEqual(store.claim_official_rerun(now + 300), 'new')
            store.complete_official_rerun('new', 'done', now + 300)
            self.assertEqual(store.official_rerun_status(), {'done': 2})

    def test_followup_waits_then_registers_and_queues_only_missing_successes(self):
        now = timestamp(28, '15:00')
        published = timestamp(28, '08:00')
        works = [{'id': cid, 'create_time': published} for cid in ('done', 'failed', 'new')]
        with tempfile.TemporaryDirectory() as folder:
            store = ScheduleStore(Path(folder) / 'test.db')
            store.sync_account_works('account', now - 3600, works[:2], 'group', now)
            store.mark_account_notice_sent('account', now - 3600)
            store.start_official_rerun(['done', 'failed'])
            self.assertIsNone(store.sync_and_queue_missing_official('account', works, 'group', now))
            self.assertEqual(store.account_metadata('new'), {})
            self.assertEqual(store.claim_official_rerun(now), 'done')
            store.complete_official_rerun('done', 'done', now)
            self.assertEqual(store.claim_official_rerun(now), 'failed')
            store.complete_official_rerun('failed', 'failed', now)

            self.assertEqual(store.sync_and_queue_missing_official('account', works, 'group', now), (1, 2))
            self.assertEqual(store.official_rerun_status(), {'done': 1, 'queued': 2})
            self.assertEqual(store.account_metadata('new'), works[2])
            self.assertEqual(store.last_account_sync('account'), now - 3600)
            self.assertEqual(store.pending_account_notices('account'), [(now, 1, 3)])
