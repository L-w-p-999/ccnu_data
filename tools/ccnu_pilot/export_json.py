"""按技术方案的文档字段导出本地知识库快照。"""

import json
from pathlib import Path

from .attachments import attachment_items


def _base_documents(store):
    """兼容首次试点的 HTML 和内嵌 PDF，返回统一的对外文档字段。"""

    rows = store.rows("""
        SELECT 'webpage' AS type, d.url, d.title, d.source, NULLIF(d.published,'') AS published,
               d.body, NULL AS parent_url, j.parent AS discovered_from, p.sha256
        FROM documents d JOIN jobs j USING(url) JOIN pages p USING(url)
        UNION ALL
        SELECT 'pdf', url, title, source, NULLIF(published,''), body, parent_url, NULL, sha256
        FROM pdf_documents p WHERE NOT EXISTS(SELECT 1 FROM current_attachments a WHERE a.url=p.url)
    """)
    for row in rows:
        row.update(version=1, visibility="public", parse_status="可读",
                   raw_storage={"provider": "sqlite", "table": "pages" if row["type"] == "webpage"
                                else "pdf_documents", "key": row["url"]})
    return rows


def _add_versions(store, documents, attachments):
    """文件原件以内容哈希引用，附件详情保留版本和本次获取状态。"""

    by_key = {item["attachment_id"]: item for item in attachments}
    active = {row["attachment_id"]: row["version"]
              for row in store.rows("SELECT attachment_id,version FROM current_attachments")}
    provenance = {row["url"]: row for row in store.rows("""
        SELECT j.url,j.source,NULLIF(d.published,'') AS published
        FROM jobs j LEFT JOIN documents d USING(url)
    """)}
    for row in store.rows("SELECT * FROM attachment_versions ORDER BY attachment_id,version"):
        item = by_key[row["attachment_id"]]
        raw = {"provider": "sqlite", "table": "attachment_originals", "key": row["sha256"]}
        metadata = {key: row[key] for key in ("version", "visibility", "parse_status",
                                             "acquired_at", "acquisition", "sha256", "parse_detail")}
        item.setdefault("versions", []).append(dict(metadata, raw_storage=raw))
        if active.get(row["attachment_id"]) != row["version"]:
            continue
        parent = provenance[row["parent_url"]]
        documents.append(dict(metadata, type=row["kind"], title=row["title"] or item["name"], source=parent["source"],
                              published=parent["published"], url=row["url"], parent_url=row["parent_url"],
                              attachment_id=row["attachment_id"], body=row["body"], raw_storage=raw))
        item["current_version"] = row["version"]


def export_json(store, folder: Path, *, disk=None):
    """导出可检索正文和附件清单。原始文件留在本地数据库中。"""

    attachments = attachment_items(store)
    documents = _base_documents(store)
    legacy = {row["url"] for row in documents if row["type"] == "pdf"}
    _add_versions(store, documents, attachments)
    for item in attachments:
        if item["url"] in legacy:
            item["current_version"] = 1
    summary = {
        "webpages": sum(row["type"] == "webpage" for row in documents),
        "pdfs": sum(row["type"] == "pdf" for row in documents),
        "attachments": len(attachments),
        "pending_attachments": sum(not item.get("current_version") for item in attachments),
        "attachments_with_text": sum(bool(item.get("current_version")) for item in attachments),
        "attachments_with_original": sum(bool(item.get("versions") or item["url"] in legacy) for item in attachments),
    }
    payload = {"schema_version": 2, "summary": summary, "documents": documents, "attachments": attachments}
    folder.mkdir(parents=True, exist_ok=True)
    output = folder / "knowledge_base.json"
    temporary = output.with_suffix(".json.tmp")
    try:
        encoder = json.JSONEncoder(ensure_ascii=False, indent=2, allow_nan=False)
        check_step = 64 * 1024 ** 2
        since_check = 0
        if disk:
            disk.require(check_step)
        with temporary.open("wb") as handle:
            # 用有界缓冲写出，并在原快照仍存在时按 64 MiB 步长复核空间占用，避免逐 MiB 扫描目录。
            buffer = bytearray()
            for chunk in encoder.iterencode(payload):
                buffer.extend(chunk.encode("utf-8"))
                if len(buffer) >= 4 * 1024 ** 2:
                    since_check += len(buffer)
                    if disk and since_check >= check_step:
                        disk.require(len(buffer))
                        since_check = 0
                    handle.write(buffer)
                    buffer.clear()
            if disk:
                disk.require(len(buffer) + 1)
            handle.write(buffer + b"\n")
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    return output
