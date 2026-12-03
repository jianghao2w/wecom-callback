import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from approval_store import ApprovalStore
from channels_moderation_policy import moderation_candidates
from cloud_moderation import CloudModeration


def result(valid=True):
    return {'content_id': '90001', 'video': {'description': 'Test work'}, 'analysis': {
        'classification_valid': valid, 'negatives': [{'number': 1}, {'number': 2}, {'number': 3}]},
        'comments': [
            {'comment_id': '1', 'content': 'Negative text', 'author': 'A'},
            {'comment_id': '2', 'content': '[图片]', 'media_only': True,
             'media_status': 'unavailable', 'content_unavailable': True},
            {'comment_id': '3', 'content': '[missing]', 'content_unavailable': True},
            {'comment_id': '4', 'content': 'Neutral text'},
        ]}


class ModerationPolicyTest(unittest.TestCase):
    def test_reviews_both_clear_negatives_and_ambiguous_images(self):
        self.assertEqual([item['comment_id'] for item in moderation_candidates(result())], ['1', '2'])
        self.assertEqual([item['comment_id'] for item in moderation_candidates(result(valid=False))], ['2'])

    def test_legacy_automatic_batches_cannot_be_claimed_and_are_cancelled(self):
        comments = moderation_candidates(result())
        with tempfile.TemporaryDirectory() as folder:
            store = ApprovalStore(Path(folder) / 'test.db')
            automatic = [store.create('group', comments) for _ in range(3)]
            for batch in automatic:
                self.assertTrue(store.confirm(batch, 'group', 'automatic_policy'))
            with store._connect() as db:
                db.execute("UPDATE deletion_batches SET state='waiting_login' WHERE batch_id=?", (automatic[1],))
                db.execute("UPDATE deletion_batches SET state='executing' WHERE batch_id=?", (automatic[2],))
                db.execute("INSERT INTO cloud_jobs(batch_id,inflight,deleted) VALUES(?,?,?)",
                           (automatic[2], '2', '["1"]'))
            human = store.create('group', comments)
            self.assertTrue(store.confirm(human, 'group', 'reviewer'))
            self.assertEqual(store.confirmed_batches(), [human])
            self.assertIsNone(store.claim_cloud(automatic[0]))
            self.assertFalse(store.claim(automatic[0]))
            self.assertEqual(store.cancel_automatic_batches(), 3)
            self.assertEqual(store.cancel_automatic_batches(), 0)
            self.assertEqual(store.get(human)['state'], 'confirmed')
            self.assertEqual(store.get(automatic[2])['result'], {
                'status': 'automatic_deletion_disabled', 'deleted': ['1'], 'uncertain': '2'})

    def test_report_only_after_verified_manual_deletion(self):
        review = moderation_candidates(result())
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            store = ApprovalStore(path)
            notice = Mock()
            worker = CloudModeration(path, 'Test account', '90001', '', lambda _: {'id': '90001'}, notice)
            comments = review[:1]
            batch_id = store.create('group', comments)
            self.assertTrue(store.confirm(batch_id, 'group', 'reviewer'))
            worker.send_deletion_receipts()
            notice.assert_not_called()
            browser = Mock()
            browser.export_id.return_value = 'export'
            worker.process(browser, batch_id)
            browser.verify_comments.assert_called_once_with('export', comments)
            browser.delete.assert_called_once_with('export', '1')
            worker.send_deletion_receipts()
            self.assertIn('Negative text', notice.call_args.args[0])
            worker.send_deletion_receipts()
            self.assertEqual(notice.call_count, 1)
