"""用离线页面和 HTTP 响应样本验证限速、停站与采集续跑。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mysql_case import mysql

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ccnu_app.collectors.website.access import Access, Response, classify
from ccnu_app.collectors.website.crawl import Source, crawl
from ccnu_app.collectors.website.disk_budget import GIB, DiskBudget
from ccnu_app.collectors.website.parse import parse_article, parse_page
from ccnu_app.collectors.website.pdf_content import extract_pdf
from ccnu_app.collectors.website.service import collect_web
from ccnu_app.collectors.website.storage import Store

HOST = "https://test.ccnu.edu.cn"
SOURCE = Source("测试栏目", HOST + "/news.htm")
ARTICLE = '''<html><title>电磁兼容通知-学校</title><h1>电磁兼容通知</h1>
<span>2026-11-12</span><div id="vsb_content"><p>实验场地位于桂子山主楼。</p>
<table><tr><td>场地</td><td>桂子山</td></tr></table></div>
<a href="/system/_content/download.jsp?urltype=news.DownloadAttachUrl&amp;id=1">考场.xls</a>
<footer>底部导航</footer></html>'''


class PageParserTests(unittest.TestCase):
    """用本地 HTML 覆盖网页入口解析，不依赖数据库或真实网络。"""

    def test_malformed_attachment_href_does_not_drop_the_page(self):
        html = ('<title>站点通知</title><a href="//附件1：申报表.xlsx">附件下载</a>'
                '<img src="//[invalid"><a href="/next.htm">下一页</a>')
        page = parse_page(html, HOST)
        self.assertEqual("站点通知", page.title)
        self.assertEqual([HOST + "/next.htm"], [a.href for a in page.anchors])

    def test_nested_text_and_pagination_metadata_are_preserved(self):
        html = ('<title>  招生  简章 </title><a href="../next.htm?a=1&amp;b=2" rel="next">'
                '<span>下</span>一页</a><div>2026-12-01</div>')
        page = parse_page(html, HOST + "/news/index.htm")
        self.assertEqual("招生 简章", page.title)
        self.assertIn("2026-12-01", page.visible_text)
        link, = page.anchors
        self.assertEqual((HOST + "/next.htm?a=1&b=2", "下一页", "next"),
                         (link.href, link.text, link.attributes["rel"]))

    def test_ignore_hidden_links_without_losing_surrounding_text(self):
        html = ('<a href="a.htm">日<svg><a href="hidden.htm">图标</a></svg>程</a>'
                '<noscript>脚本提示</noscript><style>样式</style><script>脚本</script>'
                '<a href="javascript:void(0)">按钮</a><a href="mailto:x@example.org">邮箱</a>')
        page = parse_page(html, HOST)
        self.assertEqual(["日程"], [link.text for link in page.anchors])
        self.assertNotIn("脚本", page.visible_text)
        self.assertNotIn("图标", page.visible_text)


class PilotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.store = Store(mysql(self))
        self.addCleanup(self.store.close)

    def test_attachment_exports_share_one_read_and_refresh_on_next_publish(self):
        # 补采前导出覆盖报告，补采后重新读取附件，保证同一批报告与文件的统计一致。
        store = self.store
        folder = self.folder
        parent = HOST + "/notice.htm"
        store.seed(parent, "测试站")
        store.capture({"url": parent, "source": "测试站"}, Response(200, "text/html", ARTICLE.encode()),
                      doc=parse_article(ARTICLE, parent))

        def add_one(*args, **kwargs):
            self.assertIn("附件登记 1 条", (folder / "初始库覆盖报告.md").read_text("utf-8"))
            with store.db:
                store.db.execute("INSERT INTO attachment_links(parent_url,url,name) VALUES(%s,%s,%s)",
                                 (parent, HOST + "/second.pdf", "补充说明"))

        with (patch.object(DiskBudget, "remaining", return_value=3 * GIB),
              patch("ccnu_app.collectors.website.service.collect_attachments", side_effect=add_one),
              patch.object(store, "attachments", wraps=store.attachments) as reads):
            collect_web(store, [(HOST + "/", "测试站")], folder, None, attachments_only=True)
            self.assertEqual(2, reads.call_count)
        self.assertIn("待取得 2 条", (folder / "初始库覆盖报告.md").read_text("utf-8"))
        self.assertIn("待取得附件原件 2 条", (folder / "试点报告.md").read_text("utf-8"))
        for name in ("batch_attachment_export.json", "knowledge_base.json"):
            self.assertEqual(2, len(json.loads((folder / name).read_text("utf-8"))["attachments"]))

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
