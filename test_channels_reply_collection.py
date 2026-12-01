import unittest
from unittest.mock import patch

import app


def raw_comment(comment_id, **fields):
    return {'commentId': comment_id, 'content': 'comment', **fields}


class ChannelsReplyCollectionTest(unittest.TestCase):
    def test_reuses_embedded_replies_and_only_fetches_incomplete_threads(self):
        rows = [
            raw_comment(100, expandCommentCount=0),
            raw_comment(200, expandCommentCount=1, levelTwoComment=[raw_comment(201)]),
            raw_comment(300, expandCommentCount=2, levelTwoComment=[raw_comment(301)]),
            raw_comment(400, expandCommentCount=1, continueFlag=1, levelTwoComment=[raw_comment(401)]),
        ]

        def query(url, body):
            comment_id = body.get('comment_id')
            if comment_id is None:
                return {'data': {'commentInfo': rows, 'downContinueFlag': 0}}
            thread = {'300': [raw_comment(301), raw_comment(302)],
                      '400': [raw_comment(401), raw_comment(402)]}[comment_id]
            return {'data': {'commentInfo': thread, 'downContinueFlag': 0}}

        with patch.object(app, 'tikhub_json', side_effect=query) as fetch:
            parents, pages, _ = app.fetch_all_comments('channels', '12345')
            replies, reply_pages = app.fetch_all_replies('channels', '12345', parents)

        self.assertEqual((pages, reply_pages, fetch.call_count), (1, 2, 3))
        self.assertEqual([(r['parent_comment_id'], r['comment_id']) for r in replies],
                         [('200', '201'), ('300', '301'), ('300', '302'), ('400', '401'), ('400', '402')])


if __name__ == '__main__':
    unittest.main()
