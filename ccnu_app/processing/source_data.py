"""M1 输入输出。读取冻结快照、MySQL 网页和附件，生成可回放的输入。"""

from __future__ import annotations

import gzip
import hashlib
import json
from collections import Counter, defaultdict
from ccnu_app.storage.web import reader
from pathlib import Path
from urllib.parse import urlsplit

from ccnu_app.storage.cache import SqlCache
from . import attachment_rescue, cleaner


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_jsonl_gz(path: Path, records, *, compresslevel: int = 6) -> int:
    count = 0
    with path.open("wb") as raw_file, gzip.GzipFile(
        filename="", mode="wb", fileobj=raw_file, mtime=0, compresslevel=compresslevel
    ) as packed:
        for rec in records:
            line = json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            packed.write(line.encode("utf-8") + b"\n")
            count += 1
    return count


def _load_quality_decisions(quality_dir: Path) -> tuple[dict[str, dict], dict]:
    decisions_by_url: dict[str, dict] = {}
    with (quality_dir / "decisions.jsonl").open(encoding="utf-8") as handle:
        for line in handle:
            item = json.loads(line)
            decisions_by_url[item["url"]] = item
    run_meta = json.loads((quality_dir / "run.json").read_text(encoding="utf-8"))
    return decisions_by_url, run_meta


