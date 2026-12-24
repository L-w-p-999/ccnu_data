"""验证附件的版本、格式和按正文检索。"""

import json
import sys
import tempfile
import unittest
from contextlib import closing
from io import BytesIO
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from mysql_case import mysql

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import subprocess

from ccnu_app.collectors.website.access import Access, Response, Robots
from ccnu_app.collectors.website.attachment_batch import import_manifest, write_export_request
from ccnu_app.collectors.website.attachment_formats import (
    MAX_ATTACHMENT_BYTES,
    MAX_DOCUMENT_BYTES,
    Extracted,
    extract_attachment,
    file_extension,
    validate_file,
)
from ccnu_app.collectors.website.attachments import (
    attachment_id,
    dedupe_local_attachments,
    fetch_attachment,
    fetch_external_static_attachments,
    import_attachment,
)
from ccnu_app.collectors.website.browser_batch import browser_downloads, requeue_attachments
from ccnu_app.collectors.website.disk_budget import GIB, DiskBudget, SpaceCheckError, SpaceLimit
from ccnu_app.collectors.website.parse import parse_article
from ccnu_app.collectors.website.report import export_json
from ccnu_app.collectors.website.storage import Store

PARENT = "https://test.ccnu.edu.cn/info/1/2.htm"
FILE_URL = "https://test.ccnu.edu.cn/system/_content/download.jsp?id=2"


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.store = Store(mysql(self))
        self.addCleanup(self.store.close)
        html = f'<title>考核通知</title><article>考试通知正文</article><a href="{FILE_URL}">附件5：框架图.xlsx</a>'
        self.store.seed(PARENT, "本科生院")
        self.store.capture({"url": PARENT, "source": "本科生院"}, Response(200, "text/html", html.encode()),
                           doc=parse_article(html, PARENT))
        self.key = attachment_id(PARENT, FILE_URL)

    def _sheet(self, phrase):
        import openpyxl
        with closing(openpyxl.Workbook()) as workbook:
            sheet = workbook.active
            sheet.title = "统考安排"
            sheet.merge_cells("A1:B1")
            sheet["A1"] = phrase
            stream = BytesIO()
            workbook.save(stream)
            return stream.getvalue()

    def test_browser_result_without_stop_keeps_batch_running(self):
        # 旧脚本对普通缺失结果可能省略 stop，批次仍需继续并保留真实失败状态。
        outcome = {"attachment_id": self.key, "status": "无法打开父通知"}
        process = CompletedProcess([], 0, json.dumps(outcome), "")
        with patch("ccnu_app.collectors.website.browser_batch._read_robots", return_value=(Robots(""), None)), \
             patch("ccnu_app.collectors.website.browser_batch.subprocess.run", return_value=process):
            self.assertEqual([outcome], browser_downloads(self.store, 1))
        self.assertEqual(("无法打开父通知", 0), tuple(self.store.db.execute(
            "SELECT status,paused FROM browser_attachment_attempts WHERE attachment_id=%s", (self.key,)
        ).fetchone()))

    def test_browser_guard_distinguishes_budget_from_check_error(self):
        # 区分真正超限和持续无法核对，后者必须带上原始错误且不能消耗附件的尝试机会。
        cases = (
            ({"spaceStatus": "浏览器暂存达到空间预算"}, SpaceLimit, "达到空间预算"),
            ({"spaceStatus": "浏览器暂存无法核对", "spaceDetail": "EPERM: stat pending.tmp"},
             SpaceCheckError, "EPERM: stat pending.tmp"),
        )
        for result, error_type, message in cases:
            with self.subTest(result=result):
                process = CompletedProcess([], 0, json.dumps(result), "")
                with patch("ccnu_app.collectors.website.browser_batch._read_robots", return_value=(Robots(""), None)), \
                     patch("ccnu_app.collectors.website.browser_batch.subprocess.run", return_value=process), \
                     self.assertRaisesRegex(error_type, message):
                    browser_downloads(self.store, 1)
        self.assertEqual([], self.store.rows("SELECT * FROM browser_attachment_attempts"))

    def test_transient_robots_connection_error_does_not_permanently_pause_origin(self):
        cache = {}
        with patch("ccnu_app.collectors.website.browser_batch._read_robots", return_value=(None, "robots 需复核（连接异常）")):
            self.assertEqual([], browser_downloads(self.store, 1, rules_cache=cache))
        self.assertEqual({}, cache)
        self.assertEqual([], self.store.rows("SELECT * FROM browser_attachment_attempts"))

    def test_initial_browser_batch_queues_multiple_sites_per_worker(self):
        # 模拟有充足任务的站点，检查每个来源只有一组、访问间隔生效且仍填满 60 个名额。
        items = []
        cache = {}
        rules = Robots("User-agent: *\nCrawl-delay: 7\n")
        for site in range(16):
            origin = f"https://site{site}.ccnu.edu.cn"
            cache[origin] = (rules, None)
            items.extend({"attachment_id": f"{site}-{number}", "parent_url": f"{origin}/notice/{number}",
                          "url": f"{origin}/attachment/{number}", "name": "附件"} for number in range(20))
        for workers, expected_sites in ((4, 8), (6, 12)):
            with self.subTest(workers=workers), \
                 patch("ccnu_app.collectors.website.browser_batch.missing_originals", return_value=items), \
                 patch("ccnu_app.collectors.website.browser_batch._run_browser", return_value=[]) as run:
                browser_downloads(self.store, 60, disk=DiskBudget(self.folder), rules_cache=cache, workers=workers)
                run.assert_called_once()
                groups = run.call_args.args[1]
                self.assertEqual(expected_sites, len({group["origin"] for group in groups}))
                self.assertEqual(expected_sites, len(groups))
                self.assertEqual(60, sum(len(group["tasks"]) for group in groups))
                self.assertEqual({7000}, {group["interval"] for group in groups})
                self.assertEqual(workers, run.call_args.kwargs["workers"])

    def test_attachment_changes_requeue_only_the_corresponding_notice(self):
        from ccnu_app.models import Article, Source
        from ccnu_app.processing.cleaner import make_webpage_id
        from ccnu_app.storage.repository import SqlArticles, SqlLibrary

        engine = self.store.db.engine
        articles = SqlArticles(engine)
        articles.save(Source.WEB, [Article(make_webpage_id(url), url, "通知", "正文", "学校", "")
                                   for url in (PARENT, PARENT + "/other")])
        # 模拟已完成的两篇通知。首次保存附件只唤醒一篇，重复字节不能再次唤醒。
        library = SqlLibrary(engine)
        library.apply(Source.WEB, [], [], batch=articles.pending(Source.WEB, 2))
        original = self._sheet("最新表格")
        import_attachment(self.store, self.key, original)
        rows = articles.pending(Source.WEB, 2)
        self.assertEqual([PARENT], [r["url"] for r in rows])
        library.apply(Source.WEB, [], [], batch=rows)
        import_attachment(self.store, self.key, original)
        self.assertFalse(articles.pending(Source.WEB, 2))
        import_attachment(self.store, self.key, self._sheet("更新表格"))
        self.assertEqual([PARENT], [r["url"] for r in articles.pending(Source.WEB, 2)])

    def test_new_bytes_replace_current_search_text(self):
        first = self._sheet("统一考试框架")
        one = import_attachment(self.store, self.key, first)
        repeat = import_attachment(self.store, self.key, first)
        two = import_attachment(self.store, self.key, self._sheet("桂子山考场"))
        self.assertEqual((1, 1, 2), (one["version"], repeat["version"], two["version"]))
        self.assertEqual([], self.store.search("统一考试框架"))
        hits = self.store.search("桂子山考场")
        self.assertEqual(PARENT, hits[0]["parent_url"])
        self.assertIn("统考安排", two["body"])
        self.assertIn("A1:B1", two["body"])
        exported = json.loads(export_json(self.store, self.folder).read_text(encoding="utf-8"))
        attachment = exported["attachments"][0]
        self.assertEqual("5", attachment["attachment_number"])
        self.assertTrue(attachment["has_text"])
        self.assertNotIn("versions", attachment)
        self.assertEqual(two["sha256"], attachment["original"]["sha256"])
        self.assertEqual(1, self.store.db.execute("SELECT COUNT(*) FROM web_attachments").fetchone()[0])

    def test_html_is_not_an_attachment_original_and_records_challenge(self):
        calls = []
        def send(url):
            calls.append(url)
            if url.endswith("/robots.txt"):
                return Response(404, "text/plain", b"")
            return Response(200, "text/html", "<title>附件下载</title>请输入验证码下载附件".encode())
        result = fetch_attachment(self.store, self.key, Access(self.store, send, interval=0, total=2))
        self.assertEqual("需要官网验证", result["status"])
        self.assertEqual([], self.store.rows("SELECT * FROM web_attachments"))
        self.assertEqual([FILE_URL], [url for url in calls if not url.endswith("/robots.txt")])
        with self.assertRaisesRegex(ValueError, "文件类型"):
            import_attachment(self.store, self.key, "<html>验证码</html>".encode())

    def test_invalid_unicode_preserves_original_and_indexes_readable_text(self):
        # 附件解析器偶尔会产生不成对的 Unicode 代理码位。原件仍能保存和下载。
        data = self._sheet("完整正文")
        with patch("ccnu_app.collectors.website.attachments.extract_attachment",
                   return_value=Extracted("可检索的完整正文\ud835", "可读")):
            row = import_attachment(self.store, self.key, data)
        self.assertEqual("部分可读", row["parse_status"])
        self.assertEqual(data, self.store.db.execute("SELECT data FROM attachment_originals").fetchone()[0])
        self.assertEqual(PARENT, self.store.search("完整正文")[0]["parent_url"])

    def test_batch_matches_source_and_keeps_unresolved_rows_visible(self):
        # 文件名与官网下载文字不同。校方清单给出的父通知和源地址决定归属。
        path, count = write_export_request(self.store, self.folder)
        self.assertEqual(1, count)
        self.assertEqual(self.key, json.loads(path.read_text(encoding="utf-8"))["attachments"][0]["attachment_id"])
        saved = self.folder / "exported.xlsx"
        saved.write_bytes(self._sheet("校方批量交付测试词"))
        manifest = self.folder / "export.json"
        manifest.write_text(json.dumps({"attachments": [
            {"attachment_id": self.key, "parent_url": "https://test.ccnu.edu.cn/wrong.htm", "file": saved.name},
            {"parent_url": PARENT, "url": FILE_URL, "file": "../outside.xlsx"},
            {"parent_url": PARENT, "url": FILE_URL, "file": saved.name},
        ]}), encoding="utf-8")
        results = import_manifest(self.store, manifest, None, "project")
        self.assertEqual(["未导入", "未导入", "已保存原件"], [item["status"] for item in results])
        self.assertEqual(self.key, results[2]["attachment_id"])
        self.assertEqual(PARENT, self.store.search("校方批量交付测试词")[0]["parent_url"])
        self.assertEqual(0, write_export_request(self.store, self.folder)[1])

    def test_rtf_doc_and_office_family_mismatch_and_empty_validation(self):
        # 校园站群常见将 RTF 存为 .doc，或链接后缀写成 .xls 但原件为 .xlsx。空文件与 PNG 仍须拒绝。
        rtf = rb"{\rtf1\ansi\ansicpg936{\fonttbl{\f0 SimSun;}}\u21326?\u24072?\'c9\'ea\'c7\'eb\'b1\'ed\par 2026}"
        self.assertEqual(".doc", validate_file("申请表.doc", rtf))
        extracted = extract_attachment(".doc", rtf)
        self.assertEqual("可读", extracted.status)
        self.assertIn("华师申请表", extracted.body)
        self.assertIn("2026", extracted.body)

        xlsx = self._sheet("表格内容核验")
        self.assertEqual(".xlsx", validate_file("汇总表.xls", xlsx))
        self.assertEqual(".xlsx", validate_file("申请表.doc", xlsx, fallback_name="实际表.xlsx"))
        with self.assertRaisesRegex(ValueError, "空文件"):
            validate_file("空文件.pdf", b"")
        with self.assertRaisesRegex(ValueError, "文件类型与附件名不符"):
            validate_file("错误图.docx", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    def test_official_cross_host_static_fetch_and_same_host_http_browser_schedule(self):
        cross_url = "https://xyh.ccnu.edu.cn/upload/static/2025/test.xlsx"
        http_same_url = "http://test.ccnu.edu.cn/system/_content/download.jsp?wbfileid=HTTP1"
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO attachment_links VALUES(%s,%s,%s,%s)",
                (PARENT, cross_url, "跨站静态表.xlsx", "待正式下载渠道"),
            )
            self.store.db.execute(
                "INSERT INTO attachment_links VALUES(%s,%s,%s,%s)",
                (PARENT, http_same_url, "同站HTTP附件.docx", "待正式下载渠道"),
            )
        cross_key = attachment_id(PARENT, cross_url)
        sheet = self._sheet("校友会跨站静态附件")

        def send(url):
            if url.endswith("/robots.txt"):
                return Response(404, "text/plain", b"")
            return Response(200, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", sheet)

        # 未授权跨站时保持拒绝；传入官网白名单后可正常拉取并索引。
        denied = fetch_attachment(self.store, cross_key, Access(self.store, send, interval=0))
        self.assertIn("另一个主机", denied["status"])
        ok = fetch_attachment(
            self.store, cross_key, Access(self.store, send, interval=0),
            allowed_hosts={"xyh.ccnu.edu.cn"},
        )
        self.assertEqual("可读", ok["status"])
        self.assertEqual(PARENT, self.store.search("校友会跨站静态附件")[0]["parent_url"])

        # 同站 http:// 附件也纳入浏览器同源下载队列。
        with patch("ccnu_app.collectors.website.browser_batch._read_robots", return_value=(Robots(""), None)), \
             patch("ccnu_app.collectors.website.browser_batch._run_browser", return_value=[]) as run:
            browser_downloads(self.store, 10)
            scheduled = {task["url"] for group in run.call_args.args[1] for task in group["tasks"]}
            self.assertIn(http_same_url, scheduled)

    def test_requeue_attachments_clears_only_missing_paused_and_retryable(self):
        second_url = "https://test.ccnu.edu.cn/system/_content/download.jsp?id=3"
        dead_url = "https://test.ccnu.edu.cn/system/_content/download.jsp?id=4"
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO attachment_links VALUES(%s,%s,%s,%s)",
                (PARENT, second_url, "点击失败.docx", "点击后未收到文件"),
            )
            self.store.db.execute(
                "INSERT INTO attachment_links VALUES(%s,%s,%s,%s)",
                (PARENT, dead_url, "缺失文件.pdf", "官网文件不存在或获取错误"),
            )
            self.store.db.executemany(
                "INSERT INTO browser_attachment_attempts VALUES(%s,%s,%s,%s)",
                [
                    (self.key, "https://test.ccnu.edu.cn", "官网限制访问", 1),
                    (attachment_id(PARENT, second_url), "https://test.ccnu.edu.cn", "点击后未收到文件", 0),
                    (attachment_id(PARENT, dead_url), "https://test.ccnu.edu.cn", "官网文件不存在或获取错误", 0),
                ],
            )
            self.store.db.execute(
                "INSERT INTO host_pauses VALUES('test.ccnu.edu.cn','https://test.ccnu.edu.cn/x','需要登录','')"
            )
        preview = requeue_attachments(
            self.store, include_paused=True, include_retryable=True,
            unpause_hosts=["test.ccnu.edu.cn"], dry_run=True,
        )
        self.assertEqual(1, preview["cleared_paused_attempts"])
        self.assertEqual(1, preview["cleared_retryable_attempts"])
        self.assertEqual(["test.ccnu.edu.cn"], preview["unpaused_hosts"])
        self.assertEqual(3, self.store.db.execute("SELECT COUNT(*) FROM browser_attachment_attempts").fetchone()[0])

        applied = requeue_attachments(
            self.store, include_paused=True, include_retryable=True,
            unpause_hosts=["test.ccnu.edu.cn"], dry_run=False,
        )
        self.assertFalse(applied["dry_run"])
        remaining = self.store.rows("SELECT attachment_id, status FROM browser_attachment_attempts")
        self.assertEqual([{"attachment_id": attachment_id(PARENT, dead_url), "status": "官网文件不存在或获取错误"}], remaining)
        self.assertEqual([], self.store.pauses())

    def test_browser_challenge_classifier_avoids_notice_false_positives_and_catches_blocks(self):
        script = Path(__file__).resolve().parents[1] / "ccnu_app" / "collectors" / "website" / "page_download_batch.cjs"
        probe = """
const { classifyChallenge, classifyHtmlResponse, sameDownloadTarget } = require(process.argv[1]);
const assert = require("node:assert/strict");

// 正常通知正文提及统一身份认证、验证码、访问受限，不得触发停站。
assert.equal(classifyChallenge({
  url: "https://skc.ccnu.edu.cn/info/1012/1641.htm",
  title: "【项目申报】2023年度国家社科基金申报通知-华中师范大学社科处",
  text: "统一身份认证入口 https://kygl.ccnu.edu.cn/ 请输入验证码登录外部系统",
  hasArticle: true,
  hasPasswordInput: false,
  hasCaptchaControl: false,
}), "");

// 真实登录页、验证码页和访问拦截页必须触发停站。
assert.equal(classifyChallenge({
  url: "https://account.ccnu.edu.cn/cas/login",
  title: "华中师范大学统一身份认证",
  text: "用户名 密码 登录",
  hasArticle: false,
  hasPasswordInput: true,
  hasCaptchaControl: false,
}), "官网限制访问");
assert.equal(classifyChallenge({
  url: "https://example.ccnu.edu.cn/sso",
  title: "统一身份认证",
  text: "扫码登录",
  hasArticle: false,
  hasPasswordInput: false,
  hasCaptchaControl: false,
}), "官网限制访问");
assert.equal(classifyChallenge({
  url: "https://econ.ccnu.edu.cn/system/_content/download.jsp?wbfileid=1",
  title: "附件下载",
  text: "请输入验证码下载附件",
  hasArticle: false,
  hasPasswordInput: false,
  hasCaptchaControl: true,
}), "需要官网验证码");
assert.equal(classifyChallenge({
  url: "https://example.ccnu.edu.cn/info/1/2.htm",
  title: "403 Forbidden",
  text: "访问被拒绝",
  hasArticle: false,
  hasPasswordInput: false,
  hasCaptchaControl: false,
}), "官网限制访问");

// download.jsp 返回“获取文件错误”应快速识别为缺失而非停站，返回验证码 HTML 应停站。
assert.deepEqual(
  classifyHtmlResponse("https://pxzx.ccnu.edu.cn/system/_content/download.jsp?wbfileid=1", "<div align='center' >获取文件错误</div>"),
  { status: "官网文件不存在或获取错误" }
);
assert.deepEqual(
  classifyHtmlResponse("https://econ.ccnu.edu.cn/system/_content/download.jsp?wbfileid=1", "<title>附件下载</title>请输入验证码下载附件"),
  { status: "需要官网验证码", stop: true }
);

// 校验 wbfileid 与同源，防止延迟下载串文件。
assert.equal(sameDownloadTarget(
  "https://lgc.ccnu.edu.cn/system/_content/download.jsp?wbfileid=AAA",
  "https://lgc.ccnu.edu.cn/system/_content/download.jsp?wbfileid=BBB",
  "https://lgc.ccnu.edu.cn"
), false);
assert.equal(sameDownloadTarget(
  "https://lgc.ccnu.edu.cn/system/_content/download.jsp?wbfileid=AAA",
  "https://lgc.ccnu.edu.cn/system/_content/download.jsp?wbfileid=AAA",
  "https://lgc.ccnu.edu.cn"
), true);
assert.equal(sameDownloadTarget(
  "https://other.ccnu.edu.cn/system/_content/download.jsp?wbfileid=AAA",
  "https://lgc.ccnu.edu.cn/system/_content/download.jsp?wbfileid=AAA",
  "https://lgc.ccnu.edu.cn"
), false);
// 校验文档类与非文档类大小上限区分。
const { sizeLimitForTask } = require(process.argv[1]);
const m32 = 32 * 1024 * 1024;
const m128 = 128 * 1024 * 1024;
assert.equal(sizeLimitForTask({ name: "2026招生指南.pdf", url: "https://a/download.jsp?id=1" }, "", m128), m128);
assert.equal(sizeLimitForTask({ name: "附件3-审查意见表.wps （次下载）", url: "https://a/download.jsp?id=2" }, "", m128), m128);
assert.equal(sizeLimitForTask({ name: "网考客户端.exe.zip", url: "https://a/download.jsp?id=3" }, "client.zip", m128), m32);
assert.equal(sizeLimitForTask({ name: "海报.png", url: "https://a/a.png" }, "a.png", m128), m32);
console.log("OK");
"""
        proc = subprocess.run(["node", "-e", probe, str(script)], capture_output=True, text=True, check=False)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual("OK", proc.stdout.strip())

    def test_images_wps_mhtml_doc_and_tiered_size_limits(self):
        # 图片附件支持按魔数入库并标为待 OCR；链接名写成 .docx 但服务器文件名为 .png 时按实际图片保存。
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
        jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 64
        self.assertEqual(".png", validate_file("公告图.png", png))
        self.assertEqual(".jpg", validate_file("通知图.jpeg", jpg))
        self.assertEqual(".png", validate_file("文学院名单.xlsx", png, fallback_name="图片7.png"))
        self.assertEqual(".jpg", validate_file("申报书.docx", jpg, fallback_name="image007.jpg"))
        self.assertEqual("待 OCR", extract_attachment(".png", png).status)
        self.assertEqual("待 OCR", extract_attachment(".jpg", jpg).status)

        # 带下载次数尾巴的 .wps 文件名可正确识别扩展名。
        self.assertEqual(".wps", file_extension("附件3-审查意见表.wps （次下载）"))
        self.assertEqual(".doc", validate_file("附件3.wps （12次下载）", rb"{\rtf1\ansi test}"))

        # MHTML 封装的 .doc（Word 另存为单文件网页）可校验并提取正文，普通 HTML 仍被拒绝。
        mhtml = (
            b"MIME-Version: 1.0\r\n"
            b'Content-Type: multipart/related; boundary="----BOUND"; type="text/html"\r\n\r\n'
            b"------BOUND\r\n"
            b"Content-Type: text/html; charset=utf-8\r\n\r\n"
            b"<html><head><style>.x{color:red}</style></head><body>"
            b"<!--[if gte mso 9]><xml><w:WordDocument/></xml><![endif]-->"
            b"<p>\xe5\x8d\x8e\xe4\xb8\xad\xe5\xb8\x88\xe8\x8c\x83\xe5\xa4\xa7\xe5\xad\xa6\xe6\x95\x99\xe5\xb8\x88\xe5\xbe\xb7\xe6\x80\xa7\xe7\xa0\x94\xe7\xa9\xb6</p>"
            b"<table><tr><td>\xe7\xac\xac\xe4\xb8\x80\xe8\x8a\x82</td><td>\xe5\xbc\x95\xe8\xa8\x80</td></tr></table>"
            b"</body></html>\r\n------BOUND--\r\n"
        )
        self.assertEqual(".doc", validate_file("论文.doc", mhtml))
        extracted = extract_attachment(".doc", mhtml)
        self.assertEqual("可读", extracted.status)
        self.assertIn("华中师范大学教师德性研究", extracted.body)
        self.assertIn("第一节 | 引言", extracted.body)
        self.assertNotIn("color:red", extracted.body)

        # 分级大小限制：文档放宽至 128 MiB，压缩包与图片仍保持 32 MiB 上限。
        big_pdf = b"%PDF-1.7\n" + b"0" * (MAX_ATTACHMENT_BYTES + 1024)
        self.assertEqual(".pdf", validate_file("招生指南.pdf", big_pdf))
        big_png = png + b"\x00" * MAX_ATTACHMENT_BYTES
        with self.assertRaisesRegex(ValueError, "32 MiB"):
            validate_file("大图.png", big_png)
        oversize_pdf = b"%PDF-1.7\n" + b"0" * MAX_DOCUMENT_BYTES
        with self.assertRaisesRegex(ValueError, "128 MiB"):
            validate_file("超大文档.pdf", oversize_pdf)

    def test_dedupe_local_attachments_reuses_same_and_cross_host_originals(self):
        # 同一份原件被站内另一通知（http 写法）及跨站通知（参数顺序不同）引用时，零网络复用原件与全文索引。
        wb_url = "https://test.ccnu.edu.cn/system/_content/download.jsp?urltype=news.DownloadAttachUrl&owner=1001&wbfileid=FILE99"
        http_same_url = wb_url.replace("https://", "http://")
        reordered_cross_url = "https://test.ccnu.edu.cn/system/_content/download.jsp?wbfileid=FILE99&owner=1001&urltype=news.DownloadAttachUrl"
        second_parent = "https://test.ccnu.edu.cn/info/1/99.htm"
        cross_parent = "https://other.ccnu.edu.cn/info/2/88.htm"
        for p_url, source in ((second_parent, "本科生院"), (cross_parent, "其他学院")):
            self.store.seed(p_url, source)
            self.store.capture({"url": p_url, "source": source}, Response(200, "text/html", b"<title>t</title><article>a</article>"))
        with self.store.db:
            self.store.db.execute("INSERT INTO attachment_links VALUES(%s,%s,%s,%s)", (PARENT, wb_url, "原件表.xlsx", "待正式下载渠道"))
            self.store.db.execute("INSERT INTO attachment_links VALUES(%s,%s,%s,%s)", (second_parent, http_same_url, "同站复用表.xlsx", "点击后未收到文件"))
            self.store.db.execute("INSERT INTO attachment_links VALUES(%s,%s,%s,%s)", (cross_parent, reordered_cross_url, "跨站复用表.xlsx", "待正式下载渠道"))
            self.store.db.execute(
                "INSERT INTO browser_attachment_attempts VALUES(%s,%s,%s,%s)",
                (attachment_id(second_parent, http_same_url), "https://test.ccnu.edu.cn", "点击后未收到文件", 0),
            )
        src_key = attachment_id(PARENT, wb_url)
        import_attachment(self.store, src_key, self._sheet("跨站去重复用验证词"))

        preview = dedupe_local_attachments(self.store, dry_run=True)
        self.assertEqual({"dry_run": True, "matched": 2, "same_host": 1, "cross_host": 1, "with_text": 2}, preview)

        applied = dedupe_local_attachments(self.store, dry_run=False)
        self.assertEqual({"dry_run": False, "matched": 2, "same_host": 1, "cross_host": 1, "with_text": 2}, applied)
        # 零二进制重复：attachment_originals 仍只存一份原件。
        self.assertEqual(1, self.store.db.execute("SELECT COUNT(*) FROM attachment_originals").fetchone()[0])
        self.assertEqual(3, self.store.db.execute("SELECT COUNT(*) FROM web_attachments").fetchone()[0])
        self.assertEqual([], self.store.rows("SELECT * FROM browser_attachment_attempts"))
        hits = {row["parent_url"] for row in self.store.search("跨站去重复用验证词")}
        self.assertEqual({PARENT, second_parent, cross_parent}, hits)

    def test_requeue_upgraded_targets_images_wps_and_oversize_docs_but_skips_archives_and_dead(self):
        cases = [
            ("https://test.ccnu.edu.cn/a.jpg", "图片.jpg", "原件未保存（暂不支持的文件类型 .jpg）", True, True),
            ("https://test.ccnu.edu.cn/b.wps", "申报表.wps （次下载）", "原件未保存（暂不支持的文件类型 .wps）", True, True),
            ("https://test.ccnu.edu.cn/download.jsp?id=10", "2026招生指南.pdf", "下载来源或大小有异常", True, True),
            ("https://test.ccnu.edu.cn/static/report.pdf", "年度工作报告.pdf", "响应超出大小预算", False, True),
            ("https://test.ccnu.edu.cn/download.jsp?id=11", "音频合集.zip", "下载来源或大小有异常", True, False),
            ("https://test.ccnu.edu.cn/download.jsp?id=12", "介绍视频.mp4", "下载来源或大小有异常", True, False),
            ("https://test.ccnu.edu.cn/download.jsp?id=13", "不存在.pdf", "官网文件不存在或获取错误", True, False),
        ]
        with self.store.db:
            for url, name, status, in_attempts, _ in cases:
                self.store.db.execute("INSERT INTO attachment_links VALUES(%s,%s,%s,%s)", (PARENT, url, name, status))
                if in_attempts:
                    self.store.db.execute(
                        "INSERT INTO browser_attachment_attempts VALUES(%s,%s,%s,%s)",
                        (attachment_id(PARENT, url), "https://test.ccnu.edu.cn", status, 0),
                    )
        summary = requeue_attachments(self.store, include_upgraded=True)
        self.assertEqual(4, summary["cleared_upgraded_attempts"])
        statuses = {
            row["url"]: row["status"]
            for row in self.store.rows("SELECT url, status FROM attachment_links WHERE parent_url=%s", (PARENT,))
        }
        for url, _, old_status, _, should_requeue in cases:
            self.assertEqual("待正式下载渠道" if should_requeue else old_status, statuses[url])

    def test_fetch_external_static_attachments_fetches_public_docs_and_skips_raw_ip(self):
        gov_url = "http://www.gov.cn/files/policy2026.xlsx"
        ip_url = "http://202.114.32.200/files/internal.xlsx"
        with self.store.db:
            self.store.db.execute("INSERT INTO attachment_links VALUES(%s,%s,%s,%s)", (PARENT, gov_url, "政策表.xlsx", "待正式下载渠道"))
            self.store.db.execute("INSERT INTO attachment_links VALUES(%s,%s,%s,%s)", (PARENT, ip_url, "旧IP文件.xlsx", "待正式下载渠道"))
        sheet = self._sheet("外部公开静态文档验证词")
        calls = []

        def send(url):
            calls.append(url)
            if url.endswith("/robots.txt"):
                return Response(404, "text/plain", b"")
            return Response(200, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", sheet)

        preview = fetch_external_static_attachments(self.store, limit=10, dry_run=True)
        self.assertEqual(1, preview["eligible"])
        self.assertEqual(["www.gov.cn"], preview["hosts"])

        outcome = fetch_external_static_attachments(
            self.store, limit=10, access=Access(self.store, send, interval=0, max_bytes=MAX_DOCUMENT_BYTES),
        )
        self.assertEqual(1, outcome["saved"])
        self.assertTrue(all("202.114.32.200" not in u for u in calls))
        self.assertEqual(PARENT, self.store.search("外部公开静态文档验证词")[0]["parent_url"])

    def test_staging_space_skips_browser_cache_eperm_while_enforcing_limits_and_real_errors(self):
        script = Path(__file__).resolve().parents[1] / "ccnu_app" / "collectors" / "website" / "staging_space.cjs"
        probe = """
const assert = require("node:assert/strict");
const { join } = require("node:path");
const { stagingSize, watchStaging } = require(process.argv[1]);

const root = join("C:", "tmp", "ccnu-browser-batch-test");
const cacheDir = join(root, "playwright_chromiumdev_profile-XXXXXX", "Default", "Cache", "No_Vary_Search");
const lockedTmp = join(cacheDir, "4fd583d9.tmp");
const incomingDir = join(root, "incoming-0");
const downloaded = join(incomingDir, "big.pdf");

const dirent = (name, isDir) => ({ name, isDirectory: () => isDir, isFile: () => !isDir });
const tree = new Map([
  [root, [dirent("playwright_chromiumdev_profile-XXXXXX", true), dirent("incoming-0", true)]],
  [join(root, "playwright_chromiumdev_profile-XXXXXX"), [dirent("Default", true)]],
  [join(root, "playwright_chromiumdev_profile-XXXXXX", "Default"), [dirent("Cache", true)]],
  [join(root, "playwright_chromiumdev_profile-XXXXXX", "Default", "Cache"), [dirent("No_Vary_Search", true)]],
  [cacheDir, [dirent("4fd583d9.tmp", false), dirent("index", false)]],
  [incomingDir, [dirent("big.pdf", false)]],
]);

function makeErr(code, syscall, message) {
  const err = new Error(message);
  err.code = code;
  err.syscall = syscall;
  return err;
}

// 1. Edge 缓存临时文件返回 Windows EPERM 时，应跳过该单文件并继续正确累加下载文件体积。
const bytes = stagingSize(root, {
  platform: "win32",
  readdirSync: dir => tree.get(dir) || [],
  statSync: target => {
    if (target === lockedTmp) throw makeErr("EPERM", "stat", "EPERM: operation not permitted, stat " + target);
    if (target === downloaded) return { size: 5000 };
    return { size: 200 };
  },
});
assert.equal(bytes, 5200);

// 2. 非浏览器配置目录（如 incoming-0）持续出现 EPERM 时，仍应在重试耗尽后上报无法核对。
// 独立 Node 进程内手动推进计时器。按回调次数验证停止条件，不依赖 CPU 调度速度。
const timers = new Set();
global.setInterval = fn => { timers.add(fn); return fn; };
global.clearInterval = fn => timers.delete(fn);
function checkTicks() {
  for (let i = 0; i < 6; i++) for (const tick of timers) tick();
  assert.equal(timers.size, 0);
}
let checkErr;
let statCalls = 0;
const stop1 = watchStaging(root, 10000, 1000, 500, failure => { checkErr = failure; }, {
  platform: "win32",
  checkIntervalMs: 10,
  maxConsecutiveFailures: 3,
  statfsSync: () => ({ bavail: 10000, bsize: 4096 }),
  readdirSync: dir => (dir === root ? [dirent("incoming-0", true)] : [dirent("big.pdf", false)]),
  statSync: () => {
    statCalls += 1;
    throw makeErr("EPERM", "stat", "EPERM: stat incoming");
  },
});

checkTicks();
stop1();
assert.equal(statCalls, 3);
assert.equal(checkErr?.spaceStatus, "浏览器暂存无法核对");
assert.match(checkErr?.spaceDetail || "", /EPERM: stat incoming/);

// 3. 即使缓存文件有 EPERM，真正的空间超限（磁盘余量不足）仍必须立即触发停机。
let budgetErr;
const stop2 = watchStaging(root, 10000, 5000, 1000, failure => { budgetErr = failure; }, {
  platform: "win32",
  checkIntervalMs: 10,
  maxConsecutiveFailures: 3,
  statfsSync: () => ({ bavail: 1, bsize: 4096 }),
  readdirSync: () => [],
});
checkTicks();
stop2();
assert.deepEqual(budgetErr, { spaceStatus: "浏览器暂存达到空间预算" });

// 4. 非可重试文件系统错误（如 EIO）须立即停止并保留异常。
let ioErr;
let ioCalls = 0;
const stop3 = watchStaging(root, 10000, 1000, 500, failure => { ioErr = failure; }, {
  platform: "win32",
  checkIntervalMs: 10,
  maxConsecutiveFailures: 5,
  statfsSync: () => {
    ioCalls += 1;
    throw makeErr("EIO", "statfs", "EIO: disk read failed");
  },
});
checkTicks();
stop3();
assert.equal(ioCalls, 1);
assert.equal(ioErr?.spaceStatus, "浏览器暂存无法核对");
assert.match(ioErr?.spaceDetail || "", /EIO: disk read failed/);
console.log("OK");
"""
        proc = subprocess.run(["node", "-e", probe, str(script)], capture_output=True, text=True, check=False)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual("OK", proc.stdout.strip())

    def test_batch_respects_available_disk_after_reserves(self):
        """空间低于满批要求时，仍需给原库日志、文档和浏览器留足暂存空间。"""
        disk = DiskBudget(self.folder)
        origin = "https://example.ccnu.edu.cn"
        items = [{"attachment_id": str(n), "parent_url": f"{origin}/notice/{n}",
                  "url": f"{origin}/attachment/{n}", "name": "附件.docx"} for n in range(10)]
        # 单个工作线程的存储预算只允许再接纳三份附件。
        remaining = GIB + 7 * MAX_DOCUMENT_BYTES + 3 * MAX_ATTACHMENT_BYTES
        with patch.object(disk, "remaining", return_value=remaining), \
                patch("ccnu_app.collectors.website.browser_batch.missing_originals", return_value=items), \
                patch("ccnu_app.collectors.website.browser_batch._run_browser", return_value=[]) as run:
            browser_downloads(self.store, 10, disk=disk, rules_cache={origin: (Robots(""), None)}, workers=1)
            run.assert_called_once()
            self.assertEqual(3, sum(len(group["tasks"]) for group in run.call_args.args[1]))

    def test_tail_few_sites_fill_full_batch_limit_and_parallel_import_commits_cleanly(self):
        # 1. 仅剩 3 个大站、4 并发槽位时，自动为大站分片填满全部 4 个浏览器槽位（合计 180 项），且同站分片不重复父页。
        # 验证分片上限时固定可用空间。宿主机的磁盘余量不应改变这组调度断言。
        disk = DiskBudget(self.folder)
        self.enterContext(patch.object(disk, "remaining", return_value=40 * GIB))
        items = []
        cache = {}
        rules = Robots("")
        for site, count in ((0, 120), (1, 80), (2, 80)):
            origin = f"https://tail{site}.ccnu.edu.cn"
            cache[origin] = (rules, None)
            items.extend({"attachment_id": f"tail-{site}-{number}", "parent_url": f"{origin}/notice/{number // 2}",
                          "url": f"{origin}/attachment/{number}", "name": "附件.docx"} for number in range(count))
        with patch("ccnu_app.collectors.website.browser_batch.missing_originals", return_value=items), \
             patch("ccnu_app.collectors.website.browser_batch._run_browser", return_value=[]) as run:
            browser_downloads(self.store, 180, disk=disk, rules_cache=cache, workers=4)
            run.assert_called_once()
            groups = run.call_args.args[1]
            self.assertEqual(4, len(groups))
            self.assertEqual(180, sum(len(group["tasks"]) for group in groups))
            tail0_shards = [group for group in groups if group["origin"] == "https://tail0.ccnu.edu.cn"]
            self.assertEqual(2, len(tail0_shards))
            # 同一父页的附件应集中在同一分片，不跨浏览器重复加载同一父通知。
            parents_a = {t["parent_url"] for t in tail0_shards[0]["tasks"]}
            parents_b = {t["parent_url"] for t in tail0_shards[1]["tasks"]}
            self.assertEqual(set(), parents_a & parents_b)

        # 2. 仅剩 1 个大站、4 并发时，按默认单站上限拆分为 3 个均衡分片（60×3=180）；若显式设 max_per_origin=1 则退回单分片。
        single_origin = "https://big.ccnu.edu.cn"
        single_items = [
            {"attachment_id": f"big-{n}", "parent_url": f"{single_origin}/notice/{n // 2}",
             "url": f"{single_origin}/attachment/{n}", "name": "附件.docx"}
            for n in range(200)
        ]
        with patch("ccnu_app.collectors.website.browser_batch.missing_originals", return_value=single_items), \
             patch("ccnu_app.collectors.website.browser_batch._run_browser", return_value=[]) as run:
            browser_downloads(self.store, 180, disk=disk,
                              rules_cache={single_origin: (rules, None)}, workers=4)
            groups = run.call_args.args[1]
            self.assertEqual(3, len(groups))
            self.assertEqual([60, 60, 60], sorted(len(group["tasks"]) for group in groups))
        with patch("ccnu_app.collectors.website.browser_batch.missing_originals", return_value=single_items), \
             patch("ccnu_app.collectors.website.browser_batch._run_browser", return_value=[]) as run:
            browser_downloads(self.store, 180, disk=disk,
                              rules_cache={single_origin: (rules, None)}, workers=4, max_per_origin=1)
            groups = run.call_args.args[1]
            self.assertEqual(1, len(groups))
            self.assertEqual(180, len(groups[0]["tasks"]))

        # 3. robots 明确声明慢速 Crawl-delay (>2s) 的站点严格保持单分片，不拆分并发。
        slow_rules = Robots("User-agent: *\nCrawl-delay: 5\n")
        with patch("ccnu_app.collectors.website.browser_batch.missing_originals", return_value=single_items), \
             patch("ccnu_app.collectors.website.browser_batch._run_browser", return_value=[]) as run:
            browser_downloads(self.store, 180, disk=disk,
                              rules_cache={single_origin: (slow_rules, None)}, workers=4)
            groups = run.call_args.args[1]
            self.assertEqual(1, len(groups))
            self.assertEqual(5000, groups[0]["interval"])

        # 4. 验证同站共享熔断：当同站另一分片已触发停站时，兄弟分片立即中止且不误报未触达条目。
        script = Path(__file__).resolve().parents[1] / "ccnu_app" / "collectors" / "website" / "page_download_batch.cjs"
        probe = """
const assert = require("node:assert/strict");
const { processOrigin } = require(process.argv[1]);

let stopped = false;
let gotoCount = 0;
const fakeBrowser = {
  async newContext() {
    return {
      async routeWebSocket() {},
      async route() {},
      on() {},
      off() {},
      pages() { return []; },
      async newPage() {
        return {
          url() { return "https://big.ccnu.edu.cn/notice/1"; },
          async goto() {
            gotoCount += 1;
            stopped = true;
            return { ok: () => true, status: () => 200 };
          },
        };
      },
      async close() {},
    };
  },
};

(async () => {
  const reported = [];
  await processOrigin(
    fakeBrowser,
    "https://big.ccnu.edu.cn",
    [
      { attachment_id: "A1", parent_url: "https://big.ccnu.edu.cn/notice/1", url: "https://big.ccnu.edu.cn/f1.pdf" },
      { attachment_id: "A2", parent_url: "https://big.ccnu.edu.cn/notice/2", url: "https://big.ccnu.edu.cn/f2.pdf" },
    ],
    ".",
    0,
    (task, res) => reported.push({ id: task.attachment_id, ...res }),
    () => "",
    async () => {},
    32 * 1024 * 1024,
    () => stopped,
    () => { stopped = true; },
  );
  assert.equal(gotoCount, 1);
  assert.deepEqual(reported, []);
  console.log("OK");
})();
"""
        proc = subprocess.run(["node", "-e", probe, str(script)], capture_output=True, text=True, check=False)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual("OK", proc.stdout.strip())

        # 5. 验证并行提取 + 单事务批量入库同时正确处理有效附件、损坏文件与未下载失败项。
        second_url = "https://test.ccnu.edu.cn/system/_content/download.jsp?id=99"
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO attachment_links VALUES(%s,%s,%s,%s)",
                (PARENT, second_url, "损坏文件.xlsx", "待正式下载渠道"),
            )
        second_key = attachment_id(PARENT, second_url)
        sheet_bytes = self._sheet("并发批量入库验证词")

        def fake_node(cmd, *, input, **kwargs):
            payload = json.loads(input)
            dest = Path(payload["destination"])
            (dest / self.key).write_bytes(sheet_bytes)
            (dest / second_key).write_bytes(b"<html>not an xlsx</html>")
            out = "\n".join([
                json.dumps({"attachment_id": self.key, "status": "已下载", "filename": "ok.xlsx"}),
                json.dumps({"attachment_id": second_key, "status": "已下载", "filename": "bad.xlsx"}),
            ])
            return CompletedProcess(cmd, 0, out, "")

        with patch("ccnu_app.collectors.website.browser_batch._read_robots", return_value=(Robots(""), None)), \
             patch("ccnu_app.collectors.website.browser_batch.subprocess.run", side_effect=fake_node):
            outcomes = browser_downloads(self.store, 10, disk=DiskBudget(self.folder))
        by_id = {row["attachment_id"]: row["status"] for row in outcomes}
        self.assertEqual("原件已保存，可读", by_id[self.key])
        self.assertIn("文件类型与附件名不符", by_id[second_key])
        self.assertEqual(PARENT, self.store.search("并发批量入库验证词")[0]["parent_url"])

    def test_cross_subdomain_ccnu_attachments_scheduled_without_poisoning_parent_pause(self):
        cross_url = "https://cwc.ccnu.edu.cn/system/_content/download.jsp?urltype=news.DownloadAttachUrl&owner=1&wbfileid=CWC1"
        paused_url = "https://jwc.ccnu.edu.cn/system/_content/download.jsp?urltype=news.DownloadAttachUrl&owner=2&wbfileid=JWC1"
        external_url = "https://external.example/files/policy.pdf"
        with self.store.db:
            self.store.db.execute("INSERT INTO host_pauses VALUES('jwc.ccnu.edu.cn', %s, '验证码', '')", (paused_url,))
            for url, name in (
                (cross_url, "跨子域财务附件.docx"),
                (paused_url, "停站跨子域附件.docx"),
                (external_url, "校外附件.pdf"),
            ):
                self.store.db.execute(
                    "INSERT INTO attachment_links VALUES(%s,%s,%s,%s)",
                    (PARENT, url, name, "待正式下载渠道"),
                )
        cross_key = attachment_id(PARENT, cross_url)

        # 仅调度同源与非停站 *.ccnu.edu.cn 跨子域附件；停站目标与校外域继续排除。
        with patch("ccnu_app.collectors.website.browser_batch._read_robots", return_value=(Robots(""), None)), \
             patch("ccnu_app.collectors.website.browser_batch._run_browser", return_value=[]) as run:
            browser_downloads(self.store, 10)
            scheduled = {task["url"] for group in run.call_args.args[1] for task in group["tasks"]}
            self.assertIn(cross_url, scheduled)
            self.assertNotIn(paused_url, scheduled)
            self.assertNotIn(external_url, scheduled)

        # 跨子域附件触发验证码时，仅记录该条目状态且 paused=0，不误停父站或目标站的同源采集。
        outcome = {"attachment_id": cross_key, "status": "需要官网验证码", "stop": True}
        process = CompletedProcess([], 0, json.dumps(outcome), "")
        with patch("ccnu_app.collectors.website.browser_batch._read_robots", return_value=(Robots(""), None)), \
             patch("ccnu_app.collectors.website.browser_batch.subprocess.run", return_value=process):
            browser_downloads(self.store, 10)
        row = self.store.db.execute(
            "SELECT origin, status, paused FROM browser_attachment_attempts WHERE attachment_id=%s",
            (cross_key,),
        ).fetchone()
        self.assertEqual(("https://test.ccnu.edu.cn", "需要官网验证码", 0), tuple(row))

        # 不可达跨子域目标在同一批内只探一次 robots，并记录可重试状态（paused=0），不污染跨批缓存。
        dead_urls = [
            "https://dead.ccnu.edu.cn/system/_content/download.jsp?id=1",
            "https://dead.ccnu.edu.cn/system/_content/download.jsp?id=2",
        ]
        with self.store.db:
            for url in dead_urls:
                self.store.db.execute(
                    "INSERT INTO attachment_links VALUES(%s,%s,%s,%s)",
                    (PARENT, url, "失联旧站附件.doc", "待正式下载渠道"),
                )
        dead_calls = []

        def fake_robots(_store, site_origin):
            dead_calls.append(site_origin)
            if site_origin == "https://dead.ccnu.edu.cn":
                return None, "robots 未取得（连接异常）"
            return Robots(""), None

        shared_cache = {}
        with patch("ccnu_app.collectors.website.browser_batch._read_robots", side_effect=fake_robots), \
             patch("ccnu_app.collectors.website.browser_batch._run_browser", return_value=[]):
            browser_downloads(self.store, 10, rules_cache=shared_cache)
        self.assertEqual(1, dead_calls.count("https://dead.ccnu.edu.cn"))
        self.assertNotIn("https://dead.ccnu.edu.cn", shared_cache)
        for url in dead_urls:
            dead_row = self.store.db.execute(
                "SELECT status, paused FROM browser_attachment_attempts WHERE attachment_id=%s",
                (attachment_id(PARENT, url),),
            ).fetchone()
            self.assertEqual(("robots 未取得（连接异常）", 0), tuple(dead_row))

        # 校内跨子域下载目标匹配校验：允许同为 *.ccnu.edu.cn 且匹配目标主机，拒绝域外或串站下载。
        script = Path(__file__).resolve().parents[1] / "ccnu_app" / "collectors" / "website" / "page_download_batch.cjs"
        probe = """
const assert = require("node:assert/strict");
const { sameDownloadTarget } = require(process.argv[1]);
assert.equal(sameDownloadTarget(
  "https://cwc.ccnu.edu.cn/system/_content/download.jsp?wbfileid=AAA",
  "https://cwc.ccnu.edu.cn/system/_content/download.jsp?wbfileid=AAA",
  "https://marx.ccnu.edu.cn"
), true);
assert.equal(sameDownloadTarget(
  "https://evil.example/file.pdf",
  "https://evil.example/file.pdf",
  "https://marx.ccnu.edu.cn"
), false);
console.log("OK");
"""
        proc = subprocess.run(["node", "-e", probe, str(script)], capture_output=True, text=True, check=False)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual("OK", proc.stdout.strip())
