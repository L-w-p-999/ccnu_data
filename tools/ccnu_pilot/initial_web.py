"""持续推进初始库的网页队列，并在每批请求结束后保存交付文件。"""

import json
import sqlite3
from time import monotonic
from urllib.parse import urlsplit

from .attachment_batch import write_export_request
from .bfs import expand, refresh_earlier_listings, requeue_transient_failures
from .browser_batch import DEFAULT_ATTACHMENT_WORKERS
from .disk_budget import DiskBudget, SpaceCheckError, SpaceLimit
from .export_json import export_json
from .initial_attachments import collect_attachments
from .initial_report import write_coverage
from .report import export_report

INITIAL_WORKERS = 12
INITIAL_GLOBAL_INTERVAL = 0.32


def collect_web(store, seeds, registry, folder, target, *, attachment_workers=DEFAULT_ATTACHMENT_WORKERS,
                attachments_only=False):
    """触及本批预算后直接续跑，直到可访问队列耗尽或达到空间预算。"""

    disk = DiskBudget(folder)
    disk.require(32 * 1024 ** 2)
    # 初始库会在采集中被查询。WAL 允许读者持有一致快照时继续写入，
    # 自动检查点和空间检查共同限制日志增长。
    store.db.execute("PRAGMA busy_timeout=30000")
    store.db.execute("PRAGMA journal_mode=WAL")
    store.db.execute("PRAGMA journal_size_limit=33554432")
    deferred = set()
    browser_rules = {}
    allowed_hosts = {urlsplit(url).hostname for url, _ in seeds}
    last_export = 0

    def publish(state, *, full=True):
        nonlocal last_export
        # 用同一个只读事务生成交付文件，清单和 JSON 对应同一数据库状态。
        # 附件长轮次补采期间仅刷新轻量覆盖报告（<1秒），避免每 10 分钟重复导出 400+ MiB 全库 JSON。
        disk.require(32 * 1024 ** 2)
        with store.db:
            store.db.execute("BEGIN")
            if full:
                print(export_json(store, folder, disk=disk), flush=True)
                print(export_report(store, folder), flush=True)
                print(write_export_request(store, folder)[0], flush=True)
            print(write_coverage(store, folder, registry, seeds, disk, state), flush=True)
        # 读者使用旧快照时，推迟收缩日志，不等待读者退出。
        store.db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
        last_export = monotonic()

    def progress(records, depth, requests):
        print(f"目前可检索 {records} 条。正在推进第 {depth} 层，本批已发出 {requests} 次请求。", flush=True)
        if monotonic() - last_export >= 180:
            publish("网页采集中")

    def attachment_progress():
        if monotonic() - last_export >= 300:
            publish("附件采集中", full=False)

    # 未指定目标条数时，以实际可访问队列和磁盘预算作为停止条件。
    target = target if target is not None else float("inf")
    disk.protect_database(store)
    if not attachments_only:
        refresh_earlier_listings(store)
        requeue_transient_failures(store, seeds)
        # 多个子域名可能共用物理服务器。全局节流限制合计访问频率，每站继续遵守串行和 robots 延迟。
        print(f"网页调度最多 {INITIAL_WORKERS} 个并行站点，全局最小请求间隔 {INITIAL_GLOBAL_INTERVAL:g} 秒。",
              flush=True)
        publish("网页采集中")
        while True:
            try:
                disk.protect_database(store)
                result = expand(store, seeds, target, workers=INITIAL_WORKERS,
                                global_interval=INITIAL_GLOBAL_INTERVAL, budget=2000,
                                max_per_host=None, max_depth=None, site_breadth=True,
                                skip_hosts=deferred, check_space=lambda: disk.protect_database(store),
                                progress=progress)
            except (sqlite3.OperationalError, SpaceLimit) as exc:
                if not isinstance(exc, SpaceLimit) and exc.sqlite_errorcode != sqlite3.SQLITE_FULL:
                    raise
                print(f"网页采集因空间预算结束。{exc}", flush=True)
                publish("网页采集达到空间预算")
                return
            deferred.update(result["deferred_hosts"])
            print(json.dumps(result, ensure_ascii=False), flush=True)
            publish("网页采集中")
            if result["records"] >= target:
                break
            # 每批结束就安排短暂连接故障的唯一一次重试。访问限制仍由停站表控制。
            recovered = requeue_transient_failures(store, seeds)
            deferred.difference_update(recovered)
            if result["requests"] < 2000:
                if not recovered:
                    break
                continue
            # 网页长批次之间处理一批附件，已发现的原件和解析结果也能随快照更新。
            try:
                collect_attachments(store, disk, attachment_progress, browser_rules, browser_batches=1,
                                    attachment_workers=attachment_workers, allowed_hosts=allowed_hosts)
            except SpaceLimit as exc:
                print(f"当前空间不足以处理附件批次。{exc}", flush=True)
            except SpaceCheckError as exc:
                print(f"本批附件因暂存空间核对失败而停止。{exc}", flush=True)
    state = "本轮采集结束"
    try:
        publish("附件采集中", full=not attachments_only)
        collect_attachments(store, disk, attachment_progress, browser_rules,
                            attachment_workers=attachment_workers, allowed_hosts=allowed_hosts)
    except SpaceCheckError as exc:
        # 浏览器无法核对空间时同样保存校验后的覆盖报告，保留单独的停机原因。
        print(f"附件采集因暂存空间核对失败而停止。{exc}", flush=True)
        state = "附件暂存空间核对失败"
    except (sqlite3.OperationalError, SpaceLimit) as exc:
        if not isinstance(exc, SpaceLimit) and exc.sqlite_errorcode != sqlite3.SQLITE_FULL:
            raise
        print(f"附件采集因空间预算结束。{exc}", flush=True)
        state = "附件采集达到空间预算"
    result = store.db.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok" or store.db.execute("PRAGMA foreign_key_check").fetchone():
        raise RuntimeError(f"SQLite 完整性校验异常。{result}")
    # FTS5 有独立的倒排索引校验命令，可发现普通数据库页检查未覆盖的问题。
    with store.db:
        store.db.execute("INSERT INTO fulltext(fulltext) VALUES('integrity-check')")
    publish(state + "，SQLite 完整性校验通过")
