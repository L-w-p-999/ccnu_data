"""核对公开题约束、目录盲区和评分边界，避免不完整的预测被评为满分。"""

import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path
from ccnu_app.config import Settings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ccnu_app.processing import classifier
from ccnu_app.evaluation import benchmark, scoring
from ccnu_app.commands import build as cli


def _lines(rows):
    return "".join(json.dumps(row) + "\n" for row in rows)


class BenchmarkRulesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_public_questions_and_real_gaps(self):
        # 混入项目可见的指南附件、不可检索的父页。公开政策题只能指向 public 正文。
        records = [
            {"doc_id": str(i), "title_clean": f"第{i}期学籍管理规定", "doc_type": "policy", "source": "院系",
             "knowledge_pool": "core", "visibility": "public", "body_clean": "请提交学籍材料并等待通知。" * 6}
            for i in range(25)
        ]
        records.append(dict(records[0], doc_id="private", doc_type="attachment", doc_type_refined="guide",
                            visibility="project"))
        records.append(dict(records[0], doc_id="parent", retrieval_enabled=False))
        with gzip.open(self.root / "documents.jsonl.gz", "wt", encoding="utf-8") as f:
            f.write(_lines(records))
        gaps = self.root / "kb_catalog/coverage_gaps.json"
        gaps.parent.mkdir()
        gaps.write_text(json.dumps({"thin_key_service_hosts": [
            {"host": "a.test", "name": "测试院系", "crawled_webpages": 2},
        ]}), encoding="utf-8")
        summary = benchmark.generate_golden_benchmark(self.root)
        cases = [json.loads(line) for line in (self.root / "eval/golden_benchmark.jsonl").read_text("utf-8").splitlines()]
        core = [c for c in cases if c["category"] == "core_policy_guide"]
        self.assertTrue(core)
        self.assertTrue(all(c["expected_doc_ids"][0].isdigit() for c in core))
        self.assertEqual(["a.test"], [c["gap_host"] for c in cases if "gap_host" in c])
        self.assertEqual(60 - len(cases), summary["shortfall"])
        self.assertGreater(summary["shortfall"], 0)

    def test_rebuild_command_protects_original_benchmark(self):
        # 即便输出目录未创建，也不应允许重写原版交付的 eval 文件。
        with self.assertRaisesRegex(SystemExit, "交付包以外"):
            cli.main(["eval-build", "--delivery", str(self.root), "--out-dir", str(self.root / "eval")], settings=Settings())
        self.assertFalse((self.root / "eval").exists())

    def test_missing_isolation_and_fourth_latest_do_not_pass(self):
        bench = self.root / "bench"
        predictions = self.root / "pred"
        bench.write_text(_lines([
            {"case_id": "iso", "category": "publicity_and_visibility_isolation",
             "forbidden_in_default_core_doc_ids": ["list"]},
            {"case_id": "ver", "category": "version_series_latest",
             "expected_doc_ids": ["new"], "superseded_doc_ids": ["old"]},
            {"case_id": "att", "category": "attachment_deep_content",
             "expected_doc_ids": ["file"], "expected_parent_doc_id": "parent"},
        ]), encoding="utf-8")
        predictions.write_text(_lines([
            {"case_id": "ver", "retrieved_doc_ids": ["a", "b", "c", "new"]},
            {"case_id": "att", "retrieved_doc_ids": ["file"]},
        ]), encoding="utf-8")
        score = scoring.evaluate_predictions(bench, predictions)
        self.assertEqual(1, score["missing_cases"])
        self.assertEqual(0, score["latest_version_accuracy"])
        self.assertEqual(0, score["isolation_zero_leak_rate"])
        self.assertEqual(0, score["attachment_parent_accuracy"])
        self.assertEqual(1, score["recall_at_k"])
        # 显式空列表表示已执行检索，隔离题可以通过。
        predictions.write_text(_lines([
            {"case_id": "iso", "retrieved_doc_ids": []},
            {"case_id": "ver", "retrieved_doc_ids": ["new", "old"]},
            {"case_id": "att", "retrieved_doc_ids": ["file"], "parent_doc_id": "parent"},
        ]), encoding="utf-8")
        score = scoring.evaluate_predictions(bench, predictions)
        for field in ("completion_rate", "latest_version_accuracy", "isolation_zero_leak_rate", "attachment_parent_accuracy"):
            self.assertEqual(1, score[field])

    def test_same_year_has_one_designated_latest(self):
        docs = [{"host": "x", "title_clean": "关于本科生学籍管理的实施办法", "doc_type": "policy",
                 "doc_id": day, "url": "https://x/" + day, "published_date": "2026-05-" + day}
                for day in ("01", "02")]
        classifier.assign_version_series(docs)
        self.assertEqual([False, True], [d["is_latest_in_series"] for d in docs])
        self.assertEqual({"02"}, {d["latest_in_series_doc_id"] for d in docs})
