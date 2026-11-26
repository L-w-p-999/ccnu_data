"""处理附件清单查询、官网直接下载和获准本地文件导入。"""

import json

from .access import Access
from .attachment_batch import import_manifest, write_export_request, write_import_result
from .attachment_formats import MAX_DOCUMENT_BYTES
from .attachments import (
    attachment_items, dedupe_local_attachments, download_with_review, fetch_attachment,
    fetch_external_static_attachments, import_attachment, matching_uploads, read_local_file,
    reparse_attachments, rescan_attachments,
)
from .browser_batch import browser_downloads, requeue_attachments
from .disk_budget import DiskBudget
from .export_json import export_json
from .report import export_report

ACTIONS = {
    "attachments", "fetch-attachment", "import-attachment", "review-download",
    "rescan-attachments", "export-json", "export-missing-attachments",
    "download-browser-batch", "retry-attachments",
    "reparse-attachments", "dedupe-attachments", "fetch-external-attachments",
}


def run_attachment_command(store, args, folder):
    """更新数据库后重导 JSON 和清单，用户可以继续从同一份文件查看结果。"""

    if args.action == "export-json":
        print(export_json(store, folder))
        return
    if args.action == "export-missing-attachments":
        path, count = write_export_request(store, folder)
        print(f"缺少原件 {count} 个。{path}")
        return
    if args.action == "attachments":
        items = [item for item in attachment_items(store) if not args.parent or item["parent_url"] == args.parent]
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return
    if args.action == "retry-attachments":
        summary = requeue_attachments(
            store,
            origins=args.origin or None,
            include_paused=args.include_paused,
            include_retryable=args.include_retryable,
            include_upgraded=args.include_upgraded,
            unpause_hosts=args.unpause_host or None,
            dry_run=args.dry_run,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return
    if args.action == "dedupe-attachments":
        summary = dedupe_local_attachments(store, dry_run=args.dry_run)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        if args.dry_run or not summary["matched"]:
            return
        print(write_export_request(store, folder)[0])
        print(export_report(store, folder))
        print(export_json(store, folder))
        return
    if args.action == "fetch-external-attachments":
        summary = fetch_external_static_attachments(
            store, limit=args.limit, disk=DiskBudget(folder), dry_run=args.dry_run,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        if args.dry_run:
            return
        print(write_export_request(store, folder)[0])
        print(export_report(store, folder))
        print(export_json(store, folder))
        return
    if args.action == "download-browser-batch":
        results = browser_downloads(
            store, args.limit, args.parent, spread=args.spread, origins=args.origin or None,
        )
        print(json.dumps(results, ensure_ascii=False, indent=2))
        print(write_export_request(store, folder)[0])
    elif args.action == "reparse-attachments":
        for row in reparse_attachments(store):
            print(row["attachment_id"], row["parse_status"], row["parse_detail"] or "")
    elif args.action == "rescan-attachments":
        print(f"从已保存网页补充 {rescan_attachments(store)} 条附件记录")
    elif args.action == "fetch-attachment":
        if not args.phrase:
            raise ValueError("fetch-attachment 需要附件 ID，可先运行 attachments 查询")
        result = fetch_attachment(store, args.phrase, Access(
            store, per_host=2, total=2, max_bytes=MAX_DOCUMENT_BYTES
        ))
        print(json.dumps(result, ensure_ascii=False))
    elif args.action == "review-download":
        if not args.phrase:
            raise ValueError("review-download 需要一个附件 ID")
        record = download_with_review(store, args.phrase)
        print(f"{args.phrase} 第 {record['version']} 版，{record['parse_status']}")
    elif args.manifest:
        if args.phrase or args.file:
            raise ValueError("--manifest 可与 --folder 搭配使用")
        results = import_manifest(store, args.manifest, args.folder, args.visibility)
        passed = sum(row["status"] == "已保存原件" for row in results)
        print(f"已保存 {passed} 个原件，{len(results) - passed} 项未导入。")
        print(write_import_result(folder, results))
    else:
        if args.folder and not args.file and not args.phrase:
            work = list(matching_uploads(store, args.folder))
            if not work:
                raise ValueError("目录中没有可唯一匹配的原件，可用附件 ID 单独导入")
        elif args.file and args.phrase and not args.folder:
            work = [(args.phrase, args.file)]
        else:
            raise ValueError("指定附件 ID 和 --file，或使用 --folder 或 --manifest 批量导入")
        for key, file in work:
            try:
                record = import_attachment(store, key, read_local_file(file),
                                           acquisition="本地已取得原件", visibility=args.visibility)
                print(f"{key} 第 {record['version']} 版，{record['parse_status']}")
            except (OSError, ValueError) as exc:
                if len(work) == 1:
                    raise ValueError(str(exc)) from exc
                print(f"{key} 导入失败。{exc}")
    print(export_report(store, folder))
    print(export_json(store, folder))
