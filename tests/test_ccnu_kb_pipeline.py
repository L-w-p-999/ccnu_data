"""端到端验证全流程自动化流水线：快照冻结 -> 质量初筛 -> M1 -> 共享缓存增量 M2 -> M3 验收与黄金评测集。"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from ccnu_kb import enrich_m2, eval_m3, pipeline


class PipelineCliTests(unittest.TestCase):
    def test_help_is_valid_and_displays_percentage_threshold(self):
        import subprocess
        cli = Path(__file__).resolve().parents[1] / "tools/ccnu_kb_pipeline.py"
        result = subprocess.run([sys.executable, str(cli), "verify", "--help"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("覆盖率告警阈值（%）", result.stdout)


def _create_mini_sqlite(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE pages (url TEXT PRIMARY KEY, html BLOB);
        CREATE TABLE documents (
            url TEXT PRIMARY KEY,
            title TEXT,
            body TEXT,
            source TEXT,
            published TEXT
        );
        CREATE TABLE attachment_links (
            parent_url TEXT,
            url TEXT,
            name TEXT,
            status TEXT
        );
        CREATE TABLE current_attachments (
            attachment_id TEXT,
            version INTEGER,
            parent_url TEXT,
            url TEXT,
            sha256 TEXT,
            kind TEXT,
            acquired_at TEXT,
            visibility TEXT,
            parse_status TEXT,
            parse_detail TEXT,
            title TEXT,
            body TEXT
        );
        CREATE TABLE pdf_documents (
            url TEXT,
            parent_url TEXT,
            title TEXT,
            published TEXT,
            body TEXT,
            source TEXT,
            sha256 TEXT
        );
        CREATE TABLE host_pauses (
            host TEXT PRIMARY KEY,
            url TEXT,
            status TEXT,
            retry_after TEXT
        );
        """
    )
    pages_docs = [
        (
            "https://xgb.ccnu.edu.cn/info/1001/2001.htm",
            "华中师范大学本科生学籍管理办法（2025年修订）",
            "第一章 总则 第一条 为规范华中师范大学本科生学籍管理，特制定本办法。学生休学需提交书面申请，经所在学院审核报本科生院审批，咨询电话027-67861111。",
            "党委学生工作部",
            "2025-09-01",
        ),
        (
            "https://xgb.ccnu.edu.cn/info/1001/1900.htm",
            "华中师范大学本科生学籍管理办法（2022年修订）",
            "第一章 总则 第一条 为规范华中师范大学本科生学籍管理，特制定本旧版办法。学生休学需提交纸质申请表，经学院审批备案。",
            "党委学生工作部",
            "2022-09-01",
        ),
        (
            "https://nisc.ccnu.edu.cn/info/1002/3001.htm",
            "校园网统一身份认证使用指南",
            "师生可通过校园网统一身份认证账号登录无线网络与校内办事大厅，网络报修请拨打服务热线027-67865326或前往信息办大厅办理。",
            "信息化办公室",
            "2025-10-10",
        ),
        (
            "https://cs.ccnu.edu.cn/info/1003/4001.htm",
            "2025年计算机学院博士研究生拟录取名单公示",
            "现将计算机学院2025年博士研究生拟录取名单予以公示：张三 89.5分、李四 88.2分，公示期十个工作日，如有异议请联系学院办公室。",
            "计算机学院",
            "2025-05-20",
        ),
        (
            "https://cs.ccnu.edu.cn/info/1004/5001.htm",
            "桂子山人工智能前沿学术讲座通知",
            "主讲人：王教授，时间：2025年11月12日下午3点，地点：南湖综合楼报告厅，围绕大模型知识检索与推理展开学术报告，欢迎全校师生参加。",
            "计算机学院",
            "2025-11-01",
        ),
        (
            "https://news.ccnu.edu.cn/info/1005/6001.htm",
            "我校召开2025年秋季校园文化节开幕式",
            "华大讯 近日华中师范大学2025年秋季校园文化节在佑铭体育馆盛大开幕，来自各学院的师生代表齐聚一堂共享文化盛宴，展现桂子山青春风采。",
            "党委宣传部",
            "2025-10-18",
        ),
    ]
    for url, title, body, src, pub in pages_docs:
        conn.execute("INSERT INTO documents VALUES (?, ?, ?, ?, ?)", (url, title, body, src, pub))
        conn.execute("INSERT INTO pages VALUES (?, ?)", (url, f"<html><title>{title}</title><body>{body}</body></html>".encode("utf-8")))

    conn.execute(
        "INSERT INTO attachment_links VALUES (?, ?, ?, ?)",
        (
            "https://xgb.ccnu.edu.cn/info/1001/2001.htm",
            "https://xgb.ccnu.edu.cn/files/xiuxue_form.docx",
            "附件1：本科生休学审批材料清单.docx",
            "原件已保存，可读",
        ),
    )
    conn.execute(
        "INSERT INTO current_attachments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ATT-TEST0001",
            1,
            "https://xgb.ccnu.edu.cn/info/1001/2001.htm",
            "https://xgb.ccnu.edu.cn/files/xiuxue_form.docx",
            "abc123sha256",
            "docx",
            "2025-09-02",
            "project",
            "可读",
            "docx_ok",
            "附件1：本科生休学审批材料清单.docx",
            "办理休学需提交三甲医院诊断证明原件、家长知情同意书以及辅导员签字意见表，并于开学两周内送交行政楼一楼学生事务大厅审核留档。",
        ),
    )
    conn.execute("INSERT INTO host_pauses VALUES (?, ?, ?, ?)", ("jwc.ccnu.edu.cn", "https://jwc.ccnu.edu.cn/", "验证码", ""))
    conn.commit()
    conn.close()


