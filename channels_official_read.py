"""Read-only normalization for authorized Video Channels Assistant responses."""

import hashlib
import re
from collections import defaultdict


MEDIA_PLACEHOLDER = re.compile(r'\[(?:动画表情|表情图片|图片)\]')


def catalog(posts, existing, account, now):
    by_official_id = {row['official_id']: row for row in existing if row.get('official_id')}
    by_title = defaultdict(list)
    for row in existing:
        by_title[(row['create_time'], row['description'])].append(row)
    mapped = {}
    for post in posts:
        official_id = post.get('objectId')
        published = int(post.get('createTime') or 0)
        title = str((post.get('desc') or {}).get('description') or '')
        if not isinstance(official_id, str) or not official_id or not post.get('exportId') or not 0 < published <= now + 300:
            raise ValueError('微信作品标识或发布时间不完整')
        prior = by_official_id.get(official_id)
        matches = by_title.get((published, title), [])
        if prior is None and len(matches) == 1 and not matches[0].get('official_id'):
            prior = matches[0]
        if official_id.isdigit():
            native_id = official_id
        elif prior:
            native_id = prior.get('tikhub_id') or (prior['id'] if len(prior['id']) < 25 else '')
        else:
            native_id = ''
        # Dify's existing input parser expects digits. IDs in this reserved range are local only.
        digest = int.from_bytes(hashlib.sha256(official_id.encode()).digest(), 'big')
        content_id = prior['id'] if prior else native_id or f'9{digest % 10**24:024d}'
        if content_id in mapped and mapped[content_id]['official_id'] != official_id:
            raise ValueError('视频号作品匹配冲突')
        mapped[content_id] = {'id': content_id, 'official_id': official_id, 'tikhub_id': native_id,
                              'create_time': published, 'description': title, 'account_name': account}
    if not mapped:
        raise ValueError('微信未返回任何可验证的作品')
    return list(mapped.values())


def comments(browser, metadata):
    export_id = browser.export_id(metadata, refresh=False)
    found = {}

    def add(row, parent=''):
        cid = str(row.get('commentId') or '')
        if not cid:
            raise ValueError('微信评论缺少标识')
        text = str(row.get('commentContent') or '').strip()
        has_media = bool(MEDIA_PLACEHOLDER.search(text))
        media_only = has_media and not MEDIA_PLACEHOLDER.sub('', text).strip()
        item = {'platform': 'channels', 'comment_id': cid, 'parent_comment_id': parent,
                'author': str(row.get('commentNickname') or '匿名')[:50], 'content': text[:1500],
                'likes': row.get('commentLikeCount') or 0, 'created_at': row.get('commentCreatetime') or 0,
                'content_unavailable': not text or media_only, 'media_only': media_only, 'replies': 0}
        if has_media:
            item.update(media_status='unavailable', media_reason='动态表情或图片待补取')
        found[(parent, cid)] = item
        return item

    for row in browser.creator_comments(export_id):
        parent = add(row)
        cid = parent['comment_id']
        for reply in row.get('levelTwoComment') or []:
            add(reply, cid)
        if row.get('downContinueFlag') in (True, 1, '1'):
            for reply in browser.creator_comments(export_id, cid):
                add(reply, cid)
        parent['replies'] = sum(1 for thread, _ in found if thread == cid)
    return list(found.values()), export_id
