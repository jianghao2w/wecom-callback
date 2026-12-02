"""Turn a completed, numbered analysis into automatic and manual actions."""


def moderation_candidates(result):
    analysis = result.get('analysis') or {}
    reasons = {item['number']: item.get('reason') or '明确负面' for item in analysis.get('negatives', [])
               if isinstance(item, dict) and type(item.get('number')) is int} if analysis.get('classification_valid') is True else {}
    automatic, review = [], []
    for number, row in enumerate(result.get('comments') or [], 1):
        if not row.get('comment_id') or not str(row.get('content') or '').strip():
            continue
        visual = row.get('visual_sentiment')
        ambiguous = row.get('media_status') in ('unavailable', 'partial') and visual not in ('positive', 'negative', 'neutral')
        if not ambiguous and (number not in reasons or row.get('content_unavailable')):
            continue
        item = {'platform': 'channels', 'object_id': result['content_id'], 'comment_id': row['comment_id'],
                'parent_comment_id': row.get('parent_comment_id') or '', 'author': row.get('author') or '匿名',
                'content': row['content'], 'media_only': bool(row.get('media_only')),
                'media_description': row.get('media_description') or '',
                'work_title': (result.get('video') or {}).get('description') or '',
                'reason': (row.get('media_reason') or '图片语义待确认') if ambiguous else reasons[number]}
        (review if ambiguous else automatic).append(item)
    return automatic, review
