"""批量正文采集：真实SQLite/Repository，仅浏览器网络边界替代。"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from ccnu_pilot.storage import Store
from ccnu_wechat.repository import Repository
try:
    from ccnu_wechat.browser_batch import (fetch_batch, fetch_batch_resilient, BrowserSession,
                                           ProxyQuotaExhausted)
except ImportError:
    fetch_batch = fetch_batch_resilient = BrowserSession = ProxyQuotaExhausted = None

ACCOUNT = {'wechat_account_id': 'WXA-ONE', 'display_name': '学校发布', 'biz_id': 'ABC=',
           'organization_ids': ['ORG-ONE'], 'org_group': 'functional_office', 'authority_tier': 1,
           'review_status': '通过', 'evidence_url': 'https://www.ccnu.edu.cn/wechat.htm', 'enabled': True}
URL1 = 'https://mp.weixin.qq.com/s/one'
URL2 = 'https://mp.weixin.qq.com/s/two'


def response(url, *, biz='ABC=', mid='100', body='学校通知要求学生到指定地点提交申请材料，审核通过后办理相应手续。'):
    return {'status': 'ok', 'http_status': 200, 'url': url, 'images': [],
            'html': f'<h1 id="activity-name">学生申请通知</h1><span id="js_name">学校发布</span>'
                    f'<span id="publish_time">2020-01-01</span><script>var biz="{biz}";var mid="{mid}";var idx="1";</script>'
                    f'<div id="js_content"><p>{body}</p></div>'}


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(fetch_batch, '批量常驻浏览器入口尚未实现')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root/'pilot.sqlite3')
        self.addCleanup(self.store.close)
        self.repo = Repository(self.store)
        self.repo.sync_accounts([ACCOUNT])

    def factory(self, replies, before_fetch=None):
        outer = self
        class Session:
            starts = 0
            closes = 0
            seen = []
            def __init__(self, **kwargs):
                Session.starts += 1
            def __enter__(self):
                return self
            def __exit__(self, *args):
                Session.closes += 1
            def fetch(self, url):
                if before_fetch:
                    before_fetch(url)
                self.seen.append(url)
                item = replies[url]
                if isinstance(item, Exception):
                    raise item
                return item
        return Session

    def test_one_session_commits_each_article_keeps_history_and_skips_done_on_resume(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        self.repo.enqueue(URL2, 'API', 'WXA-ONE')
        def before(url):
            if url == URL2:
                db = __import__('sqlite3').connect(self.root/'pilot.sqlite3')
                try:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM documents').fetchone()[0], 1)
                finally:
                    db.close()
        session = self.factory({URL1: response(URL1), URL2: response(URL2, mid='200')}, before)
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch(self.repo, self.root/'articles', limit=1000, session_factory=session)
            second = fetch_batch(self.repo, self.root/'articles', limit=1000, session_factory=session)
        self.assertEqual(result['succeeded'], 2)
        self.assertEqual(result['remaining'], 0)
        self.assertEqual(second['attempted'], 0)
        self.assertEqual(session.starts, 1)
        self.assertEqual(session.closes, 1)
        self.assertEqual(session.seen, [URL1, URL2])
        self.assertEqual(len(self.store.rows('SELECT * FROM documents')), 2)
        self.assertEqual({r['expected_account'] for r in self.store.rows('SELECT * FROM wx_jobs')}, {'WXA-ONE'})
        self.assertEqual({r['published'] for r in self.store.rows('SELECT * FROM documents')}, {'2020-01-01'})

    def test_challenge_persists_stop_and_restarting_does_not_open_browser(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        self.repo.enqueue(URL2, 'API', 'WXA-ONE')
        session = self.factory({URL1: {'status': 'needs_verification', 'url': URL1, 'http_status': 200}})
        result = fetch_batch(self.repo, self.root/'articles', limit=1000, session_factory=session)
        self.assertEqual(result['status'], 'paused')
        self.assertEqual(session.seen, [URL1])
        self.assertTrue(self.store.is_paused('mp.weixin.qq.com'))
        second = fetch_batch(self.repo, self.root/'articles', limit=1000, session_factory=session)
        self.assertEqual(second['status'], 'paused')
        self.assertEqual(session.starts, 1)
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL2,))[0]['status'], 'pending')

    def test_http_429_stops_even_if_result_says_ok(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        self.repo.enqueue(URL2, 'API', 'WXA-ONE')
        reply = response(URL1)
        reply['http_status'] = 429
        session = self.factory({URL1: reply})
        result = fetch_batch(self.repo, self.root/'articles', limit=1000, session_factory=session)
        self.assertEqual(result['status'], 'paused')
        self.assertEqual(self.store.rows('SELECT * FROM documents'), [])

    def test_timeout_preserves_old_body_and_worker_failure_stops_batch(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        self.repo.capture(URL1, response(URL1)['html'].encode())
        self.repo.enqueue(URL1, 'refresh', 'WXA-ONE', force=True)
        self.repo.enqueue(URL2, 'API', 'WXA-ONE')
        session = self.factory({URL1: TimeoutError('worker timed out')})
        result = fetch_batch(self.repo, self.root/'articles', limit=1000, session_factory=session)
        self.assertEqual(result['failed'], 1)
        self.assertEqual(len(self.store.rows('SELECT * FROM documents')), 1)
        self.assertEqual(session.seen, [URL1])
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL2,))[0]['status'], 'pending')

    def test_unverified_expected_account_is_not_reported_successful(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        session = self.factory({URL1: response(URL1, biz='OTHER')})
        result = fetch_batch(self.repo, self.root/'articles', limit=1000, session_factory=session)
        self.assertEqual(result['succeeded'], 0)
        self.assertEqual(result['failed'], 1)
        self.assertEqual(self.store.rows('SELECT * FROM documents'), [])
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs')[0]['status'], 'identity_mismatch')

    def test_limit_and_scope_only_consume_selected_pending_jobs(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        self.repo.enqueue(URL2, 'API', 'WXA-OTHER')
        session = self.factory({URL1: response(URL1)})
        result = fetch_batch(self.repo, self.root/'articles', limit=1, account_ids=['WXA-ONE'], session_factory=session)
        self.assertEqual(result['succeeded'], 1)
        self.assertEqual(result['remaining'], 0)
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL2,))[0]['status'], 'pending')
        with self.assertRaises(ValueError):
            fetch_batch(self.repo, self.root/'articles', limit=0, session_factory=session)

    def test_media_only_archives_html_without_claiming_text_and_delete_keeps_evidence(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        media = response(URL1, body='<img data-src="https://mmbiz.qpic.cn/a.png">')
        media['status'] = 'media_only'
        session = self.factory({URL1: media})
        result = fetch_batch(self.repo, self.root/'articles', limit=1, session_factory=session)
        self.assertEqual(result['terminal'], 1)
        self.assertEqual(self.store.rows('SELECT content_status FROM wx_articles')[0]['content_status'], 'pending_ocr')
        self.assertEqual(self.store.rows('SELECT * FROM documents'), [])
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs')[0]['status'], 'media_only')
        self.repo.enqueue(URL2, 'API', 'WXA-ONE')
        deleted = {'status': 'deleted', 'url': URL2, 'http_status': 200, 'html': '<body>该内容已被发布者删除</body>'}
        result = fetch_batch(self.repo, self.root/'articles', limit=1, session_factory=self.factory({URL2: deleted}))
        self.assertEqual(result['terminal'], 1)
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL2,))[0]['status'], 'deleted')
        manifest = json.loads(next((self.root/'articles'/'unreadable').glob('*.json')).read_text())
        self.assertIn(manifest['status'], {'deleted', 'media_only'})

    def test_video_only_without_parser_blocks_is_stored_as_terminal_original(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        media = response(URL1)
        media['status'] = 'media_only'
        media['html'] = media['html'].replace('<p>学校通知要求学生到指定地点提交申请材料，审核通过后办理相应手续。</p>', '<video></video>')
        result = fetch_batch(self.repo, self.root/'articles', limit=1, session_factory=self.factory({URL1: media}))
        self.assertEqual(result['terminal'], 1)
        self.assertEqual(result['failed'], 0)
        self.assertEqual(self.store.rows('SELECT * FROM documents'), [])
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs')[0]['status'], 'media_only')
        self.assertIn(b'<video>', self.store.rows('SELECT html FROM wx_browser_unreadable')[0]['html'])

    def test_wrong_account_media_is_not_accepted_as_terminal(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        media = response(URL1, biz='OTHER', body='<img data-src="https://mmbiz.qpic.cn/a.png">')
        media['status'] = 'media_only'
        result = fetch_batch(self.repo, self.root/'articles', limit=1, session_factory=self.factory({URL1: media}))
        self.assertEqual(result['terminal'], 0)
        self.assertEqual(result['failed'], 1)

    def test_resume_with_failed_jobs_is_incomplete_even_when_no_pending_jobs(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        with self.store.db:
            self.store.db.execute("UPDATE wx_jobs SET status='identity_mismatch' WHERE url=?", (URL1,))
        session = self.factory({})
        result = fetch_batch(self.repo, self.root/'articles', limit=1, session_factory=session)
        self.assertEqual(result['status'], 'incomplete')
        self.assertEqual(result['unresolved'], 1)
        self.assertEqual(result['attempted'], 0)
        self.assertEqual(session.starts, 0)


    def test_page_identity_matches_original_id_when_account_has_custom_wechat_id(self):
        gh = {**ACCOUNT, 'wechat_account_id': 'WXA-GH', 'biz_id': '', 'wechat_id': 'customname',
              'original_id': 'gh_test123'}
        self.repo.sync_accounts([gh])
        self.repo.enqueue(URL1, 'API', 'WXA-GH')
        html = response(URL1)['html'].replace('var biz="ABC=";', 'var biz="OTHERZ=";var user_name="gh_test123";')
        result = fetch_batch(self.repo, self.root/'articles', limit=1,
                             session_factory=self.factory({URL1: {**response(URL1), 'html': html}}))
        self.assertEqual(result['succeeded'], 1)
        row = self.store.rows('SELECT account_id, content_status, metadata FROM wx_articles')[0]
        self.assertEqual(row['account_id'], 'WXA-GH')
        self.assertEqual(row['content_status'], 'readable')
        self.assertEqual(json.loads(row['metadata'])['identity_claim'], 'page')
        self.assertEqual(len(self.store.rows('SELECT * FROM documents')), 1)

    def test_queue_source_claims_when_page_identity_cannot_be_resolved(self):
        queued = {**ACCOUNT, 'wechat_account_id': 'WXA-Q', 'biz_id': '', 'wechat_id': 'customname',
                  'original_id': 'gh_other'}
        self.repo.sync_accounts([queued])
        self.repo.enqueue(URL1, 'API', 'WXA-Q')
        result = fetch_batch(self.repo, self.root/'articles', limit=1,
                             session_factory=self.factory({URL1: response(URL1)}))
        self.assertEqual(result['succeeded'], 1)
        row = self.store.rows('SELECT account_id, content_status, metadata FROM wx_articles')[0]
        self.assertEqual(row['account_id'], 'WXA-Q')
        self.assertEqual(row['content_status'], 'readable')
        self.assertEqual(json.loads(row['metadata'])['identity_claim'], 'queue')
        self.assertEqual(len(self.store.rows('SELECT * FROM documents')), 1)
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs')[0]['status'], 'done')

    def test_page_biz_conflict_is_not_claimed_from_queue(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        result = fetch_batch(self.repo, self.root/'articles', limit=1,
                             session_factory=self.factory({URL1: response(URL1, biz='OTHER')}))
        self.assertEqual(result['succeeded'], 0)
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs')[0]['status'], 'identity_mismatch')
        self.assertEqual(self.store.rows('SELECT * FROM documents'), [])

    def test_retry_failed_does_not_requeue_identity_mismatch(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        with self.store.db:
            self.store.db.execute("UPDATE wx_jobs SET status='identity_mismatch' WHERE url=?", (URL1,))
        fetch_batch(self.repo, self.root/'articles', limit=1, retry_failed=True,
                    session_factory=self.factory({}))
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL1,))[0]['status'],
                         'identity_mismatch')


    def test_resume_does_not_requeue_url_with_archived_body(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        fetch_batch(self.repo, self.root/'articles', limit=1,
                    session_factory=self.factory({URL1: response(URL1)}))
        with self.store.db:
            self.store.db.execute("UPDATE wx_jobs SET status='needs_verification' WHERE url=?", (URL1,))
        result = fetch_batch(self.repo, self.root/'articles', limit=1, resume=True,
                             session_factory=self.factory({}))
        self.assertEqual(result['attempted'], 0)
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL1,))[0]['status'],
                         'needs_verification')

    def test_retry_failed_does_not_requeue_url_with_archived_body(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        fetch_batch(self.repo, self.root/'articles', limit=1,
                    session_factory=self.factory({URL1: response(URL1)}))
        with self.store.db:
            self.store.db.execute("UPDATE wx_jobs SET status='timeout' WHERE url=?", (URL1,))
        result = fetch_batch(self.repo, self.root/'articles', limit=1, retry_failed=True,
                             session_factory=self.factory({}))
        self.assertEqual(result['attempted'], 0)
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL1,))[0]['status'],
                         'timeout')


    def test_proxy_quota_exhaustion_aborts_resilient_crawl(self):
        urls = [f'https://mp.weixin.qq.com/s/q{i}' for i in range(4)]
        for u in urls:
            self.repo.enqueue(u, 'API', 'WXA-ONE')
        replies = {u: {'status': 'browser_error', 'url': u, 'detail': 'net::ERR_TUNNEL_CONNECTION_FAILED'}
                   for u in urls}
        def provider():
            raise ProxyQuotaExhausted('当前业务无可用余量，可升级订单')
        with patch('ccnu_wechat.browser.time.sleep'):
            with self.assertRaises(ProxyQuotaExhausted):
                fetch_batch_resilient(self.repo, self.root/'articles', limit=10,
                    session_factory=self.factory(replies), error_rotate=True,
                    max_consecutive_errors=3, proxy={'server': 'http://old:1'},
                    proxy_provider=provider, crash_cooldown_seconds=0, sleep_fn=lambda *_: None)


class SessionProtocolTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(BrowserSession, '常驻worker会话尚未实现')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def worker(self, action):
        script = self.root/'worker.py'
        script.write_text('import json,sys,time\nfor line in sys.stdin:\n m=json.loads(line)\n'
            ' if m["action"]=="close":break\n'
            ' if m["action"]=="init":print(json.dumps({"status":"ready"}),flush=True);continue\n'
            +action+'\n')
        original = subprocess.Popen
        return patch('ccnu_wechat.browser_batch.subprocess.Popen',
            side_effect=lambda *args, **kwargs: original([sys.executable, str(script)], **kwargs))

    def test_protocol_uses_one_live_process_and_closes_it(self):
        with self.worker(' print(json.dumps({"status":"ok","url":m["url"],"html":"正文"}),flush=True)'):
            with BrowserSession(self.root/'profile') as session:
                process = session.process
                self.assertEqual(session.fetch(URL1)['url'], URL1)
                self.assertEqual(session.fetch(URL2)['url'], URL2)
                self.assertIs(session.process, process)
                self.assertIsNone(process.poll())
            self.assertIsNotNone(process.poll())

    def test_protocol_timeout_terminates_worker(self):
        with self.worker(' time.sleep(30)'):
            with BrowserSession(self.root/'profile') as session:
                process = session.process
                session.timeout = 0.05
                with self.assertRaises(TimeoutError):
                    session.fetch(URL1)
                self.assertIsNotNone(process.poll())

    def test_protocol_rejects_oversized_response_without_unbounded_read(self):
        with self.worker(' print("x"*200,flush=True)'), patch('ccnu_wechat.browser_batch.MAX_MESSAGE', 100):
            with BrowserSession(self.root/'profile') as session:
                with self.assertRaises(RuntimeError):
                    session.fetch(URL1)

    def test_worker_eof_is_reported_without_hanging(self):
        with self.worker(' sys.exit(0)'):
            with BrowserSession(self.root/'profile') as session:
                with self.assertRaises(RuntimeError):
                    session.fetch(URL1)


class ResilientTests(unittest.TestCase):
    """监督式采集：崩溃重启仅重试当轮失败、换新配置；验证码按冷却限次数；限流立即停批。"""

    def setUp(self):
        self.assertIsNotNone(fetch_batch_resilient, '监督式批量入口尚未实现')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root/'pilot.sqlite3')
        self.addCleanup(self.store.close)
        self.repo = Repository(self.store)
        self.repo.sync_accounts([ACCOUNT])

    def factory(self, stages):
        """stages[i] 是第 i 次浏览器会话的 url->回复|异常 映射；记录每次会话的 profile 与消费顺序。"""
        outer = self
        class Session:
            starts = 0
            closes = 0
            profiles = []
            seen = []
            def __init__(self, **kwargs):
                Session.starts += 1
                Session.profiles.append(str(kwargs.get('profile')))
            def __enter__(self):
                return self
            def __exit__(self, *args):
                Session.closes += 1
            def fetch(self, url):
                Session.seen.append(url)
                item = stages[min(Session.starts - 1, len(stages) - 1)][url]
                if isinstance(item, Exception):
                    raise item
                return item
        return Session

    def sleeping(self, record):
        def sleep_fn(seconds):
            record.append(seconds)
        return sleep_fn

    def test_crash_restart_reuses_only_failed_job_and_rotates_profile(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        self.repo.enqueue(URL2, 'API', 'WXA-ONE')
        session = self.factory([{URL1: RuntimeError('worker died'), URL2: response(URL2)},
                                {URL1: response(URL1), URL2: response(URL2, mid='200')}])
        sleeps = []
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch_resilient(self.repo, self.root/'articles', limit=1000,
                session_factory=session, max_crash_restarts=3, restart_cap_per_hour=10,
                crash_cooldown_seconds=60, sleep_fn=self.sleeping(sleeps))
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['succeeded'], 2)
        self.assertEqual(result['restarts'], 1)
        self.assertEqual(session.starts, 2)
        self.assertEqual(sleeps, [60])
        self.assertNotEqual(session.profiles[0], session.profiles[1])
        self.assertEqual(session.seen, [URL1, URL1, URL2])
        self.assertEqual(len(self.store.rows('SELECT * FROM documents')), 2)
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL2,))[0]['status'], 'done')
        self.assertTrue(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL1,))[0]['status'] == 'done')

    def test_crash_restart_cap_stops_for_human(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        session = self.factory([{URL1: RuntimeError('worker died')}, {URL1: RuntimeError('worker died')}])
        sleeps = []
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch_resilient(self.repo, self.root/'articles', limit=1000,
                session_factory=session, max_crash_restarts=1, restart_cap_per_hour=10,
                crash_cooldown_seconds=60, sleep_fn=self.sleeping(sleeps))
        self.assertEqual(result['status'], 'stopped')
        self.assertEqual(result['stop_reason'], 'crash_restarts_exhausted')
        self.assertEqual(result['restarts'], 1)
        self.assertEqual(session.starts, 2)
        self.assertEqual(sleeps, [60])
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL1,))[0]['status'], 'failed')

    def test_verification_cools_down_then_retries_with_resume(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        self.repo.enqueue(URL2, 'API', 'WXA-ONE')
        challenge = {'status': 'needs_verification', 'url': URL1, 'http_status': 200}
        session = self.factory([{URL1: challenge},
                                {URL1: response(URL1), URL2: response(URL2, mid='200')}])
        sleeps = []
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch_resilient(self.repo, self.root/'articles', limit=1000,
                session_factory=session, verification_retries=1, restart_cap_per_hour=10,
                verification_cooldown_seconds=1800, sleep_fn=self.sleeping(sleeps))
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['succeeded'], 2)
        self.assertEqual(result['verification_retries_used'], 1)
        self.assertEqual(sleeps, [1800])
        self.assertEqual(session.starts, 2)
        self.assertFalse(self.store.is_paused('mp.weixin.qq.com'))
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL2,))[0]['status'], 'done')

    def test_rate_limited_stops_immediately_without_restart(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        limited = {'status': 'rate_limited', 'url': URL1, 'http_status': 200, 'detail': '尝试太多'}
        session = self.factory([{URL1: limited}])
        sleeps = []
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch_resilient(self.repo, self.root/'articles', limit=1000,
                session_factory=session, verification_retries=5, restart_cap_per_hour=10,
                sleep_fn=self.sleeping(sleeps))
        self.assertEqual(result['status'], 'paused')
        self.assertEqual(result['stop_reason'], 'rate_limited')
        self.assertEqual(session.starts, 1)
        self.assertEqual(sleeps, [])
        self.assertTrue(self.store.is_paused('mp.weixin.qq.com'))

    def test_verification_retries_exhausted_leave_persistent_pause(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        challenge = {'status': 'needs_verification', 'url': URL1, 'http_status': 200}
        session = self.factory([{URL1: challenge}, {URL1: challenge}])
        sleeps = []
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch_resilient(self.repo, self.root/'articles', limit=1000,
                session_factory=session, verification_retries=1, restart_cap_per_hour=10,
                verification_cooldown_seconds=1800, sleep_fn=self.sleeping(sleeps))
        self.assertEqual(result['status'], 'stopped')
        self.assertEqual(result['stop_reason'], 'verification_retries_exhausted')
        self.assertEqual(session.starts, 2)
        self.assertTrue(self.store.is_paused('mp.weixin.qq.com'))

    def test_hourly_restart_cap_stops_repeated_crashes(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        crash = [RuntimeError('worker died')]
        session = self.factory([{URL1: crash[0]}, {URL1: crash[0]}, {URL1: crash[0]}])
        sleeps = []
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch_resilient(self.repo, self.root/'articles', limit=1000,
                session_factory=session, max_crash_restarts=10, restart_cap_per_hour=2,
                crash_cooldown_seconds=60, sleep_fn=self.sleeping(sleeps), clock=lambda: 1000.0)
        self.assertEqual(result['status'], 'stopped')
        self.assertEqual(result['stop_reason'], 'restart_cap')
        self.assertEqual(session.starts, 3)
        self.assertEqual(session.closes, 3)

    def test_identity_mismatch_is_not_auto_retried(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        self.repo.enqueue(URL2, 'API', 'WXA-ONE')
        session = self.factory([{URL1: response(URL1, biz='OTHER'), URL2: response(URL2, mid='200')}])
        sleeps = []
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch_resilient(self.repo, self.root/'articles', limit=1000,
                session_factory=session, max_crash_restarts=3, restart_cap_per_hour=10,
                sleep_fn=self.sleeping(sleeps))
        self.assertEqual(result['status'], 'incomplete')
        self.assertEqual(result['succeeded'], 1)
        self.assertEqual(result['restarts'], 0)
        self.assertEqual(sleeps, [])
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL1,))[0]['status'], 'identity_mismatch')

    def test_stuck_article_is_skipped_after_budget_and_run_finishes(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        self.repo.enqueue(URL2, 'API', 'WXA-ONE')
        crash = RuntimeError('worker died')
        session = self.factory([{URL1: crash, URL2: response(URL2, mid='200')},
                                {URL1: crash},
                                {URL1: crash},
                                {URL2: response(URL2, mid='200')}])
        sleeps = []
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch_resilient(self.repo, self.root/'articles', limit=1000,
                session_factory=session, max_crash_restarts=10, restart_cap_per_hour=10,
                crash_cooldown_seconds=60, sleep_fn=self.sleeping(sleeps),
                max_article_attempts=3)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['succeeded'], 1)
        self.assertEqual(result['skipped'], 1)
        self.assertEqual(result['restarts'], 2)
        self.assertEqual(sleeps, [60, 60])
        row = self.store.rows('SELECT status, attempts, detail FROM wx_jobs WHERE url=?', (URL1,))[0]
        self.assertEqual(row['status'], 'skipped')
        self.assertEqual(row['attempts'], 3)
        self.assertIn('已跳过', row['detail'])

    def test_failed_article_recovers_within_budget(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        crash = RuntimeError('worker died')
        session = self.factory([{URL1: crash}, {URL1: response(URL1)}])
        sleeps = []
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch_resilient(self.repo, self.root/'articles', limit=1000,
                session_factory=session, max_crash_restarts=3, restart_cap_per_hour=10,
                sleep_fn=self.sleeping(sleeps), max_article_attempts=3)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['succeeded'], 1)
        self.assertEqual(result['skipped'], 0)
        self.assertEqual(result['restarts'], 1)
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL1,))[0]['status'], 'done')


class ParallelTests(unittest.TestCase):
    """并行对照实验：分片作用域、原子预约节流、并发全局停批联动、视口与自动化标记透传。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root/'pilot.sqlite3')
        self.addCleanup(self.store.close)
        self.repo = Repository(self.store)
        self.repo.sync_accounts([ACCOUNT])

    def factory(self, replies, before_fetch=None):
        outer = self
        class Session:
            starts = 0
            closes = 0
            seen = []
            def __init__(self, **kwargs):
                Session.starts += 1
            def __enter__(self):
                return self
            def __exit__(self, *args):
                Session.closes += 1
            def fetch(self, url):
                if before_fetch:
                    before_fetch(url)
                self.seen.append(url)
                item = replies[url]
                if isinstance(item, Exception):
                    raise item
                return item
        return Session

    def test_record_request_reservation_keeps_global_gap(self):
        first = self.store.record_request('mp.weixin.qq.com', URL1, min_gap=5)
        second = self.store.record_request('mp.weixin.qq.com', URL2, min_gap=5)
        rows = {r['id']: r for r in self.store.rows("SELECT * FROM requests WHERE host='mp.weixin.qq.com'")}
        self.assertGreaterEqual(rows[second]['started'] - rows[first]['started'], 4.99)

    def test_shard_scopes_jobs_and_preserves_other_shard(self):
        for url in (URL1, URL2):
            self.repo.enqueue(url, 'API', 'WXA-ONE')
        session = self.factory({URL1: response(URL1), URL2: response(URL2, mid='200')})
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch(self.repo, self.root/'articles', limit=1000, shard=(2, 1), session_factory=session)
        self.assertEqual(result['succeeded'], 1)
        self.assertEqual(session.seen, [URL1])
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL2,))[0]['status'], 'pending')

    def test_shard_validation_rejects_bad_partition(self):
        with self.assertRaises(ValueError):
            fetch_batch(self.repo, self.root/'articles', shard=(2, 2))

    def test_peer_pause_stops_worker_before_next_article(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        self.repo.enqueue(URL2, 'API', 'WXA-ONE')
        def flag_pause(url):
            if url == URL1:
                with self.store.db:
                    self.store.db.execute("INSERT INTO host_pauses VALUES('mp.weixin.qq.com',?, 'rate_limited','')", (URL1,))
        session = self.factory({URL1: response(URL1), URL2: response(URL2, mid='200')}, flag_pause)
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch(self.repo, self.root/'articles', limit=1000, session_factory=session)
        self.assertEqual(result['status'], 'paused')
        self.assertEqual(session.seen, [URL1])
        self.assertTrue(self.store.is_paused('mp.weixin.qq.com'))
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL2,))[0]['status'], 'pending')

    def test_verification_is_skipped_and_batch_continues(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        self.repo.enqueue(URL2, 'API', 'WXA-ONE')
        replies = {URL1: {'status': 'needs_verification', 'url': URL1, 'http_status': 200, 'detail': '验证'},
                   URL2: response(URL2)}
        session = self.factory(replies)
        result = fetch_batch(self.repo, self.root/'articles', limit=1000, session_factory=session,
                             max_verification_skips=3)
        self.assertEqual(session.seen, [URL1, URL2])
        self.assertEqual(result['succeeded'], 1)
        self.assertEqual(result['status'], 'incomplete')
        self.assertFalse(self.store.is_paused('mp.weixin.qq.com'))
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL1,))[0]['status'],
                         'needs_verification')

    def test_consecutive_verification_reaches_limit_and_pauses(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        self.repo.enqueue(URL2, 'API', 'WXA-ONE')
        replies = {URL1: {'status': 'needs_verification', 'url': URL1, 'http_status': 200, 'detail': '验证'},
                   URL2: {'status': 'needs_verification', 'url': URL2, 'http_status': 200, 'detail': '验证'}}
        session = self.factory(replies)
        result = fetch_batch(self.repo, self.root/'articles', limit=1000, session_factory=session,
                             max_verification_skips=2)
        self.assertEqual(session.seen, [URL1, URL2])
        self.assertEqual(result['status'], 'paused')
        self.assertTrue(self.store.is_paused('mp.weixin.qq.com'))

    def test_session_options_carry_viewport_and_blink_flag(self):
        session = BrowserSession(self.root/'profile', viewport=[1280, 800], blink_automation_off=True,
                                 article_timeout_seconds=10)
        self.assertEqual(session.options['viewport'], [1280, 800])
        self.assertIs(session.options['blink_automation_off'], True)
        self.assertEqual(session.options['article_timeout_seconds'], 10)
        with self.assertRaises(ValueError):
            BrowserSession(self.root/'profile', viewport=[1200])
        with self.assertRaises(ValueError):
            BrowserSession(self.root/'profile', article_timeout_seconds=301)


if __name__ == '__main__':
    unittest.main()

class ExplicitResumeTests(unittest.TestCase):
    setUp=BatchTests.setUp
    factory=BatchTests.factory
    def test_resume_requeues_only_requested_account_and_keeps_success(self):
        self.repo.enqueue(URL1,'API','WXA-ONE');self.repo.enqueue(URL2,'API','WXA-OTHER')
        with self.repo.db:
            self.repo.db.execute("UPDATE wx_jobs SET status='needs_verification'")
            self.repo.db.execute("INSERT INTO host_pauses VALUES('mp.weixin.qq.com',?,'needs_verification','')",(URL1,))
        session=self.factory({URL1:response(URL1)})
        result=fetch_batch(self.repo,self.root/'out',resume=True,account_ids=['WXA-ONE'],session_factory=session)
        self.assertEqual(result['succeeded'],1)
        self.assertEqual(self.repo.db.execute('SELECT status FROM wx_jobs WHERE url=?',(URL2,)).fetchone()[0],'needs_verification')
        self.assertFalse(self.store.is_paused('mp.weixin.qq.com'))
    def test_retry_failed_requeues_only_failures_and_skips_done(self):
        self.repo.enqueue(URL1,'API','WXA-ONE');self.repo.enqueue(URL2,'API','WXA-ONE')
        with self.repo.db:
            self.repo.db.execute("UPDATE wx_jobs SET status='failed' WHERE url=?",(URL1,))
            self.repo.db.execute("UPDATE wx_jobs SET status='done' WHERE url=?",(URL2,))
        session=self.factory({URL1:response(URL1)})
        result=fetch_batch(self.repo,self.root/'out',retry_failed=True,account_ids=['WXA-ONE'],session_factory=session)
        self.assertEqual(result['succeeded'],1);self.assertEqual(session.seen,[URL1])

    def test_min_gap_seconds_is_configurable_and_validated(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        self.repo.enqueue(URL2, 'API', 'WXA-ONE')
        session = self.factory({URL1: response(URL1), URL2: response(URL2, mid='200')})
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch(self.repo, self.root/'articles', limit=2, min_gap_seconds=3.5,
                                 session_factory=session)
        self.assertEqual(result['succeeded'], 2)
        rows = self.store.rows("SELECT started FROM requests WHERE host='mp.weixin.qq.com' ORDER BY started")
        self.assertGreaterEqual(rows[1]['started'] - rows[0]['started'], 3.49)
        with self.assertRaises(ValueError):
            fetch_batch(self.repo, self.root/'articles', limit=1, min_gap_seconds=0.1, session_factory=session)

    def test_proxy_is_passed_to_browser_session(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        captured = {}
        class Sess:
            def __init__(self, **kw):
                captured.update(kw)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def fetch(self, url):
                return response(url)
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch(self.repo, self.root/'articles', limit=1, session_factory=Sess,
                                 proxy={'server':'http://1.2.3.4:8080','username':'u','password':'p'})
        self.assertEqual(result['succeeded'], 1)
        self.assertEqual(captured.get('proxy'), {'server':'http://1.2.3.4:8080','username':'u','password':'p'})

    def test_rotation_removes_previous_restart_profile(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        base = self.root/'profile-base'
        base.mkdir()
        class Sess:
            def __init__(self, profile=None, **kw):
                Path(profile).mkdir(parents=True, exist_ok=True)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def fetch(self, url):
                raise RuntimeError('worker died')
        with patch('ccnu_wechat.browser.time.sleep'):
            fetch_batch_resilient(self.repo, self.root/'articles', limit=1000, profile=base,
                session_factory=Sess, max_crash_restarts=2, restart_cap_per_hour=10,
                crash_cooldown_seconds=0, sleep_fn=lambda *_: None)
        self.assertTrue(base.exists(), '基础 profile 不能被删')
        self.assertFalse((self.root/'profile-base.restart1').exists(), '上一次 restart profile 应在换新时清理')

    def test_sync_accounts_skips_reprojection_when_metadata_unchanged(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        with patch('ccnu_wechat.browser.time.sleep'):
            fetch_batch(self.repo, self.root/'articles', limit=1, session_factory=self.factory({URL1: response(URL1)}))
        with patch.object(Repository, '_project', side_effect=AssertionError('账号未变时不应重投影')):
            self.repo.sync_accounts([dict(ACCOUNT)])
        self.assertEqual(self.store.rows("SELECT status FROM wx_jobs WHERE url=?", (URL1,))[0]['status'], 'done')

    def test_verification_rotate_reports_rotate_without_global_pause(self):
        urls = [f'https://mp.weixin.qq.com/s/v{i}' for i in range(11)]
        for u in urls:
            self.repo.enqueue(u, 'API', 'WXA-ONE')
        replies = {u: {'status': 'needs_verification', 'url': u, 'http_status': 200} for u in urls}
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch(self.repo, self.root/'articles', limit=20, max_verification_skips=10,
                                 verification_rotate=True, session_factory=self.factory(replies))
        self.assertEqual(result['status'], 'rotate')
        self.assertEqual(self.store.rows('SELECT * FROM host_pauses'), [])

    def test_five_consecutive_browser_errors_request_ip_rotation(self):
        urls = [f'https://mp.weixin.qq.com/s/e{i}' for i in range(5)]
        for u in urls:
            self.repo.enqueue(u, 'API', 'WXA-ONE')
        replies = {u: {'status': 'browser_error', 'url': u, 'detail': 'net::ERR_TUNNEL_CONNECTION_FAILED'} for u in urls}
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch(self.repo, self.root/'articles', limit=10, error_rotate=True,
                                 max_consecutive_errors=5, session_factory=self.factory(replies))
        self.assertEqual(result['status'], 'rotate')
        self.assertEqual(result['stop_reason'], 'browser_error_rotate')
        self.assertEqual(self.store.rows('SELECT * FROM host_pauses'), [])

    def test_error_rotation_switches_proxy_and_retries_failed(self):
        instances = []
        class Sess:
            calls = 0
            def __init__(self, proxy=None, **kw):
                self.proxy = proxy
                instances.append(proxy)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def fetch(self, url):
                Sess.calls += 1
                if Sess.calls <= 5:
                    return {'status': 'browser_error', 'url': url, 'detail': 'net::ERR_TUNNEL_CONNECTION_FAILED'}
                return response(url)
        urls = [f'https://mp.weixin.qq.com/s/x{i}' for i in range(5)]
        for i, u in enumerate(urls):
            self.repo.enqueue(u, 'API', 'WXA-ONE')
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch_resilient(self.repo, self.root/'articles', limit=10, profile=self.root/'p',
                session_factory=Sess, error_rotate=True, max_consecutive_errors=5,
                proxy={'server': 'http://old:1'}, proxy_provider=lambda: {'server': 'http://new:1'},
                crash_cooldown_seconds=0, sleep_fn=lambda *_: None)
        self.assertEqual(result['status'], 'ok')
        self.assertGreaterEqual(len(instances), 2)
        self.assertEqual(instances[0], {'server': 'http://old:1'})
        self.assertEqual(instances[-1], {'server': 'http://new:1'})
        self.assertEqual(result['error_rotations'], 1)

    def test_request_reservation_is_per_proxy_bucket(self):
        a = self.store.record_request('mp.weixin.qq.com', URL1, min_gap=3.5, bucket='http://1.1.1.1:1')
        b = self.store.record_request('mp.weixin.qq.com', URL2, min_gap=3.5, bucket='http://2.2.2.2:2')
        rows = {r['id']: r for r in self.store.rows("SELECT * FROM requests WHERE host='mp.weixin.qq.com'")}
        self.assertLess(abs(rows[b]['started'] - rows[a]['started']), 1.0, '不同出口不应互相排队')
        c = self.store.record_request('mp.weixin.qq.com', URL2, min_gap=3.5, bucket='http://1.1.1.1:1')
        rows = {r['id']: r for r in self.store.rows("SELECT * FROM requests WHERE host='mp.weixin.qq.com'")}
        self.assertGreaterEqual(rows[c]['started'] - rows[a]['started'], 3.49, '同一出口仍需 3.5 秒间隔')

    def test_request_bucket_uses_proxy_server(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        with patch('ccnu_wechat.browser.time.sleep'):
            fetch_batch(self.repo, self.root/'articles', limit=1,
                        session_factory=self.factory({URL1: response(URL1)}),
                        proxy={'server': 'http://9.9.9.9:9'})
        row = self.store.rows("SELECT bucket FROM requests WHERE host='mp.weixin.qq.com'")[0]
        self.assertEqual(row['bucket'], 'http://9.9.9.9:9')

    def test_verification_window_rotates_after_six_in_ten(self):
        statuses = ['needs_verification'] * 6 + ['ok'] * 4
        urls = [f'https://mp.weixin.qq.com/s/w{i}' for i in range(10)]
        replies = {}
        for i, (u, st) in enumerate(zip(urls, statuses)):
            replies[u] = ({'status': 'needs_verification', 'url': u, 'http_status': 200}
                          if st == 'needs_verification' else response(u, mid=str(i)))
            self.repo.enqueue(u, 'API', 'WXA-ONE')
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch(self.repo, self.root/'articles', limit=20, verification_rotate=True,
                                 max_verification_skips=10, verification_window=10,
                                 verification_window_max=5, session_factory=self.factory(replies))
        self.assertEqual(result['status'], 'rotate')
        self.assertEqual(result['stop_reason'], 'verification_window_rotate')
        self.assertEqual(self.store.rows('SELECT * FROM host_pauses'), [])

    def test_verification_window_does_not_rotate_at_five_in_ten(self):
        statuses = ['needs_verification'] * 5 + ['ok'] * 5
        urls = [f'https://mp.weixin.qq.com/s/x{i}' for i in range(10)]
        replies = {}
        for i, (u, st) in enumerate(zip(urls, statuses)):
            replies[u] = ({'status': 'needs_verification', 'url': u, 'http_status': 200}
                          if st == 'needs_verification' else response(u, mid=str(100 + i)))
            self.repo.enqueue(u, 'API', 'WXA-ONE')
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch(self.repo, self.root/'articles', limit=20, verification_rotate=True,
                                 max_verification_skips=10, verification_window=10,
                                 verification_window_max=5, session_factory=self.factory(replies))
        self.assertNotEqual(result['status'], 'rotate')

    def test_clear_pause_only_keeps_verification_jobs(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        with self.store.db:
            self.store.db.execute("UPDATE wx_jobs SET status='needs_verification' WHERE url=?", (URL1,))
            self.store.db.execute("INSERT OR REPLACE INTO host_pauses VALUES('mp.weixin.qq.com',?, 'needs_verification','')", (URL1,))
        fetch_batch(self.repo, self.root/'articles', limit=1, clear_pause_only=True, resume=True)
        self.assertEqual(self.store.rows('SELECT * FROM host_pauses'), [])
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL1,))[0]['status'], 'needs_verification')

    def test_verification_attempt_limit_puts_url_in_cooldown(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        with self.store.db:
            self.store.db.execute("UPDATE wx_jobs SET attempts=2 WHERE url=?", (URL1,))
        replies = {URL1: {'status': 'needs_verification', 'url': URL1, 'http_status': 200}}
        with patch('ccnu_wechat.browser.time.sleep'):
            fetch_batch(self.repo, self.root/'articles', limit=1, max_verification_skips=10,
                        max_verification_attempts=3, session_factory=self.factory(replies))
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL1,))[0]['status'], 'cooldown')
        self.assertEqual(len(self.store.rows('SELECT * FROM wx_url_cooldown')), 1)

    def test_verification_attempts_accumulate_across_runs(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        replies = {URL1: {'status': 'needs_verification', 'url': URL1, 'http_status': 200}}
        with patch('ccnu_wechat.browser.time.sleep'):
            for expected in (1, 2):
                fetch_batch(self.repo, self.root/'articles', limit=1, max_verification_skips=10,
                            max_verification_attempts=3, session_factory=self.factory(replies))
                row = self.store.rows('SELECT status,attempts FROM wx_jobs WHERE url=?', (URL1,))[0]
                self.assertEqual((row['status'], row['attempts']), ('needs_verification', expected))
                # 模拟把该 URL 重新放回队列（不重置 attempts），验证计数会累积到冷却阈值。
                with self.store.db:
                    self.store.db.execute("UPDATE wx_jobs SET status='pending' WHERE url=?", (URL1,))
            fetch_batch(self.repo, self.root/'articles', limit=1, max_verification_skips=10,
                        max_verification_attempts=3, session_factory=self.factory(replies))
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs WHERE url=?', (URL1,))[0]['status'], 'cooldown')

    def test_five_consecutive_verifications_rotate_browser(self):
        urls = [f'https://mp.weixin.qq.com/s/v{i}' for i in range(7)]
        replies = {}
        for u in urls:
            self.repo.enqueue(u, 'API', 'WXA-ONE')
            replies[u] = {'status': 'needs_verification', 'url': u, 'http_status': 200}
        session = self.factory(replies)
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch(self.repo, self.root/'articles', limit=20, verification_rotate=True,
                                 verification_window=10, verification_window_max=10,
                                 max_verification_skips=5, max_verification_attempts=100,
                                 session_factory=session)
        self.assertEqual(result['status'], 'rotate')
        self.assertEqual(result['stop_reason'], 'verification_rotate')
        self.assertEqual(len(session.seen), 5)

    def test_account_quota_rotates_after_limit_per_account(self):
        urls = [f'https://mp.weixin.qq.com/s/aq{i}' for i in range(6)]
        replies = {}
        for i, u in enumerate(urls):
            self.repo.enqueue(u, 'API', 'WXA-ONE' if i % 2 == 0 else 'WXA-TWO')
            replies[u] = response(u, mid=str(i))
        session = self.factory(replies)
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch(self.repo, self.root/'articles', limit=10, verification_rotate=True,
                                 verification_window=100, verification_window_max=100,
                                 account_quota=2, session_factory=session)
        self.assertEqual(result['status'], 'rotate')
        self.assertEqual(result['stop_reason'], 'account_quota_rotate')
        self.assertEqual(len(session.seen), 4)
        order = [self.store.rows('SELECT expected_account FROM wx_jobs WHERE url=?', (u,))[0]['expected_account']
                 for u in session.seen]
        self.assertEqual(order, ['WXA-ONE', 'WXA-TWO', 'WXA-ONE', 'WXA-TWO'])
        rows = self.store.rows('SELECT account_id, count FROM wx_session_accounts ORDER BY account_id')
        self.assertEqual([(r['account_id'], r['count']) for r in rows], [('WXA-ONE', 2), ('WXA-TWO', 2)])

    def test_rotation_does_not_requeue_verification_urls(self):
        urls = [f'https://mp.weixin.qq.com/s/r{i}' for i in range(4)]
        for u in urls:
            self.repo.enqueue(u, 'API', 'WXA-ONE')
        replies = {u: {'status': 'needs_verification', 'url': u, 'http_status': 200} for u in urls}
        session = self.factory(replies)
        with patch('ccnu_wechat.browser.time.sleep'):
            fetch_batch_resilient(self.repo, self.root/'articles', limit=10, verification_rotate=True,
                verification_window=2, verification_window_max=1, max_verification_attempts=100,
                max_verification_skips=10, verification_retries=1, url_cooldown_seconds=0, profile=self.root/'p',
                session_factory=session, restart_cap_per_hour=10, sleep_fn=lambda *_: None)
        self.assertEqual(len(session.seen), len(set(session.seen)))

    def test_fingerprint_picker_never_repeats_until_pool_exhausted(self):
        from ccnu_wechat.browser_batch import pick_fingerprint, fingerprint_signature
        keys = [fingerprint_signature(pick_fingerprint(self.repo)) for _ in range(200)]
        self.assertEqual(len(keys), len(set(keys)), '前 200 次新建浏览器应使用不同指纹')
        # 全局序号应持久化在数据库，跨进程/跨 worker 共享
        seq = self.store.rows('SELECT value FROM wx_fingerprint_counter')[0]['value']
        self.assertEqual(seq, 200)

    def test_session_options_carry_fingerprint(self):
        fp = {'viewport': [1366, 768], 'device_scale_factor': 1.25,
              'color_scheme': 'dark', 'locale': 'zh-CN', 'timezone': 'Asia/Shanghai'}
        session = BrowserSession(profile=self.root/'fp-profile', fingerprint=fp)
        self.assertEqual(session.options['fingerprint'], fp)
        self.assertEqual(session.options['viewport'], [1366, 768])

    def test_fingerprint_family_rotates_with_browser_rebuild(self):
        urls = [f'https://mp.weixin.qq.com/s/f{i}' for i in range(4)]
        for u in urls:
            self.repo.enqueue(u, 'API', 'WXA-ONE')
        replies = {u: {'status': 'needs_verification', 'url': u, 'http_status': 200} for u in urls}
        seen_fp = []
        outer = self
        class Sess:
            def __init__(self, fingerprint=None, **kw):
                seen_fp.append(fingerprint)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def fetch(self, url):
                return replies[url]
        fp0 = {'viewport': [1920, 1080], 'device_scale_factor': 2, 'color_scheme': 'dark', 'locale': 'en-US', 'timezone': 'America/New_York'}
        fp1 = {'viewport': [1366, 768], 'device_scale_factor': 1, 'color_scheme': 'light', 'locale': 'en-US', 'timezone': 'Europe/London'}
        with patch('ccnu_wechat.browser.time.sleep'):
            fetch_batch_resilient(self.repo, self.root/'articles', limit=10, verification_rotate=True,
                verification_window=2, verification_window_max=1, max_verification_skips=10,
                max_verification_attempts=100, url_cooldown_seconds=0, profile=self.root/'p',
                session_factory=Sess, fingerprints=[fp0, fp1], restart_cap_per_hour=10,
                sleep_fn=lambda *_: None)
        self.assertGreaterEqual(len(seen_fp), 2)
        self.assertEqual(seen_fp[0], fp0)
        self.assertEqual(seen_fp[1], fp1)

    def test_verification_rotation_keeps_same_proxy(self):
        urls = [f'https://mp.weixin.qq.com/s/v{i}' for i in range(4)]
        for u in urls:
            self.repo.enqueue(u, 'API', 'WXA-ONE')
        replies = {u: {'status': 'needs_verification', 'url': u, 'http_status': 200} for u in urls}
        proxies = []
        class Sess:
            def __init__(self, proxy=None, **kw):
                proxies.append(proxy)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def fetch(self, url):
                return replies[url]
        calls = []
        with patch('ccnu_wechat.browser.time.sleep'):
            fetch_batch_resilient(self.repo, self.root/'articles', limit=10, verification_rotate=True,
                verification_window=2, verification_window_max=1, max_verification_skips=10,
                max_verification_attempts=100, url_cooldown_seconds=0, profile=self.root/'p',
                session_factory=Sess, proxy={'server': 'http://old:1'},
                proxy_provider=lambda: (calls.append(1) or {'server': 'http://new:1'}),
                restart_cap_per_hour=10, sleep_fn=lambda *_: None)
        self.assertEqual(calls, [], '验证轮换不应调用提取 API 换 IP')
        self.assertTrue(all(p == {'server': 'http://old:1'} for p in proxies))

    def test_three_consecutive_browser_errors_switch_proxy(self):
        urls = [f'https://mp.weixin.qq.com/s/e{i}' for i in range(3)]
        for u in urls:
            self.repo.enqueue(u, 'API', 'WXA-ONE')
        proxies = []
        class Sess:
            calls = 0
            def __init__(self, proxy=None, **kw):
                proxies.append(proxy)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def fetch(self, url):
                Sess.calls += 1
                if Sess.calls <= 3:
                    return {'status': 'browser_error', 'url': url, 'detail': 'tunnel'}
                return response(url)
        calls = []
        with patch('ccnu_wechat.browser.time.sleep'):
            fetch_batch_resilient(self.repo, self.root/'articles', limit=10, error_rotate=True,
                max_consecutive_errors=3, profile=self.root/'p', session_factory=Sess,
                proxy={'server': 'http://old:1'},
                proxy_provider=lambda: (calls.append(1) or {'server': 'http://new:1'}),
                crash_cooldown_seconds=0, restart_cap_per_hour=10, sleep_fn=lambda *_: None)
        self.assertEqual(len(calls), 1, '连续 3 次浏览器错误应换一次 IP')
        self.assertEqual(proxies[0], {'server': 'http://old:1'})
        self.assertEqual(proxies[-1], {'server': 'http://new:1'})

    def test_ip_rotation_respects_min_interval_and_keeps_crawling(self):
        urls = [f'https://mp.weixin.qq.com/s/mi{i}' for i in range(6)]
        for u in urls:
            self.repo.enqueue(u, 'API', 'WXA-ONE')
        class Sess:
            calls = 0
            def __init__(self, proxy=None, **kw):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def fetch(self, url):
                Sess.calls += 1
                if Sess.calls <= 6:
                    return {'status': 'browser_error', 'url': url, 'detail': 'tunnel'}
                return response(url)
        calls = []
        with patch('ccnu_wechat.browser.time.sleep'):
            result = fetch_batch_resilient(self.repo, self.root/'articles', limit=10, error_rotate=True,
                max_consecutive_errors=3, profile=self.root/'p', session_factory=Sess,
                proxy={'server': 'http://old:1'},
                proxy_provider=lambda: (calls.append(1) or {'server': 'http://new:1'}),
                crash_cooldown_seconds=0, restart_cap_per_hour=10, sleep_fn=lambda *_: None,
                rotation_min_interval_seconds=3600)
        self.assertEqual(len(calls), 1, '最小间隔内不应再次调用提取 API')
        self.assertGreaterEqual(result['ip_rotation_skipped'], 1)
        self.assertGreaterEqual(result['succeeded'], 1, '间隔内应保持当前出口继续抓，而不是停批')

    def test_fingerprint_family_members_differ_in_at_least_ten_params(self):
        from ccnu_wechat.browser_batch import generate_fingerprint_family
        fam = generate_fingerprint_family(8)
        self.assertEqual(len(fam), 8)
        self.assertEqual(len({str(sorted(f.items())) for f in fam}), 8, '家族成员应互不重复')
        for a, b in zip(fam, fam[1:]):
            diff = [k for k in a if a[k] != b[k]]
            self.assertGreaterEqual(len(diff), 10, f'相邻指纹只差 {len(diff)} 项')

    def test_each_browser_session_records_fingerprint(self):
        self.repo.enqueue(URL1, 'API', 'WXA-ONE')
        fp = {'viewport': [1366, 768], 'device_scale_factor': 1, 'color_scheme': 'light',
              'locale': 'en-US', 'timezone': 'Europe/London', 'accept_language': 'en-US,en;q=0.9',
              'hardware_concurrency': 8, 'device_memory': 8, 'webgl_vendor': 'Google Inc. (Intel)', 'dnt': 0}
        with patch('ccnu_wechat.browser.time.sleep'):
            fetch_batch(self.repo, self.root/'articles', limit=1, fingerprint=fp,
                        session_factory=self.factory({URL1: response(URL1)}))
        rows = self.store.rows('SELECT profile, fingerprint FROM wx_browser_sessions')
        self.assertEqual(len(rows), 1)
        self.assertIn('1366x768', rows[0]['fingerprint'])
        self.assertIn('Europe/London', rows[0]['fingerprint'])
