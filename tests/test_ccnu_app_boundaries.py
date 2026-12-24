"""统一入口测试。专项命令走应用分派，业务模块不得重新依赖外部脚本目录。"""

from mysql_case import URL, mysql
import ast
import contextlib
import gzip
import io
import json
import os
import yaml
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ccnu_app.cli import main
from ccnu_app.commands import COMMANDS
from ccnu_app.config import ROOT, TEMPLATE, Settings
from ccnu_app.collectors.website.service import crawl_in_progress, exclusive_run
from ccnu_app.core.artifacts import csv_title, markdown_label, markdown_text, sha256_file
from ccnu_app.storage.database import mysql_lock
from ccnu_app.processing.semantic_stage import load_pool_docs
from ccnu_app.services import pipeline


class ApplicationBoundaries(unittest.TestCase):
    def test_no_tool_imports_or_path_injection(self):
        # 不能让一次导入依赖此前测试是否修改了 sys.path。检查所有应用源码，包括函数内部导入。
        forbidden = {"tools", "ccnu_kb", "ccnu_selection", "ccnu_registry", "ccnu_topics", "ccnu_pilot"}
        for path in (ROOT / "ccnu_app").rglob("*.py"):
            if "node_modules" in path.parts:
                continue
            for node in ast.walk(ast.parse(path.read_text("utf-8"))):
                if isinstance(node, ast.ImportFrom) and node.level == 0:
                    self.assertNotIn((node.module or "").split(".")[0], forbidden, path)
                if isinstance(node, ast.Import):
                    for item in node.names:
                        self.assertNotIn(item.name.split(".")[0], forbidden, path)
                if isinstance(node, ast.Call):
                    self.assertNotIn(ast.unparse(node.func), ("sys.path.insert", "sys.path.append"), path)

    def test_all_admin_commands_offer_help_through_the_application(self):
        expected = {"web", "topics", "screen",
                    "quality", "m1", "m2", "batch", "pipeline"}
        self.assertEqual(expected, set(COMMANDS))
        # 帮助必须在未初始化的机器上可用，也不应接触本地密钥。
        with (patch("ccnu_app.cli.Application", side_effect=AssertionError("不应初始化应用库")),
              patch.object(Settings, "load", side_effect=AssertionError("查看帮助不应读取配置"))):
            for name in sorted(expected):
                with self.subTest(command=name):
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as shown:
                        main(["admin", name, "--help"])
                    self.assertEqual(0, shown.exception.code)
                    self.assertIn(f"python -m ccnu_app admin {name}", output.getvalue())

    def test_pipeline_status_and_dry_run_use_the_same_database_lock(self):
        def invoke(*args):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(0, main(["admin", "pipeline", *args]))
            return json.loads(output.getvalue())

        # 在临时工作目录持有采集锁。预演和状态查询都应观察到它，释放后立即变为空闲。
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cfg = root / "config.yaml"
            db = root
            params = {"web_work_dir": str(db)}
            cfg.write_text(yaml.safe_dump({"pipeline": params}), encoding="utf-8")
            with exclusive_run(root):
                status = invoke("status", "--config", str(cfg))
                plan = invoke("run", "--dry-run", "--config", str(cfg))
                for result in (status, plan):
                    self.assertEqual("mysql", result["database"])
                    self.assertTrue(result["crawl_in_progress"])
            self.assertFalse(invoke("status", "--config", str(cfg))["crawl_in_progress"])
            self.assertFalse(list(db.glob("*.db")))

    def test_shared_pool_excludes_reference_parents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with gzip.open(root / "documents.jsonl.gz", "wt", encoding="utf-8") as f:
                for kind, enabled in [("core", False), ("core", True), ("publicity", True)]:
                    f.write(json.dumps({"knowledge_pool": kind, "retrieval_enabled": enabled}) + "\n")
            for pool, expected in [("all", 2), ("core", 1), ("non_publicity", 1)]:
                docs, count = load_pool_docs(root, pool)
                self.assertEqual((expected, 1), (len(docs), count))
                self.assertTrue(all(row["retrieval_enabled"] for row in docs))

    def test_wait_for_crawl_observes_the_configured_database_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory)
            with exclusive_run(db):
                self.assertTrue(crawl_in_progress(db))
                self.assertFalse(crawl_in_progress(db / "other"))
                with self.assertRaises(TimeoutError):
                    pipeline.wait_for_active_crawler(work_dir=db, timeout_seconds=0)
            # 锁文件在正常退出后仍会存在，不能把它当成正在采集的依据。
            self.assertFalse(crawl_in_progress(db))

    def test_online_and_batch_commands_prepare_identical_offline_samples(self):
        # 只生成本地分片，不建云端任务。两条入口配置一致时，抽样结果和请求正文应逐字节相同。
        # 两个命令都会查询 MySQL 加工缓存。先由统一测试入口校验本机空库，再覆盖模板里的业务库地址。
        # 未指定测试库时与其他集成用例一样跳过，避免把测试密码发送给业务库或读取真实缓存。
        mysql(self)
        with (patch.dict(os.environ, {"CCNU_DATABASE": URL}),
              tempfile.TemporaryDirectory() as folder,
              contextlib.redirect_stdout(io.StringIO())):
            root = Path(folder)
            with gzip.open(root / "documents.jsonl.gz", "wt", encoding="utf-8") as handle:
                for index in range(6):
                    doc = dict(doc_id=f"d{index}", content_hash=f"h{index}", knowledge_pool="core",
                               doc_type="guide", authority_tier=1, retrieval_enabled=index != 0)
                    handle.write(json.dumps(doc) + "\n")
            common = ["--config", str(TEMPLATE), "--m1-dir", folder, "--out", folder, "--limit", "3", "--pool", "core",
                      "--seed", "7", "--model", "qwen-turbo", "--max-body-chars", "100"]
            self.assertEqual(0, main(["admin", "m2", *common, "--export-batch-dir", str(root / "m2")]))
            self.assertEqual(0, main(["admin", "batch", "prepare", *common, "--batch-dir", str(root / "batch")]))
            sample = (root / "m2" / "batch_part_001.jsonl").read_bytes()
            self.assertEqual(3, len(sample.splitlines()))
            self.assertEqual(sample, (root / "batch" / "batch_part_001.jsonl").read_bytes())

    def test_worker_and_crawler_own_separate_locks(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            db = mysql(self)
            # 常驻任务能在持有执行器锁时启动采集，两类锁各自拒绝第二个写进程。
            with mysql_lock(db, "worker"), exclusive_run(folder):
                with self.assertRaises(RuntimeError), mysql_lock(db, "worker"):
                    self.fail("执行器锁不应重入")
                with self.assertRaises(SystemExit), exclusive_run(folder):
                    self.fail("采集锁不应重入")
            with self.assertRaisesRegex(OSError, "写入失败"), exclusive_run(folder):
                raise OSError("写入失败")
            self.assertFalse(crawl_in_progress(folder))

    def test_shared_file_digest_and_report_escaping(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.bin"
            path.write_bytes(b"abc")
            # 文件分块大小只影响内存与读取次数，不影响交付包的摘要。
            self.assertEqual("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
                             sha256_file(path, chunk_size=1))
            with self.assertRaises(ValueError):
                sha256_file(path, chunk_size=0)
        self.assertEqual("[题] &lt;&#124;", markdown_text("  [题] \n<| "))
        self.assertEqual("&#91;题&#93;", markdown_label("[题]内容", limit=3))
        self.assertEqual("'=123", csv_title("=123"))
