"""官网运维命令。统一解析网页试采、全量采集、附件补采和本地导入参数。"""

from __future__ import annotations

import argparse
import json
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from ccnu_app.collectors.website.access import Access
from ccnu_app.collectors.website.attachment_batch import (
    AttachmentSnapshot,
    import_manifest,
    write_export_request,
    write_import_result,
)
from ccnu_app.collectors.website.attachment_formats import MAX_DOCUMENT_BYTES
from ccnu_app.collectors.website.attachments import (
    attachment_items,
    dedupe_local_attachments,
    download_with_review,
    fetch_attachment,
    fetch_external_static_attachments,
    import_attachment,
    matching_uploads,
    read_local_file,
    reparse_attachments,
    rescan_attachments,
)
from ccnu_app.collectors.website.bfs import expand
from ccnu_app.collectors.website.browser_batch import browser_downloads, requeue_attachments
from ccnu_app.collectors.website.crawl import Source, crawl, render_dom, walk
from ccnu_app.collectors.website.disk_budget import DiskBudget
from ccnu_app.collectors.website.links import seed_scope, select_seeds
from ccnu_app.collectors.website.pdf_content import import_pdf
from ccnu_app.collectors.website.report import export_json, export_report
from ccnu_app.collectors.website.service import exclusive_run, initial_crawl
from ccnu_app.collectors.website.storage import Store
from ccnu_app.config import MAX_ATTACHMENT_WORKERS, Settings
from ccnu_app.storage.database import mysql_lock

ATTACHMENT_ACTIONS = {
    "attachments", "fetch-attachment", "import-attachment", "review-download",
    "rescan-attachments", "export-json", "export-missing-attachments",
    "download-browser-batch", "retry-attachments",
    "reparse-attachments", "dedupe-attachments", "fetch-external-attachments",
}


