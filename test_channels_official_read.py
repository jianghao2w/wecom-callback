import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app
import channels_official_read as official


class OfficialReadTest(unittest.TestCase):
    def test_catalog_preserves_registered_id_and_assigns_stable_new_id(self):
        raw = [{'objectId': 'opaque', 'exportId': 'export', 'createTime': 7,
                'desc': {'description': 'Title'}}]
        known = [{'id': '15063123456789000001', 'create_time': 7, 'description': 'Title'}]
        self.assertEqual(official.catalog(raw, known, 'account', 8)[0]['id'], known[0]['id'])
        new = official.catalog(raw, [], 'account', 8)
        self.assertEqual(official.catalog(raw, new, 'account', 8), new)
        self.assertEqual(new[0]['tikhub_id'], '')

    def test_inline_replies_and_cached_images_need_no_tikhub(self):
        browser = Mock()
        browser.export_id.return_value = 'export'
        browser.creator_comments.return_value = [{
            'commentId': '15063123456789000001', 'commentContent': 'hello',
            'levelTwoComment': [{'commentId': '15063123456789000002', 'commentContent': '\u005b\u52a8\u753b\u8868\u60c5\u005d'}],
            'downContinueFlag': 0,
        }]
        metadata = {'id': '15063123456789000003', 'description': 'Title'}
        rows, export_id = official.comments(browser, metadata)
        self.assertEqual(browser.creator_comments.call_count, 1)
        self.assertEqual(rows[0]['replies'], 1)
        cached = {**rows[1], 'media_status': 'analyzed', 'visual_sentiment': 'negative'}
        with tempfile.TemporaryDirectory() as folder, patch.object(app, 'APPROVAL_DB_PATH', Path(folder) / 'test.db'), patch.object(app, 'tikhub_json') as paid:
            app.hydrate_official_media(rows, export_id, metadata, {'comments': [cached]}, 200000)
            paid.assert_not_called()
        self.assertFalse(rows[1]['content_unavailable'])
        self.assertEqual(rows[1]['visual_sentiment'], 'negative')

    def test_paid_pagination_stops_when_the_new_image_is_found(self):
        new = {'comment_id': '123', 'parent_comment_id': '', 'content': 'unresolved'}
        page = {'data': {'commentInfo': [{'commentId': '123'}],
                         'downContinueFlag': 1, 'lastBuffer': 'next'}}
        def analyzed(item, *_):
            item.update(media_status='analyzed', visual_sentiment='positive')
        attempts = {'123': {}}
        with patch.object(app, 'tikhub_json', return_value=page) as paid, patch.object(app, 'add_media_analysis', side_effect=analyzed):
            app.hydrate_channel_pages('post', [new], {'123': new}, attempts, 'Title')
        self.assertEqual(paid.call_count, 1)
        self.assertEqual(attempts['123']['visual_sentiment'], 'positive')
