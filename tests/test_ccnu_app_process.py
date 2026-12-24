"""真实进程退出测试。只操作临时应用库，模拟掉电时进程来不及执行 finally 的情况。"""

from mysql_case import mysql, URL
import yaml
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from ccnu_app.app import Application
from ccnu_app.config import ROOT, Settings


class CrashRecoveryTests(unittest.TestCase):
    def test_worker_after_crash_uses_same_job_and_releases_lock(self):
        mysql(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        config = folder / "config.yaml"
        # 用本地校验任务模拟强制退出。恢复后使用同一任务 ID 完成，不触发网络访问。
        pipeline = {"web_work_dir": str(folder / "web")}
        application = {
            "database": URL, "outputs": str(folder),
            "batch_size": 100, "poll_seconds": 1, "max_attempts": 2,
            "backoff_seconds": 1, "schedules": {},
        }
        config.write_text(yaml.safe_dump({"application": application, "pipeline": pipeline}), encoding="utf-8")
        params = dict(cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=45,
                      creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        abrupt = """
import os, sys, threading
from pathlib import Path
from ccnu_app.app import Application
from ccnu_app.config import Settings
from ccnu_app.models import Task
app = Application(Settings.load(Path(sys.argv[1])))
with app.runtime.session(threading.Event()):
    job = app.queue.claim(app.queue.submit(Task.VERIFY, {}))
    app.queue.progress(job, "checking")
    print(job.id, flush=True)
    os._exit(17)
"""
        command = [sys.executable, "-X", "utf8"]
        first = subprocess.run([*command, "-c", abrupt, str(config)], **params)
        self.assertEqual(17, first.returncode, first.stderr)
        again = subprocess.run([*command, "-m", "ccnu_app", "--config", str(config), "worker", "--once"], **params)
        self.assertEqual(0, again.returncode, again.stderr)
        with closing(Application(Settings.load(config))) as app:
            job, = app.queue.recent()
            self.assertEqual(first.stdout.strip(), job["id"])
            self.assertEqual(("succeeded", 2), (job["state"], job["attempts"]))
            self.assertIsNone(job["error"])
            self.assertEqual("stopped", app.runtime.status()["state"])