def _load_source_data(
    database,
    decisions_by_url: dict[str, dict],
    kept_rows: list[dict],
    as_of: str,
    *,
    ocr_cache: SqlCache | None = None,
) -> dict:
    """只读读取 MySQL 中 M1 所需的附件链接、可读附件正文、缺失/坏标题日期 HTML 与停站盲区。"""
    empty = {
        "att_links_by_parent": {},
        "readable_attachments": [],
        "html_repairs": {},
        "paused_hosts": [],
        "attachment_gaps_by_host": {},
        "attachment_link_totals": {},
    }
    if database is None:
        return empty

    att_links_by_parent: dict[str, list[dict]] = defaultdict(list)
    readable_attachments: list[dict] = []
    paused_hosts: list[dict] = []
    att_gaps_by_host: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "readable": 0, "missing": 0})
    att_link_status = Counter()

    source_by_url: dict[str, str] = {r["url"]: r["source"] for r in kept_rows}
    for u, d in decisions_by_url.items():
        source_by_url.setdefault(u, d.get("source", ""))

    # 收集需要读 HTML 做标题或日期修复的网页 URL
    html_needed: set[str] = set()
    kept_urls = {row["url"] for row in kept_rows}
    for row in kept_rows:
        d = decisions_by_url.get(row["url"], {})
        flags = set(d.get("quality_flags", ()))
        if "GENERIC_OR_BAD_TITLE" in flags or "DATE_MISSING_OR_SUSPECT" in flags:
            html_needed.add(row["url"])

    with reader(database) as db:

        # 1. 合并可读附件和官网直接收录的 PDF，按父页和原件链接去重
        att_by_pair: dict[tuple[str, str], dict] = {}
        for r in db.related(
            "SELECT attachment_id, version, parent_url, url, sha256, kind, acquired_at, visibility, parse_status, parse_detail, title, body "
            "FROM current_attachments", order=" ORDER BY attachment_id,parent_url,url"
        ):
            item = dict(r)
            if not (item.get("body") or "").strip():
                continue
            att_by_pair[(item["parent_url"], item["url"])] = item

        # 1b. 合并 MySQL 加工缓存中已补救的附件正文，仅用于本次构建，不覆盖原件。
        if ocr_cache is not None:
            if db.urls is not None:
                hashes = db.related("SELECT sha256 FROM web_attachments")
                ocr_cache = ocr_cache.scoped(row[0] for row in hashes)
            rescued_by_sha = attachment_rescue.load_rescued_cache(ocr_cache)
            if rescued_by_sha:
                for r in db.related(
                    "SELECT attachment_id,version,parent_url,url,sha256,kind,acquired_at,"
                    "visibility,parse_status,parse_detail,title,body FROM web_attachments",
                    order=" ORDER BY attachment_id,parent_url,url"
                ):
                    item = dict(r)
                    key = (item["parent_url"], item["url"])
                    # 当前附件已有可读正文时，优先使用本次解析的内容。
                    if key in att_by_pair:
                        continue
                    rec = rescued_by_sha.get(item["sha256"])
                    if not rec or not (rec.get("body") or "").strip():
                        continue
                    item["body"] = rec["body"]
                    item["parse_status"] = "可读(补救)"
                    item["parse_detail"] = f"rescued:{rec.get('method', '')}"
                    att_by_pair[key] = item

        for r in db.related(
            "SELECT url, parent_url, title, published, body, source, sha256 FROM pdf_documents", order=" ORDER BY parent_url,url"
        ):
            key = (r["parent_url"], r["url"])
            if key in att_by_pair or not (r["body"] or "").strip():
                continue
            item = {
                "attachment_id": cleaner.make_attachment_id("", r["url"]),
                "version": 1,
                "parent_url": r["parent_url"],
                "url": r["url"],
                "sha256": r["sha256"] or "",
                "kind": "pdf",
                "acquired_at": r["published"] or "",
                "visibility": "public",
                "parse_status": "可读",
                "parse_detail": "legacy_pdf_documents",
                "title": r["title"] or "",
                "body": r["body"] or "",
                "legacy_published": r["published"] or "",
                "legacy_source": r["source"] or "",
            }
            att_by_pair[key] = item

        readable_attachments = list(att_by_pair.values())

        # 所有来源一致回读被初筛排除的父页，包括从老库迁入的内嵌 PDF。
        html_needed.update(parent for parent, _ in att_by_pair if parent and parent not in kept_urls)

        # 2. 读取 attachment_links 建立父网页的完整附件引用清单及缺件统计
        for r in db.related("SELECT parent_url, url, name, status FROM attachment_links", order=" ORDER BY parent_url,url"):
            purl = r["parent_url"]
            aurl = r["url"]
            matched = att_by_pair.get((purl, aurl))
            h = (urlsplit(purl).hostname or "").lower()
            att_gaps_by_host[h]["total"] += 1
            if matched:
                att_gaps_by_host[h]["readable"] += 1
                link_status = matched["parse_status"]
                att_id = matched["attachment_id"]
                kind = matched["kind"]
            else:
                att_gaps_by_host[h]["missing"] += 1
                link_status = r["status"] or "未取得原件"
                att_id = ""
                kind = ""
            att_link_status[link_status] += 1
            att_links_by_parent[purl].append({
                "attachment_doc_id": att_id,
                "url": aurl,
                "name": r["name"] or "",
                "kind": kind,
                "status": link_status,
                "has_text": bool(matched),
            })

        # 3. 停站记录
        for r in db.execute("SELECT host, url, status, retry_after FROM host_pauses ORDER BY host"):
            paused_hosts.append(dict(r))

        # 4. 仅对需修复或缺失父页信息的少量 URL 读取存档 HTML
        html_repairs: dict[str, dict] = {}
        urls_sorted = sorted(html_needed)
        batch_size = 300
        for start in range(0, len(urls_sorted), batch_size):
            batch = urls_sorted[start : start + batch_size]
            placeholders = ",".join("%s" for _ in batch)
            for url, raw_blob in db.execute(f"SELECT url, html FROM pages WHERE url IN ({placeholders})", batch):
                raw_html = raw_blob.decode("utf-8", errors="replace") if isinstance(raw_blob, bytes) else str(raw_blob)
                html_repairs[url] = cleaner.extract_html_title_and_date(
                    raw_html, source_by_url.get(url, ""), as_of=as_of
                )

    return {
        "att_links_by_parent": dict(att_links_by_parent),
        "readable_attachments": readable_attachments,
        "html_repairs": html_repairs,
        "paused_hosts": paused_hosts,
        "attachment_gaps_by_host": dict(att_gaps_by_host),
        "attachment_link_totals": {
            "total_links": sum(att_link_status.values()),
            "readable_docs": len(readable_attachments),
            "status_counts": dict(att_link_status.most_common()),
        },
    }


def _write_json_gz(path: Path, payload: dict, *, compresslevel: int = 6) -> None:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    with path.open("wb") as raw_file, gzip.GzipFile(
        filename="", mode="wb", fileobj=raw_file, mtime=0, compresslevel=compresslevel
    ) as packed:
        packed.write(raw)


def _read_json_gz(path: Path) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return json.load(handle)
