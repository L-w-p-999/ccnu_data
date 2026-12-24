"""使用隔离库和模拟 HTTP 验证两条生产采集路径，禁止依赖个人台账或访问付费接口。"""

import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

import requests
import sqlalchemy as sa
import yaml
from mysql_case import PASSWORD, URL, mysql
from test_ccnu_kb_pipeline import _FakeCloudClient

from ccnu_app.app import Application
from ccnu_app.collectors import datax, wechat
from ccnu_app.collectors.website import bfs, service
from ccnu_app.collectors.website.access import Response
from ccnu_app.config import Settings
from ccnu_app.models import Article, Source, Task
from ccnu_app.processing import bailian
from ccnu_app.storage import database as db
from ccnu_app.storage.queue import executing
from ccnu_app.storage.repository import SqlArticles
from ccnu_app.storage.web import WebDB


def envelope(items, cursor=None, capability=datax.LIST, warnings=None):
    """沿用 feature/wechatCrawl 的完整响应样例，包括能力标识、原始条数和游标有效期。"""
    return {"code": "ok", "request_id": "request-1", "data": {"items": items},
            "page": {"has_more": bool(cursor), "next_cursor": cursor, "returned": len(items),
                     "cursor_expires_at": "2099-01-01T00:00:00Z" if cursor else None},
            "warnings": warnings or [], "meta": {"result_status": "complete" if items else "empty",
            "capability": capability, "billing": {"amount": "0.02", "currency": "USD"}}}


def reply(payload, status=200):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    response._content_consumed = True
    return response


def listing(i, original="gh_example", title="标题"):
    return {"id": i, "url": "https://mp.weixin.qq.com/s/" + i,
            "title": title, "author": {"id": original}}


def webpage(body="完整正文", original="gh_example"):
    html = (f'<script>var user_name = "{original}"</script><div id="js_content">'
            f'<p>{body}</p><script>不可入库</script></div>')
    return Response(200, "text/html", html.encode())


