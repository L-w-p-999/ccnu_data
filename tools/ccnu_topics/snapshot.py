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


def _web_rows(db, include_archived_articles):
    """按相同顺序读取正文和历史未入库文章，保持快照唯一且可回放。"""
    query = "SELECT url, title, body, source, published, NULL AS archive FROM documents"
    has_jobs = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()
    if include_archived_articles and has_jobs:
        # 旧版 BFS 曾因字数或正文指纹拒绝文章，但对带附件的通知仍保存了 HTML。
        query += """
            UNION ALL
            SELECT p.url, '', '', j.source, '', p.html FROM pages p JOIN jobs j ON j.url = p.url
            WHERE j.kind = 'article' AND j.status IN ('正文重复或不足', '未识别到正文', '正文为内嵌 PDF')
              AND NOT EXISTS (SELECT 1 FROM documents d WHERE d.url = p.url)
        """
    for record in db.execute(query + " ORDER BY url COLLATE BINARY"):
        row = dict(record)
        archive = row.pop("archive")
        if archive is not None:
            from ccnu_pilot.access import Response
            from ccnu_pilot.parse import parse_article

            parsed = parse_article(Response(200, "text/html", archive).text, row["url"])
            if not (parsed.title.strip() and parsed.body.strip()):
                # 无正文的来源页由 M1 按实际附件关系生成，只提供溯源与跳转。
                continue
            row.update(title=parsed.title, body=parsed.body, published=parsed.published)
        yield row


def freeze(database, target, *, include_archived_articles=False):
    """固定同一个 SQLite 读事务中的正文，后续无需访问源库。"""
    with staged_directory(target) as stage:
        text_path = stage / "documents.jsonl.gz"
        count = 0
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            rows = _web_rows(db, include_archived_articles)
            timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            # 固定 gzip 文件头与 JSON 序列，保证相同网页字段产生相同输入摘要。
            with text_path.open("wb") as file, gzip.GzipFile(filename="", mode="wb", fileobj=file, mtime=0) as packed:
                for row in rows:
                    line = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    packed.write(line.encode("utf-8") + b"\n")
                    count += 1
        manifest = {"schema_version": 1, "created_at_utc": timestamp, "document_count": count,
                    "documents_sha256": sha256_file(text_path)}
        write_json(stage / "snapshot.json", manifest)
    return manifest


def read_snapshot(folder):
    manifest = json.loads((folder / "snapshot.json").read_text(encoding="utf-8"))
    data = folder / "documents.jsonl.gz"
    if manifest.get("schema_version") != 1 or sha256_file(data) != manifest.get("documents_sha256"):
        raise ValueError("快照版本或正文摘要校验失败")
    with gzip.open(data, "rt", encoding="utf-8") as file:
        rows = [json.loads(line) for line in file]
    if len(rows) != manifest.get("document_count"):
        raise ValueError("快照网页计数与清单不一致")
    urls = [row["url"] for row in rows]
    if any(left >= right for left, right in zip(urls, urls[1:])):
        raise ValueError("快照中的网页顺序或唯一性校验失败")
    return manifest, rows
