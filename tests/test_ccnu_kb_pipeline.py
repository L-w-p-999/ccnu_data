"""端到端验证全流程自动化流水线：快照冻结 -> 质量初筛 -> M1 -> 共享缓存增量 M2 -> M3 验收与黄金评测集。"""

from __future__ import annotations

from mysql_case import mysql
from ccnu_app.storage.web import WebDB
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ccnu_app.processing import bailian
from ccnu_app.evaluation import scoring, verification
from ccnu_app.services import pipeline


def _create_mini_mysql(db_path) -> None:
    conn = WebDB(db_path)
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
        conn.execute("INSERT INTO web_documents(url,title,body,source,published) VALUES (%s, %s, %s, %s, %s)", (url, title, body, src, pub))
        conn.execute("INSERT INTO pages VALUES (%s, 1, 'test', %s)", (url, f"<html><title>{title}</title><body>{body}</body></html>".encode("utf-8")))

    conn.execute(
        "INSERT INTO attachment_links VALUES (%s, %s, %s, %s)",
        (
            "https://xgb.ccnu.edu.cn/info/1001/2001.htm",
            "https://xgb.ccnu.edu.cn/files/xiuxue_form.docx",
            "附件1：本科生休学审批材料清单.docx",
            "原件已保存，可读",
        ),
    )
    conn.execute(
        "INSERT INTO web_attachments(attachment_id,version,parent_url,url,sha256,kind,acquired_at,acquisition,visibility,parse_status,parse_detail,title,body) VALUES (%s, %s, %s, %s, %s, %s, %s, 'local', %s, %s, %s, %s, %s)",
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
    conn.execute("INSERT INTO host_pauses VALUES (%s, %s, %s, %s)", ("jwc.ccnu.edu.cn", "https://jwc.ccnu.edu.cn/", "验证码", ""))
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
            db_path = mysql(self)
            _create_mini_mysql(db_path)

            fake_client = _FakeCloudClient()
            with mock.patch.object(bailian, "BailianChatClient", return_value=fake_client):
                cfg = pipeline.PipelineConfig(
                    engine=db_path,
                    web_sources=[{"url": "https://xgb.ccnu.edu.cn/", "name": "党委学生工作部"},
                                 {"url": "https://nisc.ccnu.edu.cn/", "name": "信息化办公室"},
                                 {"url": "https://cs.ccnu.edu.cn/", "name": "计算机学院"}],
                    export_root=root / "exports",

                    reports_mirror_dir=root / "reports",
                    as_of="2026-11-26",
                    m2_backend="auto",
                    m2_model="qwen-flash",
                    m2_batch_threshold=100,
                    m2_realtime_workers=2,
                    eval_target_cases=18,
                    min_m2_coverage_pct=100.0,
                )

                # 首次运行：完整跑通 Snapshot -> Quality -> M1 -> M2 -> M3 并校验本次导出目录
                state1 = pipeline.run_pipeline(cfg, run_id="first-export")
                self.assertTrue(state1["stages"]["m3"]["done"])
                self.assertEqual(7, fake_client.calls)

                checked = state1["stages"]["m3"]
                self.assertEqual("first-export", state1["run_id"])
                self.assertEqual(7, checked["verify_report"]["documents_count"])
                self.assertEqual(100.0, checked["verify_report"]["m2_coverage_pct"])
                self.assertTrue(checked["verify_report"]["ok"])
                delivery_dir = Path(checked["delivery_dir"])
                self.assertEqual(root / "exports" / "first-export" / "05_delivery", delivery_dir)
                self.assertTrue((delivery_dir / "DATA_LAYER_HANDOFF.md").exists())
                self.assertTrue((delivery_dir / "pipeline_audit_report.md").exists())
                self.assertTrue((delivery_dir / "eval" / "golden_benchmark.jsonl").exists())
                self.assertTrue((root / "reports" / "ccnu-kb-export-first-export.md").exists())

                # 独立验收校验
                vrep = verification.verify_delivery(delivery_dir, min_m2_coverage_pct=100.0, strict=True)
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
                score = scoring.evaluate_predictions(bench_path, preds_path, k=5)
                self.assertEqual(1.0, score["recall_at_k"])
                self.assertEqual(1.0, score["isolation_zero_leak_rate"])
                self.assertEqual(1.0, score["gap_abstention_rate"])

                # 再次导出（新 run_id）应 100% 命中共享缓存，LLM 零新增调用！
                state2 = pipeline.run_pipeline(cfg, run_id="cached-export")
                self.assertEqual(7, fake_client.calls)
                self.assertEqual("cached", state2["stages"]["m2"]["detail"]["effective_backend"])

                # 导出根目录仅包含各自独立的工作目录，不能写入全局选择文件。
                self.assertEqual({"first-export", "cached-export"}, {p.name for p in cfg.export_root.iterdir()})
                # 断点续跑已完成目录也应零重复调用
                state3 = pipeline.run_pipeline(cfg, resume_dir=root / "exports" / "cached-export")
                self.assertEqual(7, fake_client.calls)
                self.assertTrue(state3["stages"]["m3"]["done"])
                # 任务之间的复用仅依靠应用库，不在导出目录或共享目录维护文件副本。
                self.assertFalse(list(root.rglob("enrichments.jsonl")))
                self.assertFalse(list(root.rglob("rescued_attachments.jsonl")))

    def test_yaml_and_environment_key_precedence(self):
        # 环境变量为空时保留本地配置，非空时实时和批处理都应使用终端指定的百炼密钥。
        cfg = pipeline.PipelineConfig(dashscope_api_key="local")
        with mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": " "}, clear=True):
            self.assertEqual("local", cfg.dashscope_key())
            self.assertEqual("yaml:DASHSCOPE_API_KEY", cfg.dashscope_key_source)
            self.assertEqual("missing", pipeline.PipelineConfig().dashscope_key_source)
            os.environ["DASHSCOPE_API_KEY"] = "override"
            self.assertEqual("override", cfg.dashscope_key())
            self.assertEqual("env:DASHSCOPE_API_KEY", cfg.dashscope_key_source)


if __name__ == "__main__":
    unittest.main()