class _FakeCloudClient:
    model = "qwen-flash"

    def __init__(self) -> None:
        self.calls = 0

    def chat_json(self, messages, *, retries=2):
        self.calls += 1
        user_txt = messages[1]["content"]
        if "休学审批材料清单" in user_txt:
            return {
                "title_normalized": "华中师范大学本科生休学审批材料清单",
                "summary": "列出本科生办理休学所需提交的三甲医院诊断证明原件、家长知情同意书及辅导员签字意见表，并要求开学两周内交至行政楼一楼大厅审核。",
                "doc_type_refined": "guide",
                "audience": ["本科生"],
                "topic_tags": ["学籍管理", "休学审批", "材料清单"],
                "key_facts": ["需提交三甲医院诊断证明原件与家长知情同意书"],
            }, {"elapsed_s": 0.2, "prompt_eval_count": 300, "eval_count": 120}
        if "拟录取名单" in user_txt:
            return {
                "title_normalized": "计算机学院2025年博士研究生拟录取名单公示",
                "summary": "公示计算机学院2025年博士研究生拟录取名单及成绩，包含张三、李四等考生信息，公示期为十个工作日。",
                "doc_type_refined": "publicity",
                "audience": ["研究生"],
                "topic_tags": ["博士招生", "拟录取名单", "成绩公示"],
                "key_facts": ["公示期为十个工作日"],
            }, {"elapsed_s": 0.2, "prompt_eval_count": 260, "eval_count": 90}
        if "学术讲座" in user_txt:
            return {
                "title_normalized": "计算机学院桂子山人工智能前沿学术讲座通知",
                "summary": "通知王教授于2025年11月12日下午3点在南湖综合楼报告厅作大模型知识检索与推理学术报告，面向全校师生开放。",
                "doc_type_refined": "seminar",
                "audience": ["全校通用"],
                "topic_tags": ["学术讲座", "人工智能", "大模型"],
                "key_facts": ["讲座时间：2025年11月12日下午3点，地点：南湖综合楼报告厅"],
            }, {"elapsed_s": 0.2, "prompt_eval_count": 250, "eval_count": 95}
        if "校园文化节" in user_txt:
            return {
                "title_normalized": "华中师范大学2025年秋季校园文化节开幕",
                "summary": "报道华中师范大学2025年秋季校园文化节在佑铭体育馆开幕，各学院师生代表参与文化展演活动。",
                "doc_type_refined": "news",
                "audience": ["全校通用"],
                "topic_tags": ["校园文化", "文化节"],
                "key_facts": ["开幕地点：佑铭体育馆"],
            }, {"elapsed_s": 0.2, "prompt_eval_count": 240, "eval_count": 85}
        if "校园网" in user_txt:
            return {
                "title_normalized": "华中师范大学校园网统一身份认证使用与报修指南",
                "summary": "说明师生使用统一身份认证账号登录校园无线网和办事大厅的方法，遇到网络故障可拨打信息办热线027-67865326报修。",
                "doc_type_refined": "guide",
                "audience": ["全校通用"],
                "topic_tags": ["校园网", "统一身份认证", "网络报修"],
                "key_facts": ["报修电话：027-67865326"],
            }, {"elapsed_s": 0.2, "prompt_eval_count": 250, "eval_count": 95}
        return {
            "title_normalized": "华中师范大学本科生学籍管理办法",
            "summary": "规范华中师范大学本科生学籍管理与休学审批流程，明确书面申请须经学院审核并报本科生院审批。",
            "doc_type_refined": "policy",
            "audience": ["本科生"],
            "topic_tags": ["学籍管理", "休学申请"],
            "key_facts": ["休学需经学院审核报本科生院审批"],
        }, {"elapsed_s": 0.2, "prompt_eval_count": 280, "eval_count": 95}


