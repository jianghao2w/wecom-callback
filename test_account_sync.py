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

    def test_sync_slots_are_beijing_nine_and_eighteen(self):
        self.assertIsNone(app.channel_sync_slot(timestamp(28, '08:59')))
        self.assertEqual(app.channel_sync_slot(timestamp(28, '17:59')), timestamp(28, '09:00'))
        self.assertEqual(app.channel_sync_slot(timestamp(28, '18:00')), timestamp(28, '18:00'))
