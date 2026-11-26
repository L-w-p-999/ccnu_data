"""验证项目 .env 加载、附件暂存隔离、重名避冲突与 URL 路由入库。"""

import os
import sys
import tempfile
import unittest
from contextlib import closing
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from ccnu_pilot.access import Access, Response
from ccnu_pilot.attachments import attachment_id, download_with_review, fetch_attachment
from ccnu_pilot.browser_batch import browser_downloads
from ccnu_pilot.ccnu_download import CCNUDownloadClient, DEFAULT_ENV_PATH, load_project_env
from ccnu_pilot.disk_budget import DiskBudget
from ccnu_pilot.initial_attachments import collect_attachments
from ccnu_pilot.parse import parse_article
from ccnu_pilot.storage import Store

GS_PARENT = "https://gs.ccnu.edu.cn/info/1028/6263.htm"
GS_TARGET_URL = (
    "https://gs.ccnu.edu.cn/system/_content/download.jsp"
    "?urltype=news.DownloadAttachUrl&owner=1925099496&wbfileid=TESTFILE001"
)
GS_SECOND_URL = (
    "https://gs.ccnu.edu.cn/system/_content/download.jsp"
    "?urltype=news.DownloadAttachUrl&owner=1925099496&wbfileid=TESTFILE002"
)
GS_OTHER_OWNER_URL = (
    "https://gs.ccnu.edu.cn/system/_content/download.jsp"
    "?urltype=news.DownloadAttachUrl&owner=1442503337&wbfileid=TESTFILE003"
)


class _FakeHttpResponse:
    def __init__(self, *, url="", status_code=200, headers=None, content=b"", text=None):
        self.url = url
        self.status_code = status_code
        self.headers = headers or {}
        self.content = content if content else (text.encode("utf-8") if text is not None else b"")
        self._text = text

    @property
    def text(self):
        if self._text is not None:
            return self._text
        return self.content.decode("utf-8", errors="replace")

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeSession:
    def __init__(self, responses):
        self.headers = {}
        self.calls = []
        self._responses = list(responses)
        self.closed = False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self._responses.pop(0)

    def close(self):
        self.closed = True


def _sample_xlsx(phrase):
    import openpyxl

    with closing(openpyxl.Workbook()) as workbook:
        sheet = workbook.active
        sheet.title = "复试名单"
        sheet["A1"] = phrase
        stream = BytesIO()
        workbook.save(stream)
        return stream.getvalue()


def _sample_pdf_bytes():
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    stream = BytesIO()
    writer.write(stream)
    return stream.getvalue()


class CCNUDownloadTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.store = Store(self.folder / "test.db")
        self.addCleanup(self.store.close)
        # 故意使用不含扩展名的链接文字，检验入库时仍能拿到服务端原始 filename 辅助校验格式。
        html = (
            f'<title>研究生复试通知</title><article>复试安排正文</article>'
            f'<a href="{GS_TARGET_URL}">附件1</a>'
        )
        self.store.seed(GS_PARENT, "研究生院")
        self.store.capture(
            {"url": GS_PARENT, "source": "研究生院"},
            Response(200, "text/html", html.encode("utf-8")),
            doc=parse_article(html, GS_PARENT),
        )
        self.key = attachment_id(GS_PARENT, GS_TARGET_URL)

    def test_project_dotenv_exists_and_loads_ds_api_env(self):
        self.assertTrue(DEFAULT_ENV_PATH.is_file(), "项目根目录应存在 .env 文件")
        with patch.dict(os.environ, {}, clear=True):
            loaded = load_project_env(DEFAULT_ENV_PATH)
            self.assertIn("DEEPSEEK_API_KEY", loaded)
            self.assertEqual("https://api.deepseek.com", os.environ["DEEPSEEK_BASE_URL"])

    def test_dotenv_loader_respects_existing_env_unless_override(self):
        env_file = self.folder / ".env"
        env_file.write_text(
            "# 注释行\n"
            "DEEPSEEK_API_KEY=sk-from-dotenv # 行内注释\n"
            'export DEEPSEEK_BASE_URL="https://api.deepseek.com"\n',
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-existing"}, clear=True):
            load_project_env(env_file, override=False)
            self.assertEqual("sk-existing", os.environ["DEEPSEEK_API_KEY"])
            self.assertEqual("https://api.deepseek.com", os.environ["DEEPSEEK_BASE_URL"])

            load_project_env(env_file, override=True)
            self.assertEqual("sk-from-dotenv", os.environ["DEEPSEEK_API_KEY"])

    def test_is_target_url_matches_only_expected_gs_download_links(self):
        self.assertTrue(CCNUDownloadClient.is_target_url(GS_TARGET_URL))
        self.assertFalse(CCNUDownloadClient.is_target_url(GS_OTHER_OWNER_URL))
        self.assertFalse(CCNUDownloadClient.is_target_url(GS_TARGET_URL.replace("https://", "http://")))
        self.assertFalse(CCNUDownloadClient.is_target_url(
            "https://gs.ccnu.edu.cn/system/_content/download.jsp?urltype=news.DownloadAttachUrl&owner=1925099496"
        ))

    def test_standalone_download_sanitizes_and_avoids_filename_collision(self):
        pdf_one = _sample_pdf_bytes()
        pdf_two = _sample_pdf_bytes() + b"\n%second"
        session = _FakeSession([
            _FakeHttpResponse(
                url=GS_TARGET_URL,
                headers={
                    "Content-Type": "application/pdf",
                    "Content-Disposition": 'attachment; filename="../../outside/notice:1?.pdf"',
                },
                content=pdf_one,
            ),
            _FakeHttpResponse(
                url=GS_SECOND_URL,
                headers={
                    "Content-Type": "application/pdf",
                    "Content-Disposition": 'attachment; filename="notice:1?.pdf"',
                },
                content=pdf_two,
            ),
        ])
        client = CCNUDownloadClient(session=session)
        out_dir = self.folder / "dl"
        first = client.download(GS_TARGET_URL, output_dir=out_dir)
        second = client.download(GS_SECOND_URL, output_dir=out_dir)

        self.assertEqual(out_dir / "notice_1_.pdf", first)
        self.assertEqual(out_dir / "notice_1__TESTFILE002.pdf", second)
        self.assertEqual(pdf_one, first.read_bytes())
        self.assertEqual(pdf_two, second.read_bytes())
        self.assertEqual("notice_1_.pdf", client.last_filename)

    def test_staged_name_saves_by_attachment_id_while_preserving_original_filename(self):
        sheet = _sample_xlsx("暂存命名保留原始文件名")
        session = _FakeSession([
            _FakeHttpResponse(
                url=GS_TARGET_URL,
                headers={
                    "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "Content-Disposition": "attachment; filename*=UTF-8''%E5%A4%8D%E8%AF%95%E8%A1%A8.xlsx",
                },
                content=sheet,
            ),
        ])
        client = CCNUDownloadClient(session=session)
        staged = client.download(GS_TARGET_URL, output_dir=self.folder / "stage", staged_name=self.key)

        self.assertEqual(self.folder / "stage" / self.key, staged)
        self.assertEqual("复试表.xlsx", client.last_filename)
        self.assertEqual(sheet, staged.read_bytes())

    def test_fetch_attachment_and_review_download_use_temp_staging_and_cleanup(self):
        sheet = _sample_xlsx("研究生院临时暂存清理测试")
        staging_root = self.folder / "staging_root"
        staging_root.mkdir()
        fake_session = _FakeSession([
            _FakeHttpResponse(
                url=GS_TARGET_URL,
                headers={
                    "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "Content-Disposition": 'attachment; filename="plan.xlsx"',
                },
                content=sheet,
            ),
        ])
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO host_pauses VALUES('gs.ccnu.edu.cn', ?, '验证码', '')",
                (GS_TARGET_URL,),
            )

        with patch("ccnu_pilot.ccnu_download.requests.Session", return_value=fake_session):
            result = fetch_attachment(
                self.store,
                self.key,
                Access(self.store, lambda _: self.fail("不应走普通 HTTP")),
                staging_dir=staging_root,
            )
        self.assertEqual("可读", result["status"])
        self.assertEqual(1, result["version"])
        self.assertEqual(GS_PARENT, self.store.search("研究生院临时暂存清理测试")[0]["parent_url"])
        self.assertTrue(fake_session.closed)
        # 临时目录入库后已自动清理，无残留文件。
        self.assertEqual([], list(staging_root.iterdir()))

        # 同名但不同 URL 的另一条附件入库时不会相互冲突。
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO attachment_links VALUES(?,?,?,?)",
                (GS_PARENT, GS_SECOND_URL, "附件1", "待正式下载渠道"),
            )
        second_key = attachment_id(GS_PARENT, GS_SECOND_URL)
        second_session = _FakeSession([
            _FakeHttpResponse(
                url=GS_SECOND_URL,
                headers={"Content-Disposition": 'attachment; filename="plan.xlsx"'},
                content=_sample_xlsx("同名第二份附件独立入库"),
            ),
        ])
        with patch("ccnu_pilot.ccnu_download.requests.Session", return_value=second_session), \
             patch("ccnu_pilot.attachments.subprocess.run", side_effect=AssertionError("不应启动浏览器")):
            row = download_with_review(self.store, second_key, staging_dir=staging_root)
        self.assertEqual(1, row["version"])
        self.assertEqual("可读", row["parse_status"])
        self.assertEqual(GS_PARENT, self.store.search("同名第二份附件独立入库")[0]["parent_url"])
        self.assertEqual([], list(staging_root.iterdir()))

        # 未命中的其他 owner URL 保持原有 Access.fetch 逻辑。
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO attachment_links VALUES(?,?,?,?)",
                (GS_PARENT, GS_OTHER_OWNER_URL, "其他栏目附件.xlsx", "待正式下载渠道"),
            )
        other_key = attachment_id(GS_PARENT, GS_OTHER_OWNER_URL)
        fallback = fetch_attachment(
            self.store,
            other_key,
            Access(self.store, lambda _: Response(200, "text/html", b""), interval=0),
        )
        self.assertEqual("网站已暂停", fallback["status"])

    def test_collect_attachments_and_browser_downloads_stage_inside_disk_folder(self):
        sheet = _sample_xlsx("批量补采临时目录清理词")
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO host_pauses VALUES('gs.ccnu.edu.cn', ?, '验证码', '')",
                (GS_TARGET_URL,),
            )
        fake_session = _FakeSession([
            _FakeHttpResponse(
                url=GS_TARGET_URL,
                headers={"Content-Disposition": 'attachment; filename="gs.xlsx"'},
                content=sheet,
            ),
        ])
        with patch("ccnu_pilot.ccnu_download.requests.Session", return_value=fake_session), \
             patch("ccnu_pilot.initial_attachments.browser_downloads", return_value=[]):
            collect_attachments(self.store, DiskBudget(self.folder), lambda: None, {}, browser_batches=0)
        self.assertEqual(GS_PARENT, self.store.search("批量补采临时目录清理词")[0]["parent_url"])
        self.assertEqual([], list(self.folder.glob("ccnu-attachment-*")))

        with self.store.db:
            self.store.db.execute(
                "INSERT INTO attachment_links VALUES(?,?,?,?)",
                (GS_PARENT, GS_SECOND_URL, "附件1", "待正式下载渠道"),
            )
        second_key = attachment_id(GS_PARENT, GS_SECOND_URL)
        second_session = _FakeSession([
            _FakeHttpResponse(
                url=GS_SECOND_URL,
                headers={"Content-Disposition": 'attachment; filename="gs.xlsx"'},
                content=_sample_xlsx("浏览器批次暂存无冲突词"),
            ),
        ])
        with patch("ccnu_pilot.ccnu_download.requests.Session", return_value=second_session), \
             patch("ccnu_pilot.browser_batch._run_browser", side_effect=AssertionError("不应启动 Playwright")):
            outcomes = browser_downloads(self.store, 5, disk=DiskBudget(self.folder))
        self.assertEqual([{"attachment_id": second_key, "status": "原件已保存，可读"}], outcomes)
        self.assertEqual(GS_PARENT, self.store.search("浏览器批次暂存无冲突词")[0]["parent_url"])
        self.assertEqual([], list(self.folder.glob("ccnu-attachment-*")))


if __name__ == "__main__":
    unittest.main()
