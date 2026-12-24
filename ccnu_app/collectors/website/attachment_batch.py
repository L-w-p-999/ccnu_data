"""按校方导出清单批量对齐附件与原件。"""

import json
from dataclasses import dataclass
from pathlib import Path

from .attachments import attachment_items, import_attachment, read_local_file


@dataclass(frozen=True)
class AttachmentSnapshot:
    """只在本轮导出期间共享清单。下一次发布重新读取，以便反映刚导入或复扫的附件。

    全量清单与待补清单引用同一批记录，报告只能读取它们。JSON 的原件字段另行填到副本中，
    避免导出顺序改变校方补件清单内容，也避免在常驻进程中长期保留这些记录。
    """

    items: list[dict]
    missing: list[dict]

    @classmethod
    def read(cls, store):
        items = attachment_items(store)
        # 已下载的附件（即使待解析）与内嵌 PDF 都已保存原件，无需再请求。
        acquired = {row["attachment_id"] for row in store.rows("SELECT DISTINCT attachment_id FROM web_attachments")}
        legacy = {(row["parent_url"], row["url"]) for row in store.rows("SELECT parent_url,url FROM pdf_documents")}
        missing = [item for item in items if item["attachment_id"] not in acquired
                   and (item["parent_url"], item["url"]) not in legacy]
        return cls(items, missing)


def missing_originals(store):
    """下载任务会改变数据库，每批都根据最新记录选出待补项。"""
    return AttachmentSnapshot.read(store).missing


def write_export_request(store, folder, *, snapshot: AttachmentSnapshot | None = None):
    """将缺少原件的记录导出为校方文件清单。"""
    pending = snapshot.missing if snapshot is not None else missing_originals(store)
    items = [dict(item, file=None) for item in pending]
    return _write_json(folder / "batch_attachment_export.json", {"attachments": items}), len(items)


def import_manifest(store, manifest, directory, visibility, *, acquisition="校方批量导出"):
    """读取一批附件，按唯一 ID 或父通知和原下载地址定位记录。"""

    payload = json.loads(manifest.read_text(encoding="utf-8-sig"))
    entries = payload.get("attachments") if isinstance(payload, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ValueError("导出清单需要包含非空的 attachments 数组")
    root = (directory or manifest.parent).resolve()
    rows = attachment_items(store)
    by_id = {row["attachment_id"]: row for row in rows}
    by_source = {(row["parent_url"], row["url"]): row for row in rows}

    outcomes = []
    seen = set()
    # 每份原件单独提交。某项缺失时继续处理其余文件，便于导出分批交付。
    for number, entry in enumerate(entries, 1):
        result = {"row": number}
        try:
            if not isinstance(entry, dict):
                raise ValueError("清单条目须为对象")
            key = entry.get("attachment_id")
            source = (entry.get("parent_url"), entry.get("url"))
            if (key is not None and not isinstance(key, str)) or any(
                value is not None and not isinstance(value, str) for value in source
            ):
                raise ValueError("附件 ID 和来源地址须为字符串")
            row = by_id.get(key) if key else by_source.get(source)
            if not row:
                raise ValueError("附件无法与已发现的官网记录对应")
            key = row["attachment_id"]
            result["attachment_id"] = key
            if any(value is not None and value != row[field]
                   for field, value in zip(("parent_url", "url"), source)):
                raise ValueError("附件 ID 与清单中的父通知或原下载地址不一致")
            if key in seen:
                raise ValueError("清单重复指定了同一个附件")
            name = entry.get("file")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("尚未提供原件路径")
            path = Path(name)
            if path.anchor:
                raise ValueError("文件路径应填写为相对于导出目录的路径")
            path = (root / path).resolve()
            if not path.is_relative_to(root):
                raise ValueError("文件路径超出导出目录")
            data = read_local_file(path)
            seen.add(key)
            record = import_attachment(store, key, data, acquisition=acquisition, visibility=visibility)
            result.update(status="已保存原件", sha256=record["sha256"], parse_status=record["parse_status"])
        except (OSError, ValueError) as exc:
            result.update(status="未导入", detail=str(exc))
        outcomes.append(result)
    return outcomes


def _write_json(path, data):
    """先写临时文件，再更新正式清单，避免中断时留下不完整 JSON。"""

    staging = path.with_suffix(".json.tmp")
    staging.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    staging.replace(path)
    return path


def write_import_result(folder, outcomes):
    return _write_json(folder / "batch_attachment_import_result.json", {"results": outcomes})
