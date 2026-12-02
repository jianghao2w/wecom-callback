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
    def test_classifies_only_clear_negatives_for_automatic_deletion(self):
        automatic, review = moderation_candidates(result())
        self.assertEqual([item['comment_id'] for item in automatic], ['1'])
        self.assertEqual([item['comment_id'] for item in review], ['2'])
        self.assertEqual(moderation_candidates(result(valid=False))[0], [])

    def test_report_only_after_verified_deletion_and_keep_new_image_review(self):
        automatic, review = moderation_candidates(result())
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            store = ApprovalStore(path)
            notice = Mock()
            worker = CloudModeration(path, 'Test account', '90001', '', lambda _: {'id': '90001'}, notice)
            batch_id = store.enqueue_automatic('group', automatic)
            self.assertIsNone(store.enqueue_automatic('group', automatic))
            review_id = store.create('group', review)
            worker.send_deletion_receipts()
            notice.assert_not_called()
            browser = Mock()
            browser.export_id.return_value = 'export'
            worker.process(browser, batch_id)
            browser.verify_comments.assert_called_once_with('export', automatic)
            browser.delete.assert_called_once_with('export', '1')
            self.assertEqual(store.get(review_id)['state'], 'pending')
            worker.send_deletion_receipts()
            self.assertIn('Negative text', notice.call_args.args[0])
            worker.send_deletion_receipts()
            self.assertEqual(notice.call_count, 1)
