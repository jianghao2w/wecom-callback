"""Video Channels moderation in a persistent, operator-authorized browser."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import threading
import time
from concurrent.futures import Future
from queue import Empty, Queue
from urllib.parse import urlsplit

from approval_store import ApprovalStore


PLATFORM = 'https://channels.weixin.qq.com'
HOME = PLATFORM + '/platform/interaction/comment?isImageMode=0'
API = PLATFORM + '/micro/interaction/cgi-bin/mmfinderassistant-bin'
FIELDS = ('_log_finder_uin', '_log_finder_id', 'rawKeyBuff', 'pluginSessionId', 'scene', 'reqScene')
LOGIN_TTL = 300
LOGIN_NOTICE_INTERVAL = 1800


class LoginRequired(Exception):
    pass


class MatchError(Exception):
    pass


class ChannelsBrowser:
    def __init__(self, context):
        self.page = context.pages[0] if context.pages else context.new_page()
        self.page.set_default_timeout(6000)
        self.auth = None
        self.headers = None
        self.generation = 0
        self.cached_posts = None
        self.page.on('response', self._read_auth)

    def _read_auth(self, response):
        url = urlsplit(response.url)
        if url.hostname != 'channels.weixin.qq.com' or not url.path.endswith('/auth/get_auth_info'):
            return
        self.auth = None
        self.generation += 1
        self.cached_posts = None
        try:
            result = response.json()
            if result.get('errCode') != 0 or 'authType' not in (result.get('data') or {}):
                return
            request = response.request
            fields = request.post_data_json
            auth = {key: fields[key] for key in FIELDS}
            headers = request.headers
            self.headers = {key: headers[key] for key in ('x-wechat-uin', 'finger-print-device-id') if key in headers}
            self.auth = auth
        except Exception:
            return

    def open(self):
        self.auth = None
        self.page.goto(HOME, wait_until='domcontentloaded', timeout=20000)

    def qr(self):
        page_url = urlsplit(self.page.url)
        if page_url.hostname != 'channels.weixin.qq.com' or page_url.path != '/login.html':
            return None
        for frame in self.page.frames:
            location = urlsplit(frame.url)
            if location.scheme != 'https' or location.hostname != 'open.weixin.qq.com' or location.path != '/connect/qrconnect':
                continue
            image = frame.locator('img.js_qrcode_img:visible')
            if image.count() == 1 and image.evaluate('(e) => e.complete && e.naturalWidth >= 100'):
                return image.screenshot(timeout=2000)
        return None

    def post(self, endpoint, values):
        if self.auth is None or urlsplit(self.page.url).hostname != 'channels.weixin.qq.com':
            raise LoginRequired
        body = {**self.auth, **values, 'timestamp': str(int(time.time() * 1000))}
        result = self.page.evaluate(r'''async ({url, headers, body}) => {
            const response = await fetch(url, {method:'POST', redirect:'error',
                headers:{'content-type':'application/json', ...headers}, body:JSON.stringify(body),
                signal:AbortSignal.timeout(15000)});
            const raw = await response.text();
            return JSON.parse(raw.replace(/("(?:commentId|objectId)"\s*:\s*)(\d{16,})(?=\s*[,}])/g, '$1"$2"'));
        }''', {'url': API+endpoint, 'headers': self.headers, 'body': body})
        if result.get('errCode') == 300330:
            self.auth = None
            raise LoginRequired
        if result.get('errCode') != 0 or not isinstance(result.get('data'), dict):
            code = result.get('errCode')
            raise MatchError(f'视频号助手 {endpoint} 返回错误 {code if isinstance(code, int) else "未知"}')
        return result['data']

    def _pages(self, endpoint, args, rows_key, flag, response_cursor, request_cursor):
        cursor = None
        seen = set()
        for _ in range(200):
            data = self.post(endpoint, {**args, **({request_cursor: cursor} if cursor else {})})
            rows = data.get(rows_key)
            if not isinstance(rows, list) or data.get(flag) not in (0, 1):
                raise MatchError(f'视频号助手 {endpoint} 缺少有效的 {rows_key} 或 {flag}')
            yield from rows
            if not data[flag]:
                return
            cursor = data.get(response_cursor)
            key = json.dumps(cursor, sort_keys=True)
            if not cursor or key in seen:
                raise MatchError(f'视频号助手 {endpoint} 返回缺失或重复的分页游标')
            seen.add(key)
        raise MatchError(f'视频号助手 {endpoint} 超出分页上限')

    def creator_posts(self, refresh=False):
        if not refresh and self.cached_posts is not None:
            return self.cached_posts
        self.cached_posts = list(self._pages('/post/post_list', {'pageSize': 10, 'onlyUnread': False,
            'needAllCommentCount': True, 'userpageType': 13, 'forMcn': False},
            'list', 'continueFlag', 'lastBuff', 'lastBuff'))
        return self.cached_posts

    def creator_comments(self, export_id, parent=''):
        args = {'lastBuff': '', 'exportId': export_id, 'commentSelection': False, 'forMcn': False}
        if parent:
            args['rootCommentId'] = parent
        return self._pages('/comment/comment_list', args, 'comment', 'downContinueFlag', 'lastBuff', 'lastBuff')

    def export_id(self, video, *, refresh=True):
        posts = self.creator_posts(refresh=refresh)
        official_id = video.get('official_id')
        if official_id:
            matches = [post['exportId'] for post in posts if post.get('objectId') == official_id and post.get('exportId')]
            if len(matches) != 1:
                raise MatchError('作品标识在视频号助手列表中无法唯一匹配')
            return matches[0]
        matches = [post for post in posts if (post.get('desc') or {}).get('description') == video['description']
                   and str(post.get('createTime')) == str(video['create_time']) and post.get('exportId')]
        if len(matches) != 1:
            raise MatchError('作品标题和发布时间在视频号助手列表中无法唯一匹配')
        official_id = matches[0].get('objectId')
        if isinstance(official_id, str) and official_id.isdigit() and official_id != str(video['id']):
            raise MatchError('视频号助手作品标识与登记标识不一致')
        return matches[0]['exportId']

    def verify_comments(self, export_id, comments):
        parents = {str(item.get('parent_comment_id') or '') for item in comments}
        root = None
        for parent in sorted(parents | {''}):
            args = {'lastBuff': '', 'exportId': export_id, 'commentSelection': False, 'forMcn': False}
            if parent:
                if root is None or parent not in root:
                    raise MatchError
                args['rootCommentId'] = parent
            rows = {}
            for row in self._pages('/comment/comment_list', args, 'comment', 'downContinueFlag', 'lastBuff', 'lastBuff'):
                comment_id = str(row.get('commentId') or '')
                if not comment_id or comment_id in rows:
                    raise MatchError
                rows[comment_id] = row
            if not parent:
                root = rows
            for item in comments:
                if str(item.get('parent_comment_id') or '') != parent:
                    continue
                row = rows.get(item['comment_id'])
                if not row:
                    raise MatchError
                if item.get('media_only') is True:
                    author = item.get('author')
                    if (not author or author == '匿名' or row.get('commentNickname') != author or
                            row.get('commentContent') not in ('[动画表情]', '[图片]', '[表情图片]')):
                        raise MatchError
                elif row.get('commentContent') != item['content']:
                    raise MatchError

    def delete(self, export_id, comment_id):
        result = self.post('/comment/del_comment', {'exportId': export_id, 'commentId': comment_id})
        if (result.get('baseResp') or {}).get('errcode') != 0:
            raise MatchError


LOGIN_PAGE = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>视频号云端登录</title><main><h1>视频号云端登录</h1><p id="status" role="status">正在加载</p><img id="qr" hidden alt="视频号助手官方登录二维码"></main>
<script nonce="NONCE">
const key=location.hash.slice(1);
history.replaceState(null,'',location.pathname);
const statusEl=document.querySelector('#status'), qr=document.querySelector('#qr');
async function update(){
  try {
    const r=await fetch('/cloud-login/qr',{method:'POST',headers:{'Authorization':'Bearer '+key}});
    if(!r.ok){qr.hidden=true;statusEl.textContent='验证入口已失效，请重新申请。';return;}
    const d=await r.json();
    statusEl.textContent='目标视频号：'+d.account+' · '+d.message;
    qr.hidden=!d.png;
    if(d.png)qr.src='data:image/png;base64,'+d.png;
    else qr.removeAttribute('src');
    if(d.status!=='ready')setTimeout(update,1500);
  } catch {qr.hidden=true;statusEl.textContent='暂时无法连接，正在重试。';setTimeout(update,3000);}
}
update();
</script></html>'''


class CloudModeration:
    def __init__(self, path, account, anchor_id, origin, metadata, notice, *,
                 account_key='default', capacity=None, auto_login_notices=True):
        self.store = ApprovalStore(path)
        self.account_key = account_key
        self.auto_login_notices = auto_login_notices
        self.capacity = capacity
        folder = 'channels-browser' if account_key == 'default' else 'channels-browser-' + account_key
        self.profile = Path(path).parent / folder
        self.account, self.anchor_id = account, anchor_id
        self.origin, self.metadata, self.notice = origin, metadata, notice
        self.lock = threading.Lock()
        self.status = 'idle'
        self.challenge = None
        self.next_login_notice = 0
        self.png = None
        self.wake = threading.Event()
        self.reset = False
        self.active = self.store.cloud_enabled(account_key)
        self.armed = self.store.cloud_enrollment_armed(account_key)
        self.reads = Queue()
        self.restore_login_notice()

    def read(self, operation, timeout=90):
        """Run a read on the thread that owns the authorized browser session."""
        future = Future()
        self.reads.put((operation, future))
        self.wake.set()
        try:
            return future.result(timeout=timeout)
        finally:
            future.cancel()

    def finish_read(self, browser=None, error=None):
        try:
            operation, future = self.reads.get_nowait()
        except Empty:
            return
        if not future.set_running_or_notify_cancel():
            return
        try:
            if error:
                raise error
            future.set_result(operation(browser))
        except Exception as exc:
            future.set_exception(exc)
            if isinstance(exc, LoginRequired):
                self.notify_login_required()

    def restore_login_notice(self):
        with self.lock:
            saved = self.store.cloud_login_notice(self.account_key)
            if saved:
                digest, expires_at, next_notice_at = saved
                self.challenge = (digest, expires_at) if digest else None
                self.next_login_notice = next_notice_at

    def issue_login(self, *, automatic=False):
        token = secrets.token_urlsafe(32)
        with self.lock:
            now = time.time()
            if automatic and (now < self.next_login_notice or (self.challenge and self.status != 'ready'
                                                               and now < self.challenge[1])):
                return None
            challenge = (hashlib.sha256(token.encode()).digest(), now + LOGIN_TTL)
            next_notice = challenge[1] + LOGIN_NOTICE_INTERVAL if automatic else self.next_login_notice
            self.store.save_cloud_login_notice(self.account_key, challenge, next_notice)
            self.challenge, self.next_login_notice = challenge, next_notice
            self.png = None
            self.status = 'opening'
            self.reset = True
        self.wake.set()
        return self.origin + '/cloud-login#' + token

    def notify_login_required(self):
        if not self.auto_login_notices:
            return
        link = self.issue_login(automatic=True)
        if not link:
            return
        announced_digest = hashlib.sha256(link.rsplit('#', 1)[1].encode()).digest()
        try:
            self.notice(f'【视频号监控｜扫码授权】「{self.account}」的云端登录已过期。\n'
                        '授权用于同步视频号新作品、采集评论和回复，并按现有规则处理负面评论。'
                        '图片和表情的释义会连同评论和作品语境交给 DeepSeek 判断。\n'
                        f'请在 5 分钟内打开链接，用微信扫码并确认：\n{link}\n'
                        '授权成功后任务会自动续跑，无需回复群消息或手动重跑。'
                        '入口过期后若仍需授权，系统会等 30 分钟再发送新入口。')
        except Exception as error:
            with self.lock:
                if self.challenge and self.challenge[0] == announced_digest:
                    next_notice = time.time() + 60
                    self.store.save_cloud_login_notice(self.account_key, None, next_notice)
                    self.challenge, self.next_login_notice = None, next_notice
            print(f'云端登录提醒发送失败: {type(error).__name__}', flush=True)
        else:
            print('已发送视频号云端登录提醒', flush=True)

    def arm_enrollment(self):
        with self.lock:
            self.store.arm_cloud_enrollment(self.account_key)
            self.armed = True
        self.wake.set()

    def enable_if_verified(self):
        with self.lock:
            if self.active:
                return True
            if self.status != 'ready' or self.reset or not self.store.enable_cloud(self.account_key):
                return False
            self.active, self.armed = True, False
            self.store.resume_cloud(self.account_key)
        self.wake.set()
        return True

    def qr_response(self, token):
        with self.lock:
            challenge = self.challenge
            if not challenge or time.time() >= challenge[1] or not hmac.compare_digest(
                hashlib.sha256(token.encode()).digest(), challenge[0]
            ):
                return None
            messages = {'opening': '正在打开微信扫码页。', 'scan': '请用微信扫码并确认登录。',
                'ready': '登录已验证。', 'wrong_account': '未能核验目标账号，请联系管理员。',
                'unavailable': '暂时无法打开视频号助手。'}
            return {'account': self.account, 'status': self.status, 'message': messages.get(self.status, '等待扫码。'),
                    'png': base64.b64encode(self.png).decode() if self.png and self.status == 'scan' else None}

    def publish_status(self, status, png=None):
        with self.lock:
            if self.reset:
                return
            if status == 'ready' and (self.challenge or self.next_login_notice):
                self.store.save_cloud_login_notice(self.account_key, None, 0)
                self.next_login_notice = 0
            self.status, self.png = status, png

    def process(self, browser, batch_id):
        batch = self.store.claim_cloud(batch_id, self.account_key, routed=self.capacity is not None)
        if not batch:
            return
        comments = batch['payload']
        completed = self.store.cloud_deleted(batch_id)
        remaining = [item for item in comments if item['comment_id'] not in completed]
        try:
            video_id = comments[0]['object_id']
            video = self.metadata(video_id)
            if not video or str(video.get('id')) != video_id:
                raise MatchError
            if (len({item['comment_id'] for item in comments}) != len(comments)
                or any(item['platform'] != 'channels' or item['object_id'] != video_id for item in comments)):
                raise MatchError
            if remaining:
                try:
                    export_id = browser.export_id(video)
                except MatchError:
                    self.store.hold_cloud_owner(batch_id)
                    self.notice(f'视频号「{self.account}」无法核验批次 {batch_id} 的作品归属，任务已暂停。请用该作品链接重新绑定正确账号。')
                    return
                if not self.store.bind_cloud_video(video_id, self.account_key):
                    raise MatchError
                browser.verify_comments(export_id, remaining)
        except LoginRequired:
            self.store.wait_cloud(batch_id)
            raise
        except Exception:
            self.store.finish(batch_id, {'status': 'rejected', 'deleted': completed})
            self.notice(f'云端无法核验批次 {batch_id} 的作品或评论，已停止。')
            return
        for item in remaining:
            comment_id = item['comment_id']
            self.store.begin_cloud_item(batch_id, comment_id)
            try:
                browser.delete(export_id, comment_id)
            except LoginRequired:
                self.store.wait_cloud(batch_id, comment_id)
                raise
            except Exception:
                self.store.finish(batch_id, {'status': 'unknown', 'deleted': completed, 'uncertain': comment_id})
                self.notice(f'云端批次 {batch_id} 已确认删除 {len(completed)} 条。另有一条结果不明确，请核对后台。')
                return
            self.store.complete_cloud_item(batch_id, comment_id)
            completed.append(comment_id)
        self.store.finish(batch_id, {'status': 'completed', 'deleted': completed})

    def send_deletion_receipts(self):
        grouped = {}
        for batch_id, comment_id, payload in self.store.deletion_receipts(self.account_key):
            item = next(row for row in json.loads(payload) if row['comment_id'] == comment_id)
            author = str(item.get('author') or '匿名').replace('@', '＠')[:50]
            content = item.get('media_description') if item.get('media_only') else item['content']
            content = str(content or item['content']).replace('@', '＠')[:380]
            title = str(item.get('work_title') or '').replace('@', '＠')[:75]
            topic = f'\n作品：{title}' if title else ''
            header = f'【视频号评论已删除】{self.account}{topic}'
            grouped.setdefault((batch_id, header), []).append((comment_id, f'{author}：{content}'))
        for (batch_id, header), entries in grouped.items():
            message, sent = header, []
            for comment_id, line in entries:
                if sent and len((message + '\n' + line).encode('utf-8')) > 1900:
                    self.notice(message)
                    for cid in sent:
                        self.store.mark_deletion_receipt_sent(batch_id, cid)
                    message, sent = header, []
                message += '\n' + line
                sent.append(comment_id)
            if sent:
                self.notice(message)
                for cid in sent:
                    self.store.mark_deletion_receipt_sent(batch_id, cid)

    def loop(self):
        import fcntl
        from playwright.sync_api import sync_playwright

        self.profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.profile.with_suffix('.lock').open('a') as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            self.restore_login_notice()
            if self.store.recover_cloud(self.account_key):
                try:
                    self.notice('云端执行曾中断，结果不明的批次已停止，请核对视频号后台。')
                except Exception as error:
                    print(f'云端通知发送失败: {type(error).__name__}', flush=True)
            pw = None
            context = None
            browser = None
            verified = None
            opened_at = 0
            wrong_account = False
            slot = False
            idle_since = time.monotonic()
            next_receipt_attempt = 0
            while True:
                if time.monotonic() >= next_receipt_attempt:
                    try:
                        self.send_deletion_receipts()
                        next_receipt_attempt = time.monotonic() + 5
                    except Exception as error:
                        next_receipt_attempt = time.monotonic() + 60
                        print(f'删除结果通知发送失败: {type(error).__name__}', flush=True)
                with self.lock:
                    challenge, status = self.challenge, self.status
                    retry_notice = time.time() >= self.next_login_notice
                    reset, self.reset = self.reset, False
                pending_login = challenge and status != 'ready' and time.time() < challenge[1]
                batches = self.store.confirmed_batches(self.account_key if self.capacity is not None else None) if self.active else []
                waiting = self.active and self.store.cloud_waiting(self.account_key)
                deletion_work = (batches or waiting) and (status == 'ready' or retry_notice)
                work = pending_login or not self.reads.empty() or (self.armed and status == 'ready') or deletion_work
                if work:
                    idle_since = time.monotonic()
                if not work:
                    if context and time.monotonic() - idle_since > 30:
                        try:
                            context.close()
                        except Exception:
                            pass
                        context = browser = None
                        try:
                            pw.stop()
                        except Exception:
                            pass
                        pw = None
                        if slot:
                            self.capacity.release()
                            slot = False
                    self.wake.wait(5)
                    self.wake.clear()
                    continue
                try:
                    if browser is None:
                        if self.capacity and not slot:
                            if not self.capacity.acquire(timeout=2):
                                if reset:
                                    with self.lock:
                                        self.reset = True
                                continue
                            slot = True
                        pw = sync_playwright().start()
                        context = pw.chromium.launch_persistent_context(str(self.profile), headless=True)
                        browser = ChannelsBrowser(context)
                        reset = True
                    if reset:
                        if wrong_account:
                            context.clear_cookies()
                            wrong_account = False
                        verified = None
                        browser.open()
                        opened_at = time.monotonic()
                    browser.page.wait_for_timeout(900)
                    if browser.auth is not None and verified != browser.generation:
                        anchor = self.metadata(self.anchor_id)
                        if not anchor or str(anchor.get('id')) != self.anchor_id:
                            raise MatchError
                        try:
                            browser.export_id(anchor)
                            if not self.store.bind_cloud_video(self.anchor_id, self.account_key):
                                raise MatchError
                        except MatchError:
                            self.publish_status('wrong_account')
                            wrong_account = True
                            browser.auth = None
                            continue
                        verified = browser.generation
                        self.publish_status('ready')
                        self.store.requeue_cloud_owner(self.anchor_id, self.account_key)
                        if self.active:
                            self.store.resume_cloud(self.account_key)
                    if browser.auth is None and pending_login:
                        qr = browser.qr()
                        if qr:
                            self.publish_status('scan', qr)
                    if self.armed and not self.active and browser.auth is not None and verified == browser.generation:
                        if self.enable_if_verified():
                            self.notice(f'视频号「{self.account}」已验证，云端删除执行器已启用。')
                    if not self.reads.empty():
                        if browser.auth is not None and verified == browser.generation:
                            self.finish_read(browser)
                        elif time.monotonic() - opened_at > 8:
                            self.finish_read(error=LoginRequired() if browser.qr() else MatchError())
                    if not self.active:
                        continue
                    batches = self.store.confirmed_batches(self.account_key if self.capacity is not None else None)
                    if browser.auth is not None and verified == browser.generation and batches:
                        if time.monotonic() - opened_at > 60:
                            browser.open()
                            opened_at = time.monotonic()
                            continue
                        self.process(browser, batches[0])
                    elif browser.auth is None and retry_notice and not pending_login and time.monotonic() - opened_at > 8 and (batches or waiting):
                        if browser.qr():
                            self.notify_login_required()
                except LoginRequired:
                    browser.auth = None
                    verified = None
                    opened_at = 0
                except Exception as error:
                    self.finish_read(error=error)
                    print(f'云端浏览器暂不可用: {type(error).__name__}', flush=True)
                    self.publish_status('unavailable')
                    if context:
                        try:
                            context.close()
                        except Exception:
                            pass
                    context = browser = None
                    if pw:
                        try:
                            pw.stop()
                        except Exception:
                            pass
                        pw = None
                    if slot:
                        self.capacity.release()
                        slot = False
                    if self.store.recover_cloud(self.account_key):
                        try:
                            self.notice('云端执行曾中断，结果不明的批次已停止，请核对视频号后台。')
                        except Exception:
                            pass
                    self.wake.wait(10)
