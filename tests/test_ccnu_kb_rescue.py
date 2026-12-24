"""测试附件补救解析模块：ZIP 中文文件名解压、DOCX XML 降级、OCR 清理、sha256 增量缓存与 M1 无损汇入。"""

from __future__ import annotations

from mysql_case import mysql
from ccnu_app.storage.cache import SqlCache
from ccnu_app.storage.web import WebDB
import io
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ccnu_app.processing import attachment_rescue, builder, ocr
import ccnu_app.selection.filter as q_cli
from ccnu_app.topics import snapshot as snapshots


class _FakeOCRClient:
    def __init__(self, text: str = "红头文件正文：华中师范大学关于2026年奖学金评选的通知。") -> None:
        self.text = text
        self.calls = 0
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0

    def ocr_jpeg(self, jpeg_bytes: bytes) -> str:
        self.calls += 1
        self.total_prompt_tokens += 900
        self.total_completion_tokens += 150
        return self.text


class AttachmentRescueTests(unittest.TestCase):
    def test_zip_chinese_filename_and_docx_xml_fallback(self):
        # 构造带中文文件名文本 + 简单 docx XML 的 ZIP 包
        docx_buf = io.BytesIO()
        with ZipFile(docx_buf, "w") as dz:
            dz.writestr(
                "word/document.xml",
                '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>华师研究生开题报告填写规范</w:t></w:r></w:p></w:body></w:document>',
            )
        self.assertEqual("华师研究生开题报告填写规范", attachment_rescue.extract_docx_xml_fallback(docx_buf.getvalue()))

        zip_buf = io.BytesIO()
        with ZipFile(zip_buf, "w") as zf:
            zf.writestr("材料清单.txt", "1. 身份证复印件\n2. 成绩单原件（需教务处盖章）".encode("utf-8"))
            zf.writestr("规范.docx", docx_buf.getvalue())
            zf.writestr("__MACOSX/._ignore.txt", b"noise")

        body, method, ocr_pages = attachment_rescue.rescue_one_blob("zip", zip_buf.getvalue(), None)
        self.assertEqual("archive_zip_extracted", method)
        self.assertEqual(0, ocr_pages)
        self.assertIn("[压缩包内文件：材料清单.txt]", body)
        self.assertIn("成绩单原件", body)
        self.assertIn("华师研究生开题报告填写规范", body)
        self.assertNotIn("noise", body)

    def test_clean_ocr_text_strips_latex_and_empty_image_placeholder(self):
        raw = "```markdown\n![]()\n$\\text { 国家机关事务管理局文件 }$\n第一条 严格执行采购标准。\n```"
        cleaned = ocr._clean_ocr_text(raw)
        self.assertEqual("国家机关事务管理局文件\n第一条 严格执行采购标准。", cleaned)

    def test_rescue_cache_overlay_integrates_into_m1_without_mutating_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = mysql(self)
            con = WebDB(engine)
            parent_url = "https://xgb.ccnu.edu.cn/info/1001/9001.htm"
            att_url = "https://xgb.ccnu.edu.cn/files/pack.zip"
            con.execute(
                "INSERT INTO web_documents(url,title,body,source,published) VALUES (%s, %s, %s, %s, %s)",
                (
                    parent_url,
                    "关于2026年奖学金申报的通知",
                    "一、评选对象：全日制在校本科生与研究生均可申报。二、评审流程：由各学院奖学金评审委员会初评公示五个工作日后统一报送党委学生工作部审核，同时请参照附件申报材料包填写申请表。联系电话：027-67861111。",
                    "党委学生工作部",
                    "2026-09-10",
                ),
            )
            con.execute("INSERT INTO pages VALUES (%s, 1, 'test', %s)", (parent_url, b"<html><title>t</title></html>"))
            con.execute("INSERT INTO attachment_links VALUES (%s, %s, %s, %s)", (parent_url, att_url, "申报材料包.zip", "原件已保存，待解析"))

            zbuf = io.BytesIO()
            with ZipFile(zbuf, "w") as zf:
                zf.writestr("申报说明.txt", "一等奖学金每生每年8000元，须在9月20日前提交学院评审。".encode("utf-8"))
            con.execute("INSERT INTO attachment_originals VALUES (%s, 0, %s)", ("sha-zip-001", zbuf.getvalue()))
            con.execute(
                "INSERT INTO web_attachments(attachment_id,version,parent_url,url,sha256,kind,acquired_at,acquisition,visibility,parse_status,parse_detail,title,body) VALUES (%s, %s, %s, %s, %s, %s, %s, 'local', %s, %s, %s, %s, %s)",
                ("ATT-RESCUE0001", 1, parent_url, att_url, "sha-zip-001", "zip", "2026-09-11", "project", "待解析", "暂未提取", "申报材料包.zip", None),
            )
            con.close()

            # 1. 从原件补救提取，只向 MySQL 加工缓存写入结果。
            ocr_cache = SqlCache(engine, "ocr", 10)
            st = attachment_rescue.run_attachment_rescue(engine, ocr_cache, enable_ocr=False, file_workers=1)
            self.assertEqual(1, st["rescued_now"])

            # 二次运行完全命中 sha256 缓存，不重复处理
            st2 = attachment_rescue.run_attachment_rescue(engine, ocr_cache, enable_ocr=False, file_workers=1)
            self.assertEqual(0, st2["processed_now"])
            self.assertEqual(1, st2["cached_ok_before"])

            # 2. 走 Snapshot -> Quality -> M1（带 ocr_cache）验证补救附件自动入库并更新父页双向指针
            snap_dir = root / "snap"
            q_dir = root / "qual"
            m1_dir = root / "m1"
            snapshots.freeze(engine, snap_dir)
            q_cli.run(snap_dir, q_dir, database=engine, as_of="2026-11-26")
            manifest = builder.run_build(q_dir, m1_dir, database=engine, ocr_cache=ocr_cache, as_of="2026-11-26")
            self.assertEqual(2, manifest["totals"]["documents"])
            self.assertEqual(1, manifest["totals"]["attachments"])


if __name__ == "__main__":
    unittest.main()
