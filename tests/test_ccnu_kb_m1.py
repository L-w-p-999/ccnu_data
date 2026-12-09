"""验证华师知识库 M1 数据层：深度清洗、坏标题/错日期恢复、分页合并、四池分流、附件抢救、上下文切块与回放一致性。"""

import gzip
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import ccnu_build_kb_m1 as m1_cli
import ccnu_quality_filter as q_cli
from ccnu_kb import chunker, classifier, cleaner
from ccnu_topics import snapshot as snapshots


def _doc(url, title, body, *, source="党委学生工作部", published="2026-11-20"):
    return {"url": url, "title": title, "body": body, "source": source, "published": published}


def _create_mini_sqlite(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE pages (url TEXT PRIMARY KEY, html BLOB);
        CREATE TABLE attachment_links (parent_url TEXT, url TEXT, name TEXT, status TEXT);
        CREATE TABLE current_attachments (
            attachment_id TEXT, version INTEGER, parent_url TEXT, url TEXT,
            sha256 TEXT, kind TEXT, acquired_at TEXT, acquisition TEXT,
            visibility TEXT, parse_status TEXT, parse_detail TEXT, title TEXT, body TEXT
        );
        CREATE TABLE pdf_documents (
            url TEXT, parent_url TEXT, title TEXT, published TEXT,
            body TEXT, source TEXT, sha256 TEXT, original BLOB
        );
        CREATE TABLE host_pauses (host TEXT, url TEXT, status TEXT, retry_after TEXT);
    """)
    con.execute(
        "INSERT INTO pages VALUES (?, ?)",
        (
            "https://jjh.ccnu.edu.cn/article/21/preview",
            "<html><title>华中师范大学教育发展基金会</title><body><h1>华中师范大学教育发展基金会章程</h1><span>发布时间：2022-06-14</span></body></html>".encode("utf-8"),
        ),
    )
    con.execute(
        "INSERT INTO pages VALUES (?, ?)",
        (
            "https://kjc.ccnu.edu.cn/info/1008/1644.htm",
            "<html><body><h2>省科技厅关于组织申报2021年度省重点研发计划项目的通知</h2><div>发布日期：2021-05-06</div></body></html>".encode("utf-8"),
        ),
    )
    # 附件承载壳父页对应的可读附件（即使父网页被初筛过滤，附件必须抢救入库！）
    con.execute(
        "INSERT INTO attachment_links VALUES (?, ?, ?, ?)",
        (
            "https://cwc.ccnu.edu.cn/info/1049/6023.htm",
            "https://cwc.ccnu.edu.cn/files/fee2026.pdf",
            "华中师范大学2026学年收费目录清单.pdf",
            "已下载",
        ),
    )
    con.execute(
        "INSERT INTO current_attachments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ATT-FEE2026", 1,
            "https://cwc.ccnu.edu.cn/info/1049/6023.htm",
            "https://cwc.ccnu.edu.cn/files/fee2026.pdf",
            "abc123", "pdf", "2026-11-24", "browser", "project", "可读", "",
            "华中师范大学2026学年收费目录清单.pdf",
            "[第 1 页]\n华中师范大学本科生学费标准：文科4500元/年，理科5850元/年，艺术类10350元/年。\n住宿费：四人间1320元/年。",
        ),
    )
    # 正常通知的关联 Excel 附件（验证双向指针）
    con.execute(
        "INSERT INTO attachment_links VALUES (?, ?, ?, ?)",
        (
            "https://zizhu.ccnu.edu.cn/info/1071/7196.htm",
            "https://zizhu.ccnu.edu.cn/files/list.xlsx",
            "附件1：材料清单.xlsx",
            "已下载",
        ),
    )
    con.execute(
        "INSERT INTO current_attachments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ATT-ZIZHU1", 1,
            "https://zizhu.ccnu.edu.cn/info/1071/7196.htm",
            "https://zizhu.ccnu.edu.cn/files/list.xlsx",
            "def456", "xlsx", "2026-11-24", "browser", "project", "可读", "",
            "附件1：材料清单.xlsx",
            "[工作表 材料清单]\nA1 序号 | B1 材料名称 | C1 备注\nA2 1 | B2 生源地证明 | C2 需加盖公章",
        ),
    )
    con.execute(
        "INSERT INTO host_pauses VALUES (?, ?, ?, ?)",
        ("jwc.ccnu.edu.cn", "https://jwc.ccnu.edu.cn/download.jsp", "验证码", ""),
    )
    con.commit()
    con.close()


class M1DataLayerTests(unittest.TestCase):
    def test_deep_clean_and_metadata_repair(self):
        # 清理窗体标记、MSO 标签、hex 邮箱与零宽字符
        raw_body = (
            "窗体顶端\n"
            "第一章 总则\u200b\n"
            "地点：5301<span mso-hansi-font-family: \"\" style=\"color: black;\">学术报告厅</span>\n"
            "邮箱：" + "a1b2c3d4" * 8 + "\n"
            "窗体底端"
        )
        cleaned, meta = cleaner.deep_clean_body("测试办法", raw_body, "测试处", "https://faculty.ccnu.edu.cn/demo/index.htm")
        self.assertNotIn("窗体顶端", cleaned)
        self.assertNotIn("<span", cleaned)
        self.assertNotIn("a1b2c3d4a1b2c3d4", cleaned)
        self.assertIn("5301学术报告厅", cleaned)
        self.assertTrue(meta["removed_html_mso"])
        self.assertTrue(meta["removed_hex"])

        # 修复泛化标题（HTML h1 优先；无 HTML 时回退正文首行）与异常末尾连字符
        t1, s1, n1 = cleaner.repair_title(
            "华中师范大学教育发展基金会",
            "第一章 总则\n第一条 本单位名称...",
            "教育发展基金会",
            "https://jjh.ccnu.edu.cn/article/21/preview",
            {"html_heading": "华中师范大学教育发展基金会章程"},
        )
        self.assertEqual("华中师范大学教育发展基金会章程", t1)
        self.assertEqual("html_heading", s1)
        self.assertFalse(n1)

        t2, s2, _ = cleaner.repair_title("医院招聘公示-", "正文内容", "校医院", "https://hosp.ccnu.edu.cn/info/1/2.htm")
        self.assertEqual("医院招聘公示", t2)
        self.assertEqual("stripped_trailing_dash", s2)

        # 修复 kjc 错位日期 2026-09-01
        d1, ds1 = cleaner.repair_date(
            "2026-09-01", "正文", "https://kjc.ccnu.edu.cn/info/1008/1644.htm",
            "kjc.ccnu.edu.cn", as_of="2026-11-25", html_info={"html_date": "2021-05-06"},
        )
        self.assertEqual("2021-05-06", d1)
        self.assertEqual("html_meta", ds1)

    def test_pagination_merge_and_contextual_chunking(self):
        recs = [
            {"url": "https://bio.ccnu.edu.cn/info/1051/1874.htm", "body_clean": "第一页内容。", "cleaned_chars": 5},
            {"url": "https://bio.ccnu.edu.cn/info/1051/1874_2.htm", "body_clean": "第三页内容。", "cleaned_chars": 5},
            {"url": "https://bio.ccnu.edu.cn/info/1051/1874_1.htm", "body_clean": "第二页内容。", "cleaned_chars": 5},
        ]
        merged, absorbed = cleaner.merge_paginated_records(recs)
        self.assertEqual(1, len(merged))
        self.assertEqual("第一页内容。\n\n第二页内容。\n\n第三页内容。", merged[0]["body_clean"])
        self.assertEqual(2, len(absorbed))

        # 验证章节切块与上下文头注入
        long_doc = {
            "doc_id": "DOC-TEST0001",
            "url": "https://xgb.ccnu.edu.cn/info/1057/2842.htm",
            "host": "xgb.ccnu.edu.cn",
            "source": "党委学生工作部",
            "title_raw": "华中师范大学本科学生学籍管理细则",
            "title_clean": "华中师范大学本科学生学籍管理细则",
            "title_normalized": "华中师范大学本科学生学籍管理细则",
            "published_date": "2022-06-16",
            "doc_type": "policy",
            "knowledge_pool": "core",
            "authority_tier": 1,
            "temporal_type": "evergreen",
            "is_latest_in_series": True,
            "visibility": "public",
            "parent_doc_id": "",
            "body_clean": (
                "第一章 入学与注册\n" + ("第一条 按国家招生规定录取的新生应按期报到注册。" * 18) + "\n\n"
                "第四章 休学与复学\n" + ("第二十一条 学生因病或其他特殊原因可以申请休学，休学一般以一学年为期，复学前须提交相关证明材料。" * 10)
            ),
        }
        chunks = list(chunker.chunk_document(long_doc, target_chars=350, max_chars=500))
        self.assertGreaterEqual(len(chunks), 2)
        self.assertTrue(any("章节：第四章 休学与复学" in c["embed_text"] and "休学" in c["text"] for c in chunks))
        for c in chunks:
            self.assertIn("来源：党委学生工作部", c["embed_text"])
            self.assertIn("类型：制度办法", c["embed_text"])
            self.assertLess(c["char_start"], c["char_end"])

        # 超长 Markdown 表格单行也必须被硬切控长，不能产出数万字巨块
        giant_table = dict(long_doc)
        giant_table["body_clean"] = "| 列1 | 列2 |\n| --- | --- |\n| 行1 | " + ("数据" * 900) + " |\n| 行2 | 结束 |"
        t_chunks = list(chunker.chunk_document(giant_table, target_chars=350, max_chars=500))
        self.assertGreaterEqual(len(t_chunks), 3)
        self.assertTrue(all(len(c["text"]) <= 650 for c in t_chunks))

    def test_end_to_end_m1_build_pooling_attachment_rescue_and_replay(self):
        rows = [
            # 1. 泛化标题 + 缺失日期的长期章程 -> HTML 恢复标题与日期，进 core
            _doc("https://jjh.ccnu.edu.cn/article/21/preview", "华中师范大学教育发展基金会",
                 "第一章 总则\n第一条 本单位的名称是华中师范大学教育发展基金会。本基金会属于非公募基金会，从事公益性慈善活动。",
                 source="教育发展基金会", published=""),
            # 2. kjc 错位日期 2026-09-01 的旧通知 -> HTML 恢复 2021-05-06，归入 news_archive
            _doc("https://kjc.ccnu.edu.cn/info/1008/1644.htm", "省科技厅关于组织申报2021年度省重点研发计划项目的通知",
                 "校内各相关单位：根据省科技厅要求，现组织申报2021年度省重点研发计划项目，请按时提交材料。",
                 source="科技处", published="2026-09-01"),
            # 3. 资助中心 2026 奖学金通知（带 Excel 附件）-> 进 core，且双向关联附件
            _doc("https://zizhu.ccnu.edu.cn/info/1071/7196.htm", "关于开展2026年研究生奖学金评审工作的通知-学生资助中心",
                 "各培养单位：现启动2026年研究生奖学金评审工作，申请条件见正文，提交材料详见附件1。同时参考 https://xgb.ccnu.edu.cn/info/1057/2842.htm",
                 source="学生资助中心", published="2026-09-15"),
            # 4. 资助中心 2022 同系列旧通知 -> 版本链标记非最新，自动下沉 news_archive
            _doc("https://zizhu.ccnu.edu.cn/info/1071/4000.htm", "关于开展2022年研究生奖学金评审工作的通知-学生资助中心",
                 "各培养单位：现启动2022年研究生奖学金评审工作，请各位同学在截止时间前完成系统填报和纸质材料提交。",
                 source="学生资助中心", published="2022-09-15"),
            # 5. 学籍管理细则（被上文引用）-> 进 core，且被 outbound_doc_ids 指向
            _doc("https://xgb.ccnu.edu.cn/info/1057/2842.htm", "华中师范大学全日制普通本科学生学籍管理细则",
                 "第一章 总则\n第一条 为维护学校正常的教育教学秩序，保障学生合法权益，依据教育部规定制定本细则。\n第四章 休学与复学\n第二十一条 学生可申请休学。",
                 source="党委学生工作部", published="2022-06-16"),
            # 6. 学院喜报新闻 -> 进 news_archive（不得混入 core）
            _doc("https://chem.ccnu.edu.cn/info/1107/30611.htm", "【喜报】祝贺我院本科生在2025年度荣获多项奖学金！",
                 "近日，我校2025年度奖学金评审结果揭晓，我院多名本科生荣获国家奖学金和国家励志奖学金，特此祝贺！",
                 source="化学学院", published="2026-01-20"),
            # 7. 个人名单公示 -> 进 publicity 隔离池
            _doc("https://econ.ccnu.edu.cn/info/1041/19261.htm", "经管院2025年本科生转专业拟录取学生名单公示",
                 "经考核，现将经济与工商管理学院2025年本科生转专业拟录取学生名单予以公示，公示期五个工作日。",
                 source="经济与工商管理学院", published="2025-12-20"),
            # 8. 附件承载壳（初筛应被过滤，但其关联 PDF 附件 ATT-FEE2026 必须在 M1 被抢救进 core！）
            _doc("https://cwc.ccnu.edu.cn/info/1049/6023.htm", "华中师范大学2026学年收费目录清单",
                 "如果您无法在线浏览此 PDF 文件，则可以 下载免费小巧的 福昕(Foxit) PDF 阅读器,安装后即可在线浏览",
                 source="财务处", published="2026-08-20"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap_dir = root / "snap"
            snap_dir.mkdir()
            gz = snap_dir / "documents.jsonl.gz"
            with gz.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as packed:
                for row in sorted(rows, key=lambda r: r["url"]):
                    packed.write((json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"))
            snapshots.write_json(snap_dir / "snapshot.json", {
                "schema_version": 1, "document_count": len(rows), "documents_sha256": snapshots.sha256_file(gz),
            })

            db_path = root / "mini.sqlite3"
            _create_mini_sqlite(db_path)

            q_dir = root / "quality"
            q_cli.run(snap_dir, q_dir, db_path=db_path, as_of="2026-11-25")

            m1_dir = root / "m1"
            self.assertEqual(0, m1_cli.main(["--quality-dir", str(q_dir), "--db", str(db_path), "--out", str(m1_dir)]))

            # 验证输出文档集合
            docs_by_url = {}
            docs_by_id = {}
            with gzip.open(m1_dir / "documents.jsonl.gz", "rt", encoding="utf-8") as f:
                for line in f:
                    d = json.loads(line)
                    docs_by_url[d["url"]] = d
                    docs_by_id[d["doc_id"]] = d

            # 7 篇正文网页、1 篇只用于回溯的父页，以及 2 份可读附件。
            self.assertEqual(10, len(docs_by_id))
            self.assertEqual("华中师范大学教育发展基金会章程", docs_by_url["https://jjh.ccnu.edu.cn/article/21/preview"]["title_clean"])
            self.assertEqual("2022-06-14", docs_by_url["https://jjh.ccnu.edu.cn/article/21/preview"]["published_date"])
            self.assertEqual("core", docs_by_url["https://jjh.ccnu.edu.cn/article/21/preview"]["knowledge_pool"])

            # 验证版本链：2026 奖学金通知在 core（最新），2022 在 news_archive（非最新）
            n2026 = docs_by_url["https://zizhu.ccnu.edu.cn/info/1071/7196.htm"]
            n2022 = docs_by_url["https://zizhu.ccnu.edu.cn/info/1071/4000.htm"]
            self.assertTrue(n2026["series_id"])
            self.assertEqual(n2026["series_id"], n2022["series_id"])
            self.assertTrue(n2026["is_latest_in_series"])
            self.assertFalse(n2022["is_latest_in_series"])
            self.assertEqual("core", n2026["knowledge_pool"])
            self.assertEqual("news_archive", n2022["knowledge_pool"])
            # 跨页引用图谱：zizhu 通知指向 xgb 学籍细则
            self.assertIn(docs_by_url["https://xgb.ccnu.edu.cn/info/1057/2842.htm"]["doc_id"], n2026["outbound_doc_ids"])
            # 附件双向关联 + 附件承载壳抢救
            self.assertEqual(1, len(n2026["attachments"]))
            self.assertEqual("ATT-ZIZHU1", n2026["attachments"][0]["attachment_doc_id"])
            self.assertEqual(n2026["doc_id"], docs_by_id["ATT-ZIZHU1"]["parent_doc_id"])
            self.assertIn("ATT-FEE2026", docs_by_id)
            self.assertEqual("core", docs_by_id["ATT-FEE2026"]["knowledge_pool"])
            fee_attachment = docs_by_id["ATT-FEE2026"]
            fee_parent = docs_by_url[fee_attachment["parent_url"]]
            self.assertEqual(fee_parent["doc_id"], fee_attachment["parent_doc_id"])
            self.assertEqual("ATT-FEE2026", fee_parent["attachments"][0]["attachment_doc_id"])
            self.assertFalse(fee_parent["retrieval_enabled"])
            with gzip.open(m1_dir / "chunks.jsonl.gz", "rt", encoding="utf-8") as f:
                chunks = list(map(json.loads, f))
            self.assertFalse(any(ch["doc_id"] == fee_parent["doc_id"] for ch in chunks))
            self.assertTrue(any(ch["doc_id"] == "ATT-FEE2026" and ch["parent_doc_id"] == fee_parent["doc_id"] for ch in chunks))
            # 喜报与过期 kjc 旧通知进 news_archive，公示进 publicity
            self.assertEqual("news_archive", docs_by_url["https://chem.ccnu.edu.cn/info/1107/30611.htm"]["knowledge_pool"])
            self.assertEqual("news_archive", docs_by_url["https://kjc.ccnu.edu.cn/info/1008/1644.htm"]["knowledge_pool"])
            self.assertEqual("publicity", docs_by_url["https://econ.ccnu.edu.cn/info/1041/19261.htm"]["knowledge_pool"])

            # 验证全局目录与回放 SHA-256 完全一致
            gaps = json.loads((m1_dir / "kb_catalog/coverage_gaps.json").read_text(encoding="utf-8"))
            self.assertEqual("jwc.ccnu.edu.cn", gaps["paused_hosts"][0]["host"])

            m1_replay = root / "m1-replay"
            self.assertEqual(0, m1_cli.main(["--replay", str(m1_dir), "--out", str(m1_replay)]))


if __name__ == "__main__":
    unittest.main()
