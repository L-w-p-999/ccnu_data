"""冻结聚类所用的网页字段，与正在采集的数据库解耦。"""

import gzip
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory


def sha256_file(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8", newline="\n")


@contextmanager
def staged_directory(target):
    """输出全部写完并验证后再发布，旧运行可以独立保留。"""
    target = target.resolve()
    if target.exists():
        raise ValueError(f"输出目录已存在：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".ccnu-topics-", dir=target.parent) as temporary:
        stage = Path(temporary) / "output"
        stage.mkdir()
        yield stage
        stage.rename(target)


def freeze(database, target):
    """固定同一个 SQLite 读事务中的正文，后续无需访问源库。"""
    with staged_directory(target) as stage:
        text_path = stage / "documents.jsonl.gz"
        count = 0
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            rows = db.execute("""
                SELECT url,title,body,source,published FROM documents
                ORDER BY url COLLATE BINARY
            """)
            timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            # 固定 gzip 文件头与 JSON 序列，保证相同网页字段产生相同输入摘要。
            with text_path.open("wb") as file, gzip.GzipFile(filename="", mode="wb", fileobj=file, mtime=0) as packed:
                for row in rows:
                    line = json.dumps(dict(row), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    packed.write(line.encode("utf-8") + b"\n")
                    count += 1
            from ccnu_wechat.repository import snapshot_payload
            wechat = snapshot_payload(db)
            if wechat:
                write_json(stage / "wechat.json", wechat)
        manifest = {"schema_version": 1, "created_at_utc": timestamp, "document_count": count,
                    "documents_sha256": sha256_file(text_path)}
        if wechat:
            manifest["wechat_sha256"] = sha256_file(stage / "wechat.json")
        write_json(stage / "snapshot.json", manifest)
    return manifest


def read_snapshot(folder):
    manifest = json.loads((folder / "snapshot.json").read_text(encoding="utf-8"))
    data = folder / "documents.jsonl.gz"
    if manifest.get("schema_version") != 1 or sha256_file(data) != manifest.get("documents_sha256"):
        raise ValueError("快照版本或正文摘要校验失败")
    if manifest.get("wechat_sha256"):
        if not (folder / "wechat.json").exists() or sha256_file(folder / "wechat.json") != manifest["wechat_sha256"]:
            raise ValueError("微信辅助快照摘要校验失败")
    with gzip.open(data, "rt", encoding="utf-8") as file:
        rows = [json.loads(line) for line in file]
    if len(rows) != manifest.get("document_count"):
        raise ValueError("快照网页计数与清单不一致")
    urls = [row["url"] for row in rows]
    if any(left >= right for left, right in zip(urls, urls[1:])):
        raise ValueError("快照中的网页顺序或唯一性校验失败")
    return manifest, rows


def read_wechat(folder):
    manifest = json.loads((folder / "snapshot.json").read_text(encoding="utf-8"))
    if not manifest.get("wechat_sha256"):
        return {}
    path = folder / "wechat.json"
    if not path.exists() or sha256_file(path) != manifest["wechat_sha256"]:
        raise ValueError("微信辅助快照摘要校验失败")
    return json.loads(path.read_text(encoding="utf-8"))