class ChannelTests(unittest.TestCase):
    def setUp(self):
        mysql(self)
        self.enterContext(patch.dict(os.environ, {"MYSQL_PASSWORD": PASSWORD}, clear=True))
        # 只在采集模块内跳过模拟网络的等待，不改变常驻线程、数据库事务和任务调度用的真实时钟。
        for module in (wechat, datax):
            timer = self.enterContext(patch.object(module, "time", wraps=time))
            timer.sleep.return_value = None
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = "https://test.ccnu.edu.cn/"
        params = {
            "application": {"database": URL, "outputs": str(self.root / "outputs"), "disk_reserve_gib": 0,
                            "schedules": {"web": 60, "wechat": 120}},
            "sources": {"web": [{"url": self.home, "owner": "官网"}],
                        "wechat": [{"original_id": "gh_example", "name": "测试号"}]},
            "pipeline": {"web_work_dir": "web", "wechat_pages_per_account": 2},
            "secrets": {"DATAXAPI_API_KEY": "fake-datax-key"},
        }
        path = self.root / "config.yaml"
        path.write_text(yaml.safe_dump(params), encoding="utf-8")
        self.settings = Settings.load(path, root=self.root)
        self.app = self.enterContext(closing(Application(self.settings)))
        self.store = SqlArticles(self.app.engine)

    def set_accounts(self, ids):
        # 用与应用相同的 YAML 加载路径生成模拟账号，避免绕过原始 ID 检查和编号分配。
        path = self.root / "simulated.yaml"
        accounts = [{"original_id": original, "name": original} for original in ids]
        path.write_text(yaml.safe_dump({"sources": {"wechat": accounts}}), encoding="utf-8")
        self.settings.pipeline.wechat_sources = Settings.load(path, root=self.root).pipeline.wechat_sources

    def execute(self, task):
        job = self.app.queue.claim(self.app.queue.submit(task, {}))
        self.assertTrue(self.app.worker().process(job), self.app.queue.recent())
        return json.loads(next(r["result"] for r in self.app.queue.recent() if r["id"] == job.id))

    def test_web_revisits_homepage_and_collects_new_article_once(self):
        paths = ["info/1001/1001.htm"]

        def send(url):
            if url.endswith("/robots.txt"):
                return Response(404, "text/plain", b"")
            if url == self.home:
                html = "".join(f'<a href="/{path}">通知</a>' for path in paths)
            else:
                html = f"<title>通知 {url[-8:]}</title><article><p>本周调整开放时间。</p></article>"
            return Response(200, "text/html", html.encode())

        # 只替换传输和等待，沿用真实的种子筛选、BFS、原库索引和接收表写入。
        def expand(*args, **kwargs):
            return bfs.expand(*args, **kwargs, interval=0, send=send)

        with patch.object(service, "expand", side_effect=expand):
            self.assertEqual(1, self.execute(Task.WEB)["changed"])
            paths.append("info/1001/1002.htm")
            self.assertEqual(1, self.execute(Task.WEB)["changed"])
            self.assertEqual(0, self.execute(Task.WEB)["changed"])
        self.assertGreater(self.store.last_time(Source.WEB), 0)

    def test_website_recovers_after_repeated_failures_and_replaces_fulltext(self):
        status, body = 503, "旧版公告原文"
        def send(url):
            if url.endswith("robots.txt"):
                return Response(404, "text/plain", b"")
            if url == self.home:
                return Response(200, "text/html", b'<a href="/info/1001/1001.htm">link</a>')
            return Response(status, "text/html", f"<title>公告</title><article><p>{body}</p></article>".encode())

        def expand(*args, **kwargs):
            return bfs.expand(*args, **kwargs, interval=0, send=send)

        with patch.object(service, "expand", side_effect=expand):
            self.execute(Task.WEB)
            self.execute(Task.WEB)
            status = 200
            self.assertEqual(1, self.execute(Task.WEB)["changed"])
            with closing(WebDB(self.app.engine)) as conn, conn:
                conn.execute("UPDATE bfs_checks SET checked=0")
            body = "新版公告全文"
            self.assertEqual(1, self.execute(Task.WEB)["changed"])
            with closing(WebDB(self.app.engine)) as conn:
                self.assertEqual(body, conn.execute("SELECT body FROM web_documents").fetchone()[0])

    def test_wechat_pages_and_detail_deduplication(self):
        calls = []

        def get(session, url, *, params, timeout, allow_redirects, stream):
            self.assertTrue(stream)
            self.assertFalse(allow_redirects)
            self.assertEqual("Bearer fake-datax-key", session.headers["Authorization"])
            self.assertEqual("application/json", session.headers["Accept"])
            self.assertEqual("https://api.dataxapi.com/v1/wechat_mp/accounts/articles/list", url)
            self.assertEqual({"id": "gh_example", "tab": "articles", "view": "full"},
                             {k: v for k, v in params.items() if k != "cursor"})
            calls.append(params)
            first = "cursor" not in params
            item = listing("a" if first else "b")
            return reply(envelope([item, item], "next" if first else None))

        with patch.object(requests.Session, "get", get), patch.object(wechat, "send_http", return_value=webpage()) as read:
            self.assertEqual(2, self.execute(Task.WECHAT)["changed"])
            self.assertEqual("next", calls[1]["cursor"])
            self.assertEqual(0, self.execute(Task.WECHAT)["changed"])
            self.assertEqual(4, len(calls))
            self.assertEqual(2, read.call_count)
            self.assertEqual(8, self.app.sync.usage()["day_cents"])
        self.assertNotIn("fake-datax-key", str(self.settings.preview()) + repr(self.settings))
        self.assertNotIn("fake-datax-key", str(self.app.queue.recent()))
        self.assertEqual({"gh_example:a", "gh_example:b"}, self.store.known(Source.WECHAT, ["gh_example:a", "gh_example:b"]))

    def test_datax_direct_id_and_three_tabs_reuse_one_article(self):
        # 两轮各查三个栏目的第一页，均直接按原始 ID 请求。相同原文只读取一次。
        cfg = self.settings.pipeline
        cfg.wechat_tabs = ["articles", "videos", "images"]
        calls = []

        def get(session, url, *, params, **kwargs):
            calls.append(params)
            self.assertTrue(url.endswith("/wechat_mp/accounts/articles/list"))
            self.assertNotIn("query", params)
            self.assertEqual("gh_example", params["id"])
            row = dict(listing(params["tab"]), url="http://mp.weixin.qq.com/s/one?scene=1#wechat_redirect")
            return reply(envelope([row], warnings=[{"code": "text_truncated"}]))

        with patch.object(requests.Session, "get", get), patch.object(wechat, "send_http", return_value=webpage()) as read:
            self.assertEqual(1, self.execute(Task.WECHAT)["changed"])
            self.assertEqual(0, self.execute(Task.WECHAT)["changed"])
        read.assert_called_once_with("https://mp.weixin.qq.com/s/one", max_bytes=5 * 1024 * 1024)
        self.assertEqual([*cfg.wechat_tabs, *cfg.wechat_tabs], [q.get("tab") for q in calls])
        self.assertEqual(12, self.app.sync.usage()["day_cents"])
        self.assertEqual("完整正文", self.store.pending(Source.WECHAT, 1)[0]["body"])

    def test_datax_refuses_sensitive_or_uncertain_responses(self):
        # 风控和费用异常不得触发其他账号的请求。正文请求既不携带鉴权头也不记入付费台账。
        payload = envelope([listing("a")])
        payload["request_id"] = self.settings.wechat_key()
        with patch.object(requests.Session, "get", return_value=reply(payload)), patch.object(wechat, "send_http") as read:
            job = self.app.queue.claim(self.app.queue.submit(Task.WECHAT, {}))
            self.assertFalse(self.app.worker().process(job))
            read.assert_not_called()
        with self.app.engine.connect() as conn:
            saved = list(conn.scalars(sa.select(db.api_calls.c.request_id)))
        self.assertNotIn(self.settings.wechat_key(), repr(saved))
        self.assertEqual(1, self.app.sync.usage()["unsettled"])
        with patch.object(wechat, "send_http", return_value=Response(200, "text/html", "<title>安全验证</title>".encode())):
            with self.assertRaises(wechat.RequestBlocked):
                wechat._read_article("https://mp.weixin.qq.com/s/a", {"original_id": "gh_example"})

    def test_empty_web_list_skips_without_contacting_any_site(self):
        self.settings.pipeline.web_sources = []
        with patch.object(service, "expand", side_effect=AssertionError("清单为空禁止访问官网")):
            self.assertIn("skipped", self.execute(Task.WEB))
            self.assertEqual("skipped", self.app.queue.recent()[0]["state"])

    def test_datax_rejects_incomplete_pages_and_untrusted_links(self):
        for bad in ({"request_id": ""}, {"page": {"has_more": False, "returned": 0}},
                    {"meta": {"capability": datax.LIST, "result_status": "partial"}},
                    {"meta": {"capability": "unexpected", "result_status": "complete"}},
                    {"warnings": [{"code": "items_dropped"}]}):
            with self.subTest(bad=bad), patch.object(datax, "_request", return_value={**envelope([listing("a")]), **bad}):
                with self.assertRaises(ValueError):
                    datax.page(None, None, {"scan": "x"}, original="gh_example", tab="articles")
        for url in ("https://mp.weixin.qq.com.evil.invalid/s/a", "https://a@mp.weixin.qq.com/s/a",
                    "https://mp.weixin.qq.com:8080/s/a", "https://mp.weixin.qq.com/s?mid=3"):
            with self.assertRaises(ValueError):
                wechat._normalize(url)
        url = "http://mp.weixin.qq.com/s?scene=2&idx=1&amp;mid=3&__biz=a&sn=b#frag"
        self.assertEqual("https://mp.weixin.qq.com/s?__biz=a&mid=3&idx=1&sn=b", wechat._normalize(url))

    def test_paid_page_survives_interrupted_html_without_repurchase(self):
        now = 10
        self.app.queue.clock = lambda: now
        responses = [webpage("第一篇"), Response(503, "text/html", b""), webpage("第二篇")]
        with (patch.object(requests.Session, "get", return_value=reply(envelope([listing("1"), listing("2")]))) as get,
              patch.object(wechat, "send_http", side_effect=responses) as read):
            job_id = self.app.queue.submit(Task.WECHAT, {})
            self.assertFalse(self.app.worker().process(self.app.queue.claim()))
            self.assertIn("pending", self.app.sync.get("wechat", "gh_example"))
            self.assertEqual(1, self.store.counts()["wechat"])
            self.app.engine.dispose()
            now += 31
            self.assertTrue(self.app.worker().process(self.app.queue.claim(job_id)))
            self.assertEqual(1, get.call_count)
            self.assertEqual(3, read.call_count)
            self.assertEqual(2, self.store.counts()["wechat"])
            self.assertNotIn("pending", self.app.sync.get("wechat", "gh_example"))
            self.assertEqual(2, self.app.sync.usage()["day_cents"])

    def test_same_id_is_independent_per_channel_and_invalid_batch_rolls_back(self):
        row = Article("same", self.home, "通知", "第一版", "校方", "2026-12-01")
        for channel in Source:
            self.assertEqual(1, self.store.save(channel, [row]))
        self.assertEqual(1, self.store.save(Source.WEB, [replace(row, body="新版")]))
        with self.assertRaises(ValueError):
            self.store.save(Source.WEB, [row, replace(row, article_id="bad", title="")])
        with self.app.engine.connect() as conn:
            t = db.articles
            self.assertEqual({"web": "新版", "wechat": "第一版"},
                             dict(conn.execute(sa.select(t.c.channel, t.c.body)).all()))
        self.assertFalse(any(x["documents"] for x in self.app.library.counts().values()))
        self.assertEqual({"web": 1, "wechat": 1}, self.app.status(1)["channel_articles"])

    def test_missing_pagination_cannot_advance_checkpoint(self):
        with patch.object(datax, "_request", return_value={"data": {"items": []}}):
            job = self.app.queue.claim(self.app.queue.submit(Task.WECHAT, {}))
            self.assertFalse(self.app.worker().process(job))
        self.assertNotIn("completed_at", self.app.sync.get("wechat", "gh_example"))

    def test_mismatched_account_never_writes_or_leaks_response(self):
        # 详情链接可能被重定向到别的账号，不能把别人的正文登记到当前台账账号名下。
        page = envelope([listing("a")])
        with (patch.object(datax, "_request", return_value=page),
              patch.object(wechat, "send_http", return_value=webpage("不可保存", "gh_other"))):
            job = self.app.queue.claim(self.app.queue.submit(Task.WECHAT, {}))
            self.assertFalse(self.app.worker().process(job))
        self.assertEqual(0, self.store.counts()["wechat"])
        self.assertNotIn("不可保存", str(self.app.queue.recent()))

    def test_single_page_restarts_then_finds_edits_and_expired_cursor(self):
        self.settings.pipeline.wechat_pages_per_account = 1
        title = "第一版"
        seen = []

        def fetch(session, ledger, op, endpoint, params):
            first = "cursor" not in params
            ids = ["3", "2"] if first else ["1"]
            return envelope([listing(i, title=title) for i in ids], "second" if first else None)

        def read(url, **kwargs):
            seen.append(url)
            return webpage(title)

        now = 10
        self.app.queue.clock = lambda: now
        with patch.object(datax, "_request", fetch), patch.object(wechat, "send_http", read):
            result = self.execute(Task.WECHAT)
            self.assertEqual(2, result["changed"])
            job = self.app.queue.recent()[0]
            self.assertEqual("queued", job["state"])
            # 关闭连接后模拟进程重启。过期游标应回到首页，不能直接丢弃尚未覆盖的旧范围。
            state = self.app.sync.get("wechat", "gh_example")
            self.assertNotIn("completed_at", state)
            self.app.sync.put("wechat", "gh_example", dict(state, expires=1))
            self.app.engine.dispose()
            now += 16
            self.assertEqual(0, self.execute(Task.WECHAT)["changed"])
            now += 16
            self.assertEqual(1, self.execute(Task.WECHAT)["changed"])
            self.assertEqual(3, len(seen))
            self.assertEqual(3, self.store.counts()["wechat"])
            self.assertIn("completed_at", self.app.sync.get("wechat", "gh_example"))
            title = "修订版"
            self.assertEqual(2, self.execute(Task.WECHAT)["changed"])
            self.assertEqual(5, len(seen))
            with self.app.engine.connect() as conn:
                self.assertEqual(2, conn.scalar(sa.select(sa.func.count()).select_from(db.articles)
                    .where(db.articles.c.body == title)))

    def test_missing_and_empty_details_do_not_block_other_accounts_or_repeat(self):
        self.set_accounts(["gh_missing", "gh_empty", "gh_ok"])
        detail_calls = []

        def fetch(session, ledger, op, endpoint, params):
            return envelope([listing(params["id"], original=params["id"])])

        def read(url, **kwargs):
            original = url.split("/")[-1]
            detail_calls.append(original)
            if original == "gh_missing":
                return Response(404, "text/plain", b"")
            return webpage("" if original == "gh_empty" else "正文", original)

        with (patch.object(datax, "_request", fetch),
              patch.object(wechat, "send_http", read)):
            self.assertTrue(self.execute(Task.WECHAT)["partial"])
            self.assertEqual("partial", self.app.queue.recent()[0]["state"])
            self.assertEqual(0, self.execute(Task.WECHAT)["changed"])
        self.assertEqual(["gh_missing", "gh_empty", "gh_ok"], detail_calls)
        self.assertEqual(1, self.store.counts()["wechat"])

    def test_rate_limit_budget_and_unknown_settlement_replay(self):
        now = int(time.time())
        self.app.queue.clock = lambda: now
        attempts = []

        def get(session, url, **kw):
            attempts.append(session.headers["Idempotency-Key"])
            if len(attempts) == 2:
                raise requests.Timeout()
            response = reply({"code": "rate_limited", "charged": False}, 429) if len(attempts) == 1 else reply(envelope([]))
            response.headers["Retry-After"] = "3600" if len(attempts) == 1 else "0"
            return response

        self.app.sync.daily = 2
        with patch.object(requests.Session, "get", get), patch.object(time, "time", lambda: now):
            job_id = self.app.queue.submit(Task.WECHAT, {})
            worker = self.app.worker()
            self.assertFalse(worker.process(self.app.queue.claim()))
            self.assertEqual(now + 3600, self.app.queue.recent()[0]["due_at"])
            self.assertEqual(0, self.app.sync.usage()["day_cents"])
            now += 3601
            self.assertFalse(worker.process(self.app.queue.claim()))
            self.assertEqual(1, self.app.sync.usage()["unsettled"])
            now += 61
            self.assertTrue(worker.process(self.app.queue.claim()))
            self.assertEqual(job_id, self.app.queue.recent()[0]["id"])
            self.assertEqual(attempts[-1], attempts[-2])
            self.assertEqual(0, self.app.sync.usage()["unsettled"])
            self.assertEqual(2, self.app.sync.usage()["day_cents"])
            self.app.queue.submit(Task.WECHAT, {})
            self.assertFalse(worker.process(self.app.queue.claim()))
            self.assertEqual(3, len(attempts))

    def test_all_accounts_continue_despite_deleted_account(self):
        # 54 个账号全部用本地合成数据，模拟第一个账号返回 404，其余账号仍应入库。
        self.set_accounts(f"gh_{i}" for i in range(54))
        visited = []

        def fetch(session, ledger, op, endpoint, params):
            original = params["id"]
            visited.append(original)
            if original == "gh_0":
                raise datax.ProviderError(404)
            return envelope([listing(original, original, "校内公告")])

        def read(url, **kwargs):
            return webpage("公众号文章正文", url.split("/")[-1])

        with patch.object(datax, "_request", fetch), patch.object(wechat, "send_http", read):
            result = self.execute(Task.WECHAT)
        self.assertEqual(54, len(visited))
        self.assertEqual(53, result["changed"])
        self.assertTrue(result["partial"])

    def test_missing_key_never_calls_provider(self):
        self.settings.dataxapi_api_key = ""
        with patch.object(requests.Session, "get", side_effect=AssertionError("未配置凭据禁止联网")):
            self.assertIn("skipped", self.execute(Task.WECHAT))
            self.assertEqual("skipped", self.app.queue.recent()[0]["state"])
            self.settings.dataxapi_api_key = "simulated"
            self.settings.pipeline.wechat_sources = []
            self.assertIn("skipped", self.execute(Task.WECHAT))

    def test_two_schedules_and_failure_isolation(self):
        queue = self.app.queue
        now = 100
        queue.clock = lambda: now
        queue.schedule(self.settings.schedules)
        self.assertIsNone(queue.claim())
        now += 60
        queue.schedule(self.settings.schedules)
        self.assertEqual(["web"], [r["task"] for r in queue.recent()])
        now += 60
        queue.schedule(self.settings.schedules)
        self.assertEqual(2, len(queue.recent()))
        # 官网的重试倒计时不能占住公众号任务，也不能改变其入库标识。
        with (patch.object(service.WebsiteChannel, "pull", side_effect=RuntimeError("官网故障")),
              patch.object(wechat.WechatChannel, "pull", return_value=[[Article("id", self.home, "通知", "正文", "号", "")]])):
            worker = self.app.worker()
            for _ in range(2):
                worker.process(queue.claim())
        self.assertEqual({"web": "retry", "wechat": "succeeded"}, {r["task"]: r["state"] for r in queue.recent()})
        self.assertEqual({"id"}, self.store.known(Source.WECHAT, ["id"]))

    def test_auto_publish_both_channels_and_preserve_history(self):
        # 所有采集、模型响应均在进程内模拟。用实际调度循环、事务、质量闸门和 M3 验收。
        cfg = self.settings.pipeline
        cfg.auto_publish = True
        cfg.export_root = self.root / "exports"
        cfg.reports_mirror_dir = None
        cfg.dashscope_api_key = "offline"
        self.settings.schedules = ()
        self.settings.poll_seconds = 0.03
        payload = "为做好本学期学籍管理工作，请各学院于十二月十日前提交申请和相关证明材料，审批结果由本科生院统一反馈。"
        entered, release, stop = Event(), Event(), Event()

        def web(url):
            if url.endswith("robots.txt"):
                return Response(404, "text/plain", b"")
            if url == self.home:
                entered.set()
                if not release.wait(12):
                    raise TimeoutError("公众号没有在官网阻塞期间独立入库")
                html = '<a href="/info/1001/1001.htm">本科生院通知</a>'
            else:
                html = f"<title>关于本学期本科生学籍管理工作的通知</title><article><p>{payload}请各学院按时完成网上申报。</p></article>"
            return Response(200, "text/html", html.encode())

        def expand(*args, **kwargs):
            return bfs.expand(*args, **kwargs, interval=0, send=web)

        def get(session, url, **kw):
            self.assertTrue(session.headers["Idempotency-Key"])
            self.assertEqual("0.02", session.headers["X-Max-Price"])
            self.assertTrue(url.endswith("/accounts/articles/list"))
            return reply(envelope([listing("1", title="关于学生档案接收与查询的通知")]))

        with (patch.object(service, "expand", side_effect=expand),
              patch.object(requests.Session, "get", get),
              patch.object(wechat, "send_http", return_value=webpage("学生档案查询和接收安排。" + payload)),
              patch.object(bailian, "BailianChatClient", return_value=_FakeCloudClient()),
              self.app.runtime.session(stop), ThreadPoolExecutor(max_workers=1) as pool):
            self.app.queue.submit(Task.WEB, {})
            worker = pool.submit(self.app.worker().serve, stop)
            try:
                self.assertTrue(entered.wait(8))
                self.app.queue.submit(Task.WECHAT, {})
                for _ in range(160):
                    if self.store.counts()["wechat"] == 1:
                        break
                    time.sleep(.04)
                self.assertEqual({"web": 0, "wechat": 1}, self.store.counts())
                release.set()
                for _ in range(320):
                    if sum(bool(x["documents"]) for x in self.app.library.counts().values()) == 2 or any(
                            r["state"] in ("failed", "retry") for r in self.app.queue.recent()):
                        break
                    time.sleep(.04)
                self.assertEqual(2, sum(bool(x["documents"]) for x in self.app.library.counts().values()), self.app.queue.recent())
            finally:
                release.set()
                stop.set()
                worker.result(timeout=12)
            self.assertEqual(2, self.app.sync.usage()["day_cents"])
            self.assertEqual(0, self.app.sync.usage()["unsettled"])
            self.execute(Task.VERIFY)
            # 模拟账号清单变动后仅有一个新批次的情形，历史版的可检索文章仍应保留。
            with self.app.engine.begin() as conn:
                conn.execute(db.articles.delete().where(db.articles.c.channel == "wechat"))
            self.store.save(Source.WECHAT, [Article("gh_example:2", "https://mp.weixin.qq.com/s/2",
                            "关于办理毕业生档案转递手续的通知", payload + "档案馆提供网上预约服务。",
                            "测试号", "2026-11-20", "WA-1")])
            self.app.queue.enqueue_publications()
            self.assertTrue(self.app.worker().process(self.app.queue.claim()), self.app.queue.recent())
            counts = self.app.library.counts()["wechat"]
            self.assertEqual(2, counts["documents"])
            self.assertGreaterEqual(counts["chunks"], 2)
            # 同一网址只修订第二篇，另一渠道的正文和切块必须逐字段保持原样。
            def web_data():
                with self.app.engine.connect() as conn:
                    return [conn.execute(table.select().where(table.c.channel == "web")).all()
                            for table in (db.documents, db.chunks)]
            before = web_data()
            edit = Article("gh_example:2", "https://mp.weixin.qq.com/s/2", "关于办理毕业生档案转递手续的通知",
                           payload + "档案馆已调整预约时间，周三下午受理。", "测试号", "2026-11-20", "WA-1")
            self.assertEqual(1, self.store.save(Source.WECHAT, [edit]))
            result = self.execute(Task.PUBLISH)
            self.assertEqual(1, result["wechat"]["updated"])
            self.assertEqual(0, result["web"]["processed"])
            self.assertEqual(0, self.store.save(Source.WECHAT, [edit]))
            self.assertEqual(0, self.execute(Task.PUBLISH)["wechat"]["processed"])
            self.assertEqual(2, self.app.library.counts()["wechat"]["documents"])
            self.assertEqual(before, web_data())
            self.assertFalse(cfg.export_root.exists())
            self.execute(Task.VERIFY)

    def test_partial_write_is_not_published_until_recovery(self):
        row = Article("doc", self.home, "教务通知", "正文", "校方", "")
        def interrupted(*args):
            yield [row]
            raise RuntimeError("中途断开")

        now = 100
        queue = self.app.queue
        queue.clock = lambda: now
        job_id = queue.submit(Task.WEB, {})
        with patch.object(service.WebsiteChannel, "pull", interrupted):
            self.assertFalse(self.app.worker().process(queue.claim()))
        # 即使已经耗尽重试，提交到接收表的半批数据也不能切换正式检索指针。
        self.assertTrue(self.app.sync.get("received", "web")["incomplete"])
        queue.enqueue_publications()
        self.assertIsNone(queue.claim())
        now += 30
        with patch.object(service.WebsiteChannel, "pull", return_value=[[row]]):
            self.assertTrue(self.app.worker().process(queue.claim(job_id)))
        queue.enqueue_publications()
        self.assertEqual(Task.PUBLISH, queue.claim().task)

    def test_recovered_job_cannot_write_business_rows(self):
        job = self.app.queue.claim(self.app.queue.submit(Task.WEB, {}))
        self.app.queue.recover(3)
        other = self.app.queue.claim()
        self.assertNotEqual(job.claim_token, other.claim_token)
        with executing(job), self.assertRaisesRegex(RuntimeError, "执行权"):
            self.store.save(Source.WEB, [Article("i", self.home, "标题", "正文", "校方", "")])
        self.assertEqual(0, self.store.counts()["web"])
