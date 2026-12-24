"""临时数据库与离线 Batch 服务覆盖分片中断、验收失败和跨目录采集。"""

from mysql_case import mysql
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ccnu_app.processing import bailian
from ccnu_app.evaluation import verification
from ccnu_app.services import pipeline
from test_ccnu_kb_pipeline import _create_mini_mysql, _FakeCloudClient


class OfflineBatch:
    """首次在第 2 片模拟断线。返回值仅来自已上传的分片，不能伪造整库成功。"""

    def __init__(self):
        self.files = {}
        self.submitted = []
        self.interrupted = False

    def upload_batch_file(self, path):
        if len(self.files) == 1 and not self.interrupted:
            self.interrupted = True
            raise OSError("第二片中断")
        self.files[path.name] = path
        return {"id": path.name}

    def create_batch(self, file_id, **kwargs):
        self.submitted.append(file_id)
        return {"id": file_id, "status": "completed", "output_file_id": file_id}

    def download_file(self, file_id, destination):
        # 使用现有测试中的离线模型，保留真实的请求 ID 和校验逻辑。
        model = _FakeCloudClient()
        with destination.open("w", encoding="utf-8") as out:
            for line in self.files[file_id].read_text("utf-8").splitlines():
                row = json.loads(line)
                answer, _ = model.chat_json(row["body"]["messages"])
                choice = {"message": {"content": json.dumps(answer)}}
                result = {"custom_id": row["custom_id"], "response": {"body": {"choices": [choice]}}}
                out.write(json.dumps(result) + "\n")


class ExportRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = mysql(self)
        _create_mini_mysql(self.db)
        self.cfg = pipeline.PipelineConfig(
            engine=self.db, export_root=self.root,
            reports_mirror_dir=None,
            as_of="2026-11-26", m2_backend="skip", min_m2_coverage_pct=0,
        )

    def assert_incomplete(self, task):
        # 失败时只保留可续跑的工作进度，不能出现验收成功的标记。
        state = json.loads((self.root / task / "pipeline_state.json").read_text("utf-8"))
        self.assertNotIn("m3", state["stages"])

    def test_interruption_resumes_unsubmitted_parts(self):
        service = OfflineBatch()
        self.cfg.m2_backend = "bailian-batch"
        self.cfg.m2_batch_max_lines = 2
        self.cfg.min_m2_coverage_pct = 100
        with patch.object(bailian, "BailianBatchClient", return_value=service), \
                patch.object(bailian, "BailianChatClient", side_effect=AssertionError("不能调用实时 API")):
            with self.assertRaisesRegex(OSError, "第二片中断"):
                pipeline.run_pipeline(self.cfg, run_id="retry")
            self.assert_incomplete("retry")
            # 恢复时使用默认 auto，已有批次应优先于实时路由阈值。
            self.cfg.m2_backend = "auto"
            state = pipeline.run_pipeline(self.cfg, resume_dir=self.root / "retry")
        self.assertEqual([f"batch_part_{i:03d}.jsonl" for i in range(1, 5)], service.submitted)
        self.assertEqual(100, state["stages"]["m3"]["verify_report"]["m2_coverage_pct"])

    def test_failed_batch_cannot_finish_even_if_coverage_threshold_is_zero(self):
        service = OfflineBatch()
        service.interrupted = True
        self.cfg.m2_backend = "bailian-batch"
        self.cfg.m2_auto_retry_limit = 0
        with patch.object(bailian, "BailianBatchClient", return_value=service), \
                patch.object(bailian, "wait_and_download_results", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "未完成"):
                pipeline.run_pipeline(self.cfg, run_id="failed")
        self.assert_incomplete("failed")

    def test_realtime_retry_only_processes_the_failed_article(self):
        # 第一次故障发生在首篇，后续请求全部成功。补跑只能请求尚无缓存的这一篇。
        self.cfg.m2_backend = "dashscope"
        self.cfg.m2_realtime_workers = 1
        client = _FakeCloudClient()
        attempts = []

        def once(messages):
            attempts.append(messages)
            if len(attempts) == 1:
                raise TimeoutError("模拟单篇超时")
            return _FakeCloudClient.chat_json(client, messages)

        with patch.object(client, "chat_json", side_effect=once), patch.object(
                bailian, "BailianChatClient", return_value=client) as create:
            state = pipeline.run_pipeline(self.cfg, run_id="single-retry")
        detail = state["stages"]["m2"]["detail"]
        self.assertEqual(1, detail["realtime_stats"]["errors"])
        self.assertEqual(1, detail["auto_retry_stats"]["fresh_runs"])
        self.assertEqual(detail["pending_unique_initial"] + 1, len(attempts))
        self.assertEqual(attempts[0], attempts[-1])
        create.assert_called_once()
        self.assertEqual(100, state["stages"]["m3"]["verify_report"]["m2_coverage_pct"])

    def test_batch_retry_only_processes_the_missing_response(self):
        # 模拟已结算的批次漏掉一条返回。现有缓存不应重新提交或再次推理。
        batch, client = OfflineBatch(), _FakeCloudClient()
        batch.interrupted = True
        download = batch.download_file

        def omit_last(file_id, destination):
            download(file_id, destination)
            lines = destination.read_text("utf-8").splitlines(keepends=True)
            destination.write_text("".join(lines[:-1]), encoding="utf-8")

        self.cfg.m2_backend = "bailian-batch"
        self.cfg.m2_batch_max_lines = 100
        with (patch.object(batch, "download_file", side_effect=omit_last),
              patch.object(bailian, "BailianBatchClient", return_value=batch),
              patch.object(bailian, "BailianChatClient", return_value=client)):
            state = pipeline.run_pipeline(self.cfg, run_id="batch-retry")
        self.assertEqual(1, len(batch.submitted))
        self.assertEqual(1, client.calls)
        self.assertEqual(1, state["stages"]["m2"]["detail"]["auto_retry_stats"]["fresh_runs"])
        self.assertEqual(100, state["stages"]["m3"]["verify_report"]["m2_coverage_pct"])

    def test_thresholds_block_completion_until_successful_resume(self):
        self.cfg.min_m2_coverage_pct = 95
        with self.assertRaisesRegex(ValueError, "覆盖率"):
            pipeline.run_pipeline(self.cfg, run_id="limits")
        self.assert_incomplete("limits")
        self.cfg.min_m2_coverage_pct = 0
        self.cfg.max_chunk_chars = 5
        with self.assertRaisesRegex(ValueError, "超过"):
            pipeline.run_pipeline(self.cfg, resume_dir=self.root / "limits")
        self.assert_incomplete("limits")
        self.cfg.max_chunk_chars = 1200
        pipeline.run_pipeline(self.cfg, resume_dir=self.root / "limits")
        state = json.loads((self.root / "limits" / "pipeline_state.json").read_text("utf-8"))
        self.assertTrue(state["stages"]["m3"]["done"])

    def test_missing_resume_state_does_not_start_a_new_export(self):
        missing = self.root / "missing"
        with self.assertRaisesRegex(ValueError, "pipeline_state"):
            pipeline.run_pipeline(self.cfg, resume_dir=missing)
        self.assertFalse(missing.exists())

    def test_incomplete_or_duplicate_checksums_rejected(self):
        pipeline.run_pipeline(self.cfg, run_id="verify")
        delivery = self.root / "verify/05_delivery"
        path = delivery / "checksums.sha256"
        lines = path.read_text("utf-8").splitlines()
        for broken in ([], lines[1:], lines + [lines[0]]):
            with self.subTest(rows=len(broken)):
                path.write_text("\n".join(broken), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "校验"):
                    verification.verify_delivery(delivery, min_m2_coverage_pct=0)

    def test_custom_crawl_and_snapshot_share_database(self):
        self.cfg.run_crawl = True
        with patch("ccnu_app.collectors.website.service.initial_crawl") as collect:
            pipeline.run_pipeline(self.cfg, run_id="crawl")
        collect.assert_called_once_with(self.db,
                                        attachments_only=self.cfg.crawl_attachments_only, config=self.cfg)
