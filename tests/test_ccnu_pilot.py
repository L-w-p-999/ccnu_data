"""用离线页面和 HTTP 响应样本验证限速、停站与采集续跑。"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from ccnu_pilot.access import Access, Response, classify
from ccnu_pilot.crawl import Source, crawl
from ccnu_pilot.parse import parse_article
from ccnu_pilot.pdf_content import extract_pdf
from ccnu_pilot.storage import Store

HOST = "https://test.ccnu.edu.cn"
SOURCE = Source("测试栏目", HOST + "/news.htm")
ARTICLE = '''<html><title>电磁兼容通知-学校</title><h1>电磁兼容通知</h1>
<span>2026-11-12</span><div id="vsb_content"><p>实验场地位于桂子山主楼。</p>
<table><tr><td>场地</td><td>桂子山</td></tr></table></div>
<a href="/system/_content/download.jsp?urltype=news.DownloadAttachUrl&amp;id=1">考场.xls</a>
<footer>底部导航</footer></html>'''


class PilotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "kb.sqlite3")
        self.addCleanup(self.store.close)

    def test_article_uses_body_container_and_keeps_attachment_query(self):
        doc = parse_article(ARTICLE, HOST + "/info/11/22.htm")
        self.assertEqual("2026-11-12", doc.published)
        self.assertIn("桂子山主楼", doc.body)
        self.assertIn("场地 | 桂子山", doc.body)
        self.assertNotIn("底部导航", doc.body)
        self.assertTrue(doc.attachments[0][1].endswith("DownloadAttachUrl&id=1"))

    def test_inline_pdf_is_a_separate_document_reference(self):
        body = '<div id="vsb_content"><script>showVsbpdfIframe("/viewer.pdf", "100%");</script></div>'
        doc = parse_article('<title>招生简章</title>' + body, HOST + "/info/11/22.htm")
        self.assertEqual([("页面内嵌 PDF", HOST + "/viewer.pdf")], doc.embedded_pdfs)
        self.assertEqual([], doc.attachments)

    def test_html_challenge_is_rejected_as_a_pdf(self):
        with self.assertRaisesRegex(ValueError, "PDF 文件"):
            extract_pdf(b"<html>Captcha</html>")

    def test_robots_disallow_prevents_content_request(self):
        calls = []
        def send(url):
            calls.append(url)
            return Response(200, "text/plain", b"User-agent: *\nDisallow: /news.htm\n")
        crawl(self.store, (SOURCE,), Access(self.store, send, interval=0))
        self.assertEqual([HOST + "/robots.txt"], calls)
        self.assertEqual("robots 禁止", self.store.review()[0]["status"])

    def test_retry_after_and_captcha_pause_across_runs(self):
        for response, reason in (
            (Response(429, "text/plain", b"", "3600"), "HTTP 429"),
            (Response(403, "text/html", b""), "HTTP 403"),
            (Response(200, "text/html", "<title>附件下载</title>请输入验证码下载附件".encode()), "验证码"),
            (Response(200, "text/html", "<title>统一身份认证</title><input type='password'>".encode()), "需要登录"),
            (Response(200, "text/html", "<title>学院风采-华中师范大学</title><a href='https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?x=1'>新闻</a>".encode()), "正常"),
            (Response(200, "text/html", "<title>统一身份认证集成服务指南-华中师范大学信息化办公室</title><div id='vsb_content'>说明正文</div>".encode()), "正常"),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(reason, classify(response))
        calls = []
        def send(url):
            calls.append(url)
            if url.endswith("/robots.txt"):
                return Response(404, "", b"")
            return Response(429, "text/plain", b"", "3600")
        access = Access(self.store, send, interval=0)
        crawl(self.store, (SOURCE,), access)
        crawl(self.store, (SOURCE,), Access(self.store, send, interval=0))
        self.assertEqual([HOST + "/robots.txt", SOURCE.url], calls)
        self.assertEqual("3600", self.store.pauses()[0]["retry_after"])

    def test_resume_follows_actual_next_page_and_searches_body(self):
        replies = {
            HOST + "/robots.txt": Response(404, "", b""),
            SOURCE.url: Response(200, "text/html", ('<a href="/info/11/22.htm">近期</a>'
                '<a href="/news/8.htm">下页</a><a href="https://other.example/news/3.htm">下页</a>').encode()),
            HOST + "/news/8.htm": Response(200, "text/html", '<a href="/info/11/23.htm">历史</a>'.encode()),
            HOST + "/info/11/22.htm": Response(200, "text/html", ARTICLE.encode()),
            HOST + "/info/11/23.htm": Response(200, "text/html", ARTICLE.replace("桂子山主楼", "天文观测台").encode()),
        }
        calls = []
        def send(url):
            calls.append(url)
            return replies[url]
        crawl(self.store, (SOURCE,), Access(self.store, send, interval=0, per_host=2))
        self.assertEqual(0, len(self.store.search("桂子山主楼")))
        crawl(self.store, (SOURCE,), Access(self.store, send, interval=0))
        self.assertEqual(1, calls.count(SOURCE.url))
        self.assertEqual(HOST + "/info/11/23.htm", self.store.search("天文观测台")[0]["url"])
        self.assertEqual(2, len(self.store.attachments()))
        self.assertTrue(all("/download.jsp" not in url for url in calls))

    def test_robots_unavailable_stops_before_first_list(self):
        calls = []
        def send(url):
            calls.append(url)
            return Response(503, "text/html", b"")
        crawl(self.store, (SOURCE,), Access(self.store, send, interval=0))
        self.assertEqual([HOST + "/robots.txt"], calls)
        self.assertIn("robots", self.store.review()[0]["detail"])


if __name__ == "__main__":
    unittest.main()

class StoreConcurrencyTests(unittest.TestCase):
    def test_busy_timeout_covers_parallel_startup(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'kb.sqlite3')
            try:
                self.assertGreaterEqual(store.db.execute('PRAGMA busy_timeout').fetchone()[0], 30000)
            finally:
                store.close()
