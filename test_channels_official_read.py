import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app
import channels_official_read as official
from media_comment_analysis import MediaDownloadError, analyze_image
from monitor_schedule import ScheduleStore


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

    def test_disabled_media_lookup_skips_tikhub_even_with_configured_token(self):
        row = {'comment_id': '123', 'media_status': 'unavailable',
               'media_reason': '动态表情或图片待补取'}
        metadata = {'id': '15063123456789000003', 'description': 'Title'}
        with tempfile.TemporaryDirectory() as folder:
            with (patch.object(app, 'APPROVAL_DB_PATH', Path(folder) / 'test.db'),
                  patch.object(app, 'CHANNELS_TIKHUB_MEDIA_ENABLED', False),
                  patch.object(app, 'FULL_ANALYSIS_ENABLED', True),
                  patch.object(app, 'TIKHUB_TOKEN', 'configured'),
                  patch.object(app, 'tikhub_json') as fetch):
                app.hydrate_official_media([row], 'export', metadata, {}, 100)
                fetch.assert_not_called()
        self.assertEqual(row['media_reason'], '已停用 TikHub 图片和表情补取')

    def test_failed_media_is_retried_only_once_the_next_beijing_day(self):
        media = {'comment_id': '123', 'parent_comment_id': '', 'content': '[图片]',
                 'media_status': 'unavailable', 'media_reason': '动态表情或图片待补取'}
        metadata = {'id': '15063123456789000003', 'description': 'Title'}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'test.db'
            with patch.object(app, 'APPROVAL_DB_PATH', path), patch.object(app, 'TIKHUB_TOKEN', 'configured'), \
                 patch.object(app, 'CHANNELS_TIKHUB_MEDIA_ENABLED', True), \
                 patch.object(app, 'FULL_ANALYSIS_ENABLED', True), patch.object(app, 'tikhub_json', side_effect=RuntimeError) as fetch:
                app.hydrate_official_media([dict(media)], 'export', metadata, {}, 100)
                self.assertEqual(ScheduleStore(path).account_media(metadata['id'])['123']['attempted_at'], 100)
                current = dict(media)
                app.hydrate_official_media([current], 'export', metadata, {}, 57599)
                self.assertEqual(fetch.call_count, 1)
                self.assertEqual(current['media_reason'], 'TikHub 接口响应失败或格式异常')
                ScheduleStore(path).save_account_media(metadata['id'], {'123': {'attempted_at': 100}})
                current = dict(media)
                app.hydrate_official_media([current], 'export', metadata, {}, 57599)
                self.assertEqual(fetch.call_count, 1)
                self.assertEqual(current['media_reason'], '已尝试补取，图片或表情无法读取')
                app.hydrate_official_media([dict(media)], 'export', metadata, {}, 57600)
                self.assertEqual(fetch.call_count, 2)
                self.assertTrue(ScheduleStore(path).account_media(metadata['id'])['123']['next_day_retry_used'])
                app.hydrate_official_media([dict(media)], 'export', metadata, {}, 57601)
                app.hydrate_official_media([dict(media)], 'export', metadata, {}, 57600 + 86400)
                self.assertEqual(fetch.call_count, 2)

    def test_image_preview_fallback_and_preservation_of_observed_description(self):
        raw = {'contentInfo': {'imageInfos': [{'url': 'https://mmbiz.qpic.cn/original',
                                              'thumbUrl': 'https://mmbiz.qpic.cn/preview'}]}}
        item = {'comment_id': '123', 'content': '[图片]', 'content_unavailable': True}
        result = {'description': '一张写着谢谢的图片', 'sentiment': 'unknown', 'interpretation_failed': True}
        with patch.object(app, 'FULL_ANALYSIS_ENABLED', True), patch.object(
                app, 'analyze_image', side_effect=[MediaDownloadError('HTTP 400'), result]) as analyze:
            app.add_media_analysis(item, raw)
        self.assertEqual([call.args[0].rsplit('/', 1)[-1] for call in analyze.call_args_list], ['original', 'preview'])
        self.assertEqual(item['media_description'], result['description'])
        self.assertEqual(item['media_reason'], '画面含义待确认')

    def test_observed_picture_and_text_survive_interpretation_failure(self):
        observed = {'description': '一只挥手的猫', 'text': '再见', 'text_unclear': False}
        response = io.BytesIO(json.dumps({'choices': [{'message': {'content': json.dumps(observed)}}]}).encode())
        request = Mock(side_effect=[response, ValueError('bad response')])
        with patch('media_comment_analysis.download_frames', return_value=([b'frame'], 'fingerprint')):
            result = analyze_image('https://mmbiz.qpic.cn/picture', 'https://example.com/model', 'key', opener=request)
        self.assertEqual(result['sentiment'], 'unknown')
        self.assertEqual(result['description'], '一只挥手的猫。图中文字：再见')