class AutomatedPipelineTests(unittest.TestCase):
    def test_end_to_end_pipeline_resume_cache_m3_verify_and_eval_score(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "pilot.sqlite3"
            _create_mini_sqlite(db_path)

            reg_path = root / "registry.json"
            reg_path.write_text(
                json.dumps(
                    {
                        "items": [
                            {"host": "xgb.ccnu.edu.cn", "name": "党委学生工作部", "category": "职能部门"},
                            {"host": "nisc.ccnu.edu.cn", "name": "信息化办公室", "category": "职能部门"},
                            {"host": "cs.ccnu.edu.cn", "name": "计算机学院", "category": "教学科研单位"},
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            fake_client = _FakeCloudClient()
            orig_resolver = pipeline._resolve_cloud_client
            pipeline._resolve_cloud_client = lambda cfg, provider: fake_client
            try:
                cfg = pipeline.PipelineConfig(
                    db_path=db_path,
                    registry_path=reg_path,
                    releases_root=root / "releases",
                    latest_pointer=root / "LATEST.json",
                    shared_cache_path=root / "cache" / "enrichments.jsonl",
                    seed_caches=[],
                    reports_mirror_dir=root / "reports",
                    as_of="2026-11-26",
                    m2_backend="auto",
                    m2_model="qwen-flash",
                    m2_batch_threshold=100,
                    m2_realtime_workers=2,
                    eval_target_cases=18,
                    min_m2_coverage_pct=100.0,
                )

                # 首次运行：完整跑通 Snapshot -> Quality -> M1 -> M2 -> M3 并原子更新 LATEST.json
                state1 = pipeline.run_pipeline(cfg, run_id="test-v1")
                self.assertTrue(state1["stages"]["m3"]["done"])
                self.assertEqual(7, fake_client.calls)

                latest = json.loads((root / "LATEST.json").read_text(encoding="utf-8"))
                self.assertEqual("test-v1", latest["run_id"])
                self.assertEqual(7, latest["documents_count"])
                self.assertEqual(100.0, latest["m2_coverage_pct"])
                self.assertTrue(latest["verified_ok"])

                delivery_dir = Path(latest["delivery_dir"])
                self.assertTrue((delivery_dir / "DATA_LAYER_HANDOFF.md").exists())
                self.assertTrue((delivery_dir / "pipeline_audit_report.md").exists())
                self.assertTrue((delivery_dir / "eval" / "golden_benchmark.jsonl").exists())
                self.assertTrue((root / "reports" / "ccnu-kb-release-test-v1.md").exists())

                # 独立验收校验
                vrep = eval_m3.verify_delivery(delivery_dir, min_m2_coverage_pct=100.0, strict=True)
                self.assertTrue(vrep["ok"])
                self.assertEqual(7, vrep["enriched_docs"])

                # 黄金评测集离线打分验证
                bench_path = delivery_dir / "eval" / "golden_benchmark.jsonl"
                cases = [json.loads(l) for l in bench_path.read_text(encoding="utf-8").splitlines() if l.strip()]
                self.assertGreaterEqual(len(cases), 6)
                preds_path = root / "preds.jsonl"
                with preds_path.open("w", encoding="utf-8") as pf:
                    for c in cases:
                        pf.write(
                            json.dumps(
                                {
                                    "case_id": c["case_id"],
                                    "retrieved_doc_ids": c.get("expected_doc_ids", []),
                                    "disclosed_gap": c["category"] == "coverage_gap_honest_abstention",
                                },
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                score = eval_m3.evaluate_predictions(bench_path, preds_path, k=5)
                self.assertEqual(1.0, score["recall_at_k"])
                self.assertEqual(1.0, score["isolation_zero_leak_rate"])
                self.assertEqual(1.0, score["gap_abstention_rate"])

                # 二次发布（新 run_id）应 100% 命中共享缓存，LLM 零新增调用！
                state2 = pipeline.run_pipeline(cfg, run_id="test-v2")
                self.assertEqual(7, fake_client.calls)
                self.assertEqual("cached", state2["stages"]["m2"]["detail"]["effective_backend"])

                # 断点续跑已完成目录也应零重复调用
                state3 = pipeline.run_pipeline(cfg, resume_dir=root / "releases" / "test-v2")
                self.assertEqual(7, fake_client.calls)
                self.assertTrue(state3["stages"]["m3"]["done"])
            finally:
                pipeline._resolve_cloud_client = orig_resolver

    def test_seed_shared_cache_merges_without_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seed1 = root / "seed1.jsonl"
            target = root / "shared" / "enrichments.jsonl"
            rec = {
                "doc_id": "DOC-1",
                "content_hash": "hash1",
                "title_normalized": "测试标题",
                "summary": "测试简介内容，确保满足基本格式要求。",
                "doc_type_refined": "notice",
                "audience": ["全校通用"],
                "topic_tags": ["测试"],
                "key_facts": [],
                "error": "",
            }
            seed1.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
            st1 = enrich_m2.seed_shared_cache(target, [seed1])
            self.assertEqual(1, st1["newly_merged"])
            st2 = enrich_m2.seed_shared_cache(target, [seed1])
            self.assertEqual(0, st2["newly_merged"])
            self.assertEqual(1, st2["total_cached_keys"])

    def test_dotenv_loading_and_dashscope_key_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_bytes(
                (
                    "# 注释行\n"
                    "export DASHSCOPE_API_KEY=sk-from-dotenv # 行内注释\n"
                    "QUOTED_DOUBLE=\"val\\twith#hash\"\n"
                    "QUOTED_SINGLE='single#val'\n"
                    "EMPTY_VAL=\n"
                ).encode("utf-8-sig")
            )

            # 1) 空环境变量不应阻断 .env 加载；非空终端环境变量必须优先于 .env
            with mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "", "QUOTED_SINGLE": "from-shell"}, clear=True):
                loaded = pipeline.load_dotenv_if_present(env_file)
                self.assertIn("DASHSCOPE_API_KEY", loaded)
                self.assertIn("QUOTED_DOUBLE", loaded)
                self.assertNotIn("QUOTED_SINGLE", loaded)
                self.assertNotIn("EMPTY_VAL", loaded)
                self.assertEqual("sk-from-dotenv", os.environ["DASHSCOPE_API_KEY"])
                self.assertEqual("val\twith#hash", os.environ["QUOTED_DOUBLE"])
                self.assertEqual("from-shell", os.environ["QUOTED_SINGLE"])

                # 2) _resolve_dashscope_key 优先使用环境变量/.env，而非 cfg.dashscope_api_key
                cfg = pipeline.PipelineConfig(dashscope_api_key="sk-from-cfg")
                key, src = pipeline._resolve_dashscope_key(cfg)
                self.assertEqual("sk-from-dotenv", key)
                self.assertEqual("env:DASHSCOPE_API_KEY", src)

                # 3) _resolve_cloud_client(dashscope) 直接从环境变量解析
                client = pipeline._resolve_cloud_client(cfg, "dashscope")
                self.assertEqual("sk-from-dotenv", client._api_key)

            # 4) 环境变量为空时允许回退到 cfg.dashscope_api_key；均为空时返回 missing
            with mock.patch.dict(os.environ, {}, clear=True):
                key, src = pipeline._resolve_dashscope_key(pipeline.PipelineConfig(dashscope_api_key="sk-cfg-only"))
                self.assertEqual("sk-cfg-only", key)
                self.assertEqual("config:dashscope_api_key", src)

                key_miss, src_miss = pipeline._resolve_dashscope_key(pipeline.PipelineConfig())
                self.assertEqual("", key_miss)
                self.assertEqual("missing", src_miss)

                # 5) 切换 deepseek 时不会误用默认的 DASHSCOPE_API_KEY 环境变量名
                with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-ds-test"}, clear=True):
                    ds_client = pipeline._resolve_cloud_client(pipeline.PipelineConfig(), "deepseek")
                    self.assertEqual("sk-ds-test", ds_client._api_key)


if __name__ == "__main__":
    unittest.main()