def main(argv=None, *, settings=None):
    cfg = (settings or Settings.load()).pipeline
    parser = argparse.ArgumentParser(prog="python -m ccnu_app admin web", description="采集华中师范大学公开网页，并查询本地知识库。")
    parser.add_argument("action", choices=["crawl", "dfs", "bfs", "report", "search", "import-pdf",
                                           *sorted(ATTACHMENT_ACTIONS)])
    parser.add_argument("phrase", nargs="?")
    parser.add_argument("--seed", action="append", default=[], help="sources.web 中的 HTTPS 入口，可重复指定")
    parser.add_argument("--file", type=Path, help="已获准取得的本地原件")
    parser.add_argument("--folder", type=Path, help="包含已获准下载附件的目录")
    parser.add_argument("--manifest", type=Path, help="校方导出文件与附件记录的 JSON 对照清单")
    parser.add_argument("--parent", help="按父通知地址过滤附件清单")
    parser.add_argument("--visibility", choices=["project", "public"], default="project",
                        help="本地文件的收录可见范围")
    parser.add_argument("--browser", action="store_true", help="在隔离的无头浏览器中渲染 DFS 网页")
    parser.add_argument("--limit", type=int, default=6, help="批量浏览器下载的本轮数量上限")
    parser.add_argument("--spread", action="store_true", help="从不同站点和父通知抽样下载")
    parser.add_argument("--origin", action="append", default=[], help="限定浏览器下载或复核重置的来源（如 https://skc.ccnu.edu.cn）")
    parser.add_argument("--unpause-host", action="append", default=[], help="配合 retry-attachments 解除已核实误判的停站主机")
    parser.add_argument("--include-paused", action="store_true", help="配合 retry-attachments 清理浏览器停站标记")
    parser.add_argument("--include-retryable", action="store_true", help="配合 retry-attachments 重排可重试失败附件")
    parser.add_argument("--include-upgraded", action="store_true", help="配合 retry-attachments 重排新增支持格式（jpg/png/wps）及 32-128 MiB 大文档")
    parser.add_argument("--dry-run", action="store_true", help="配合 retry-attachments / dedupe-attachments / fetch-external-attachments 仅预览受影响条目")
    parser.add_argument("--target", type=int, help="广度优先采集的可检索记录总数")
    parser.add_argument("--initial", action="store_true", help="持续广度优先采集并应用磁盘预算")
    parser.add_argument("--attachments-only", action="store_true", help="配合 bfs --initial 跳过网页队列，仅执行附件补采与校验")
    parser.add_argument("--attachment-workers", type=int, choices=range(1, MAX_ATTACHMENT_WORKERS + 1),
                        help="初始库附件阶段的跨站并发上限，默认使用 pipeline.attachment_workers")
    args = parser.parse_args(argv)
    if args.attachment_workers is not None and (args.action != "bfs" or not args.initial):
        parser.error("--attachment-workers 仅适用于 bfs --initial")
    if args.attachments_only and (args.action != "bfs" or not args.initial):
        parser.error("--attachments-only 仅适用于 bfs --initial")
    # 采集库、磁盘预算、互斥锁及报告都归属同一个目录，避免切换配置后写错库。
    engine, data_dir = cfg.engine, cfg.web_work_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    if args.action in {"bfs", "dfs", "crawl"} and not cfg.web_sources:
        parser.error("请先在 sources.web 中填写官网入口")
    if args.action == "bfs" and args.initial:
        initial_crawl(engine, attachments_only=args.attachments_only,
                      workers=args.attachment_workers, config=cfg,
                      target=args.target, selected=args.seed)
        return
    if args.action in {"crawl", "dfs", "bfs"}:
        with mysql_lock(engine, "web"), exclusive_run(data_dir), closing(Store(engine)) as store:
            if args.action == "bfs":
                try:
                    seeds = select_seeds(cfg.web_sources, args.seed)
                except ValueError as exc:
                    parser.error(str(exc))
                result = expand(store, seeds, 1000 if args.target is None else args.target,
                                workers=cfg.crawl_workers, global_interval=cfg.crawl_interval_seconds,
                                budget=cfg.crawl_batch_size, progress=lambda n, d, q: print(f"可检索 {n} 条。已推进第 {d} 层，共 {q} 次请求。",
                                                               flush=True))
                print(json.dumps(result, ensure_ascii=False))
            elif args.action == "dfs":
                seeds, hosts = seed_scope(cfg.web_sources, args.seed)
                visits = walk(store, seeds, hosts, Access(store, per_host=6, total=10),
                              renderer=render_dom if args.browser else None)
                print(json.dumps(visits, ensure_ascii=False, indent=2))
            else:
                # 栏目试采默认只取第一项，显式 --seed 可指定已登记域名下的栏目。
                seeds, _ = seed_scope(cfg.web_sources, args.seed)
                names = {row["url"]: row["name"] for row in cfg.web_sources}
                subset = [Source(names.get(url, urlsplit(url).hostname), url) for url in seeds]
                crawl(store, subset, Access(store))
            snapshot = AttachmentSnapshot.read(store)
            if args.action == "bfs":
                print(export_json(store, data_dir, snapshot=snapshot))
            print(export_report(store, data_dir, snapshot=snapshot))
        return
    if args.action in ATTACHMENT_ACTIONS:
        with mysql_lock(engine, "web"), exclusive_run(data_dir), closing(Store(engine)) as store:
            try:
                run_attachment_command(store, args, data_dir, cfg)
            except (OSError, ValueError) as exc:
                parser.error(str(exc))
        return
    if args.action == "import-pdf":
        if not args.phrase:
            parser.error("import-pdf 需要父通知地址")
        with mysql_lock(engine, "web"), exclusive_run(data_dir), closing(Store(engine)) as store:
            try:
                title, size = import_pdf(store, args.phrase, args.file)
            except ValueError as exc:
                parser.error(str(exc))
            print(f"{title}已入库，共 {size} 字符。")
            export_report(store, data_dir)
        return
    with closing(Store(engine)) as store:
        if args.action == "report":
            print(export_report(store, data_dir))
        elif args.phrase and args.phrase.strip():
            print(json.dumps(store.search(args.phrase), ensure_ascii=False, indent=2))
        else:
            parser.error("search 需要一个短语")


def run_attachment_command(store, args, folder, cfg):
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
    elif args.action == "fetch-external-attachments":
        summary = fetch_external_static_attachments(
            store, limit=args.limit, disk=DiskBudget.from_config(folder, cfg.limits), dry_run=args.dry_run,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        if args.dry_run:
            return
    elif args.action == "download-browser-batch":
        results = browser_downloads(
            store, args.limit, args.parent, spread=args.spread, origins=args.origin or None,
            disk=DiskBudget.from_config(folder, cfg.limits), workers=cfg.attachment_workers,
        )
        print(json.dumps(results, ensure_ascii=False, indent=2))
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
        print(f"{args.phrase}，{record['parse_status']}")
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
                print(f"{key}，{record['parse_status']}")
            except (OSError, ValueError) as exc:
                if len(work) == 1:
                    raise ValueError(str(exc)) from exc
                print(f"{key} 导入失败。{exc}")
    # 以上分支写库完成后再取清单，三个交付件复用同一批记录。预演分支已提前返回。
    snapshot = AttachmentSnapshot.read(store)
    if args.action in {"dedupe-attachments", "fetch-external-attachments", "download-browser-batch"}:
        print(write_export_request(store, folder, snapshot=snapshot)[0])
    print(export_report(store, folder, snapshot=snapshot))
    print(export_json(store, folder, snapshot=snapshot))
