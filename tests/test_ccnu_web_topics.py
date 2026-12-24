"""验证中文主题归属与冻结快照的重放契约。"""

from mysql_case import mysql
from ccnu_app.storage.web import WebDB
import json
import sys
import tempfile
import unittest
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ccnu_app.topics.snapshot import freeze, read_snapshot
from ccnu_app.topics.analysis import run


@unittest.skipUnless(find_spec("sklearn"), "聚类测试需要安装 topics 可选依赖")
class TopicReplayTests(unittest.TestCase):
    def test_cluster_and_replay_frozen_webpages(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            database = mysql(self)
            samples = [
                ("学籍休学办理", "休学办理学生需提交休学材料和学籍审批。"),
                ("学籍复学办理", "复学办理学生需提交复学材料和学籍审批。"),
                ("宿舍维修报修", "宿舍水管维修，线上预约报修，后勤派单维修。"),
                ("宿舍门窗维修", "宿舍门窗维修请预约报修，后勤维修派单。"),
                ("校园入口", "https://example.org/campus"),
            ]
            with closing(WebDB(database)) as db:
                db.executemany("INSERT INTO web_documents(url,title,body,source,published) VALUES(%s,%s,%s,%s,%s)",
                               [(f"https://example.org/{i}", title, body, "测试站", "2026-11-24")
                                for i, (title, body) in reversed(list(enumerate(samples)))])
            snapshot = folder / "snapshot"
            freeze(database, snapshot)
            with closing(WebDB(database)) as db:
                db.execute("UPDATE web_documents SET body='源库已更新'")
            _, rows = read_snapshot(snapshot)
            self.assertEqual([item[1] for item in samples], [row["body"] for row in rows])

            # 聚类只在冻结数据上重算，纯链接页计入清单但不参与训练。
            config = dict(clusters=2, seed=20261124, body_chars=260, min_df=1, max_df=0.65,
                          max_features=20000, batch_size=32, initializations=2, max_iterations=24, patience=18)
            first = folder / "first"
            replay = folder / "replay"
            run(snapshot, first, config)
            manifest = json.loads((first / "run.json").read_text(encoding="utf-8"))
            run(snapshot, replay, config, manifest)
            # 合并特征模块后，清单必须包含聚类实现与报告公共代码。旧指纹不得静默冒充同版回放。
            self.assertIn("artifacts.py", manifest["code_sha256"])
            self.assertIn("clustering.py", manifest["code_sha256"])
            self.assertNotIn("features.py", manifest["code_sha256"])
            changed = dict(manifest, code_sha256={**manifest["code_sha256"], "artifacts.py": "不同版本"})
            with self.assertRaisesRegex(ValueError, "code_sha256"):
                run(snapshot, folder / "rejected", config, changed)
            self.assertFalse((folder / "rejected").exists())
            self.assertEqual(4, manifest["assigned_count"])
            self.assertEqual(2, manifest["topic_count"])
            self.assertEqual((first / "assignments.csv").read_bytes(), (replay / "assignments.csv").read_bytes())
            self.assertIn("link_only", (first / "assignments.csv").read_text(encoding="utf-8-sig"))
