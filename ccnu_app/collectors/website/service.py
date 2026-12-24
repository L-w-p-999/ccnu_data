"""官网采集入口。定时任务按批推进，手动初采持续处理网页和附件，两者共用同一把采集锁。"""

import json
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from urllib.parse import unquote, urlsplit

from ccnu_app.config import PipelineConfig, StorageLimits
from ccnu_app.core.runtime import exclusive_file
from ccnu_app.models import Article, ChannelDisabled, PullContext, Source
from ccnu_app.processing.cleaner import make_webpage_id
from ccnu_app.storage.database import mysql_lock

from .access import Access
from .attachment_batch import AttachmentSnapshot, missing_originals, write_export_request
from .attachment_formats import DOCUMENT_EXTENSIONS, MAX_DOCUMENT_BYTES, SUPPORTED_EXTENSIONS, file_extension
from .attachments import (
    CCNU_RETRYABLE_STATUSES,
    dedupe_local_attachments,
    fetch_attachment,
    is_ccnu_host,
    resolve_ccnu_target_url,
)
from .bfs import expand, requeue_transient_failures
from .browser_batch import browser_downloads
from .ccnu_download import CCNUDownloadClient
from .disk_budget import DiskBudget, SpaceCheckError, SpaceLimit
from .links import select_seeds
from .report import export_json, export_report, write_coverage
from .storage import Store


def exclusive_run(folder: Path):
    """保护同一采集工作目录中的临时文件和报告。跨机器写入由 MySQL 命名锁协调。"""
    folder.mkdir(parents=True, exist_ok=True)
    return exclusive_file(folder / ".crawl.lock", busy=SystemExit("此知识库已有采集进程。"))


def crawl_in_progress(work_dir: Path) -> bool:
    """查看本机采集工作目录的锁，避免误判其他项目的同名进程。"""
    if not (work_dir / ".crawl.lock").exists():
        return False
    try:
        with exclusive_run(work_dir):
            return False
    except SystemExit:
        # 文件可能在进程退出后仍存在，只有操作系统拒绝加锁才认为采集还在执行。
        return True


@dataclass
class WebsiteChannel:
    """一次定时任务推进一批官网页面，避免长期占用执行器。附件补采仍由完整的 crawl 任务处理。"""

    engine: object
    work_dir: Path
    web_sources: list[dict]
    limits: StorageLimits
    workers: int
    budget: int
    interval: float
    batch_size: int
    source = Source.WEB

    def pull(self, context: PullContext) -> Iterator[list[Article]]:
        seeds = select_seeds(self.web_sources)
        if not seeds:
            raise ChannelDisabled("sources.web 为空，跳过官网采集")
        folder = self.work_dir
        folder.mkdir(parents=True, exist_ok=True)
        disk = DiskBudget.from_config(folder, self.limits)
        with mysql_lock(self.engine, "web"), exclusive_run(folder), closing(Store(self.engine)) as store:
            context.progress("web:refresh")
            disk.protect_database(store)
            report = expand(store, seeds, float("inf"), workers=self.workers, budget=self.budget,
                            max_per_host=None, global_interval=self.interval, site_breadth=True,
                            max_depth=None, refresh_lists=True, check_space=lambda: disk.protect_database(store))
            transient = requeue_transient_failures(store, seeds)
            context.report.update(requests=report["requests"], deferred_hosts=len(report["deferred_hosts"]))
            if transient or report["deferred_hosts"]:
                context.report["partial"] = True
            context.progress("web:articles")
            yield from collected(store, context.since_us, self.batch_size)


def collected(store, since_us: int, batch_size: int):
    """按取回时间增量读官网正文。重读微秒边界，按文章主键去重。"""
    # 原始网页总量较大，首次加载也分批读取，避免驱动缓冲整库正文。
    since = max(0, since_us - 1) / 1_000_000
    last_key = b""
    while True:
        rows = store.db.execute("""
            SELECT d.url,d.title,d.body,d.source,d.published,p.retrieved,p.url_key
            FROM pages p JOIN web_documents d ON d.url_key=p.url_key AND d.url=p.url
            WHERE p.retrieved > %s OR (p.retrieved=%s AND p.url_key>%s)
            ORDER BY p.retrieved,p.url_key LIMIT %s
        """, (since, since, last_key, batch_size)).fetchall()
        if not rows:
            return
        since, last_key = rows[-1]["retrieved"], rows[-1]["url_key"]
        yield [Article(make_webpage_id(row["url"]), row["url"], row["title"], row["body"],
                       row["source"], row["published"] or "", source_time_us=int(row["retrieved"] * 1_000_000))
               for row in rows]


def initial_crawl(database, *, config: PipelineConfig, attachments_only: bool,
                  workers: int | None = None, target: int | None = None,
                  selected: list[str] | None = None) -> None:
    seeds = select_seeds(config.web_sources, selected)
    if not seeds:
        raise ValueError("sources.web 为空，无法执行官网初始采集")
    with mysql_lock(database, "web"), exclusive_run(config.web_work_dir), closing(Store(database)) as store:
        collect_web(store, seeds, config.web_work_dir, target, attachment_workers=workers, config=config,
                    attachments_only=attachments_only)


# 手动初采在每批请求完成后保存导出文件和覆盖报告，支持只补采附件。
def collect_web(store, seeds, folder, target, *, attachment_workers=None,
                attachments_only=False, config: PipelineConfig | None = None):
    """每轮沿用启动时的参数，避免读配置时恰逢文件更新导致批次大小和停止条件不一致。"""
    cfg = config or PipelineConfig()
    attachment_workers = attachment_workers or cfg.attachment_workers
    disk = DiskBudget.from_config(folder, cfg.limits)
    disk.require(32 * 1024 ** 2)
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
            # 快照只能在本次事务内使用。后续批次即使沿用同一 Store 也会重新查库。
            snapshot = AttachmentSnapshot.read(store)
            if full:
                print(export_json(store, folder, disk=disk, snapshot=snapshot), flush=True)
                print(export_report(store, folder, snapshot=snapshot), flush=True)
                print(write_export_request(store, folder, snapshot=snapshot)[0], flush=True)
            print(write_coverage(store, folder, seeds, disk, state, snapshot=snapshot), flush=True)
        # 读者使用旧快照时，推迟收缩日志，不等待读者退出。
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
        requeue_transient_failures(store, seeds)
        # 多个子域名可能共用物理服务器。全局节流限制合计访问频率，每站继续遵守串行和 robots 延迟。
        print(f"网页调度最多 {cfg.crawl_workers} 个并行站点，全局最小请求间隔 {cfg.crawl_interval_seconds:g} 秒。",
              flush=True)
        publish("网页采集中")
        while True:
            try:
                disk.protect_database(store)
                result = expand(store, seeds, target, workers=cfg.crawl_workers,
                                global_interval=cfg.crawl_interval_seconds, budget=cfg.crawl_batch_size,
                                max_per_host=None, max_depth=None, site_breadth=True,
                                skip_hosts=deferred, check_space=lambda: disk.protect_database(store),
                                progress=progress)
            except SpaceLimit as exc:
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
            if result["requests"] < cfg.crawl_batch_size:
                if not recovered:
                    break
                continue
            # 网页长批次之间处理一批附件，已发现的原件和解析结果也能随快照更新。
            try:
                collect_attachments(store, disk, attachment_progress, browser_rules, browser_batches=1,
                                    attachment_workers=attachment_workers, allowed_hosts=allowed_hosts,
                                    batch_size=cfg.attachment_batch_size)
            except SpaceLimit as exc:
                print(f"当前空间不足以处理附件批次。{exc}", flush=True)
            except SpaceCheckError as exc:
                print(f"本批附件因暂存空间核对失败而停止。{exc}", flush=True)
    state = "本轮采集结束"
    try:
        publish("附件采集中", full=not attachments_only)
        collect_attachments(store, disk, attachment_progress, browser_rules,
                            attachment_workers=attachment_workers, allowed_hosts=allowed_hosts,
                                    batch_size=cfg.attachment_batch_size)
    except SpaceCheckError as exc:
        # 浏览器无法核对空间时同样保存校验后的覆盖报告，保留单独的停机原因。
        print(f"附件采集因暂存空间核对失败而停止。{exc}", flush=True)
        state = "附件暂存空间核对失败"
    except SpaceLimit as exc:
        print(f"附件采集因空间预算结束。{exc}", flush=True)
        state = "附件采集达到空间预算"
    publish(state)


# 网页批次之间可限制附件批数，结束时继续处理剩余原件，并复用同一轮的浏览器访问规则。
def collect_attachments(store, disk, publish, browser_rules, *, browser_batches=None,
                        attachment_workers=PipelineConfig.attachment_workers, allowed_hosts=None,
                        batch_size=PipelineConfig.attachment_batch_size):
    """沿父通知下载普通附件，静态文件与内嵌 PDF 使用网页公开声明的文件地址。"""

    disk.protect_database(store)
    deduped = dedupe_local_attachments(store)
    if deduped["matched"]:
        print(
            f"本地去重复用已有原件 {deduped['matched']} 条"
            f"（同站 {deduped['same_host']}，跨站 {deduped['cross_host']}）。",
            flush=True,
        )
        publish()
    access = Access(store, per_host=float("inf"), max_bytes=MAX_DOCUMENT_BYTES)
    ccnu_client = None
    try:
        for item in missing_originals(store):
            url, parent = urlsplit(item["url"]), urlsplit(item["parent_url"])
            if parent.scheme != "https" or url.scheme not in {"http", "https"} or not url.hostname:
                continue
            same_host = url.netloc == parent.netloc
            official_host = allowed_hosts is not None and url.hostname in allowed_hosts
            campus_host = is_ccnu_host(parent.hostname) and is_ccnu_host(url.hostname)
            filename = unquote(url.path.rsplit("/", 1)[-1])
            ext = file_extension(filename)
            # 早期版本的编码错误发生在保存原件之前。新解析器处理后可补取该原件。
            encoding_failed = ("surrogates not allowed" in item["status"]
                               or "'ascii' codec can't encode" in item["status"])
            ccnu_target = (
                resolve_ccnu_target_url(item) is not None
                and (item["status"] in CCNU_RETRYABLE_STATUSES or encoding_failed)
            )
            embedded = same_host and url.scheme == "https" and item["name"] == "页面内嵌 PDF" and (
                item["status"] == "内嵌 PDF 待验证" or encoding_failed
            )
            static = (
                (same_host or official_host or campus_host)
                and not url.query
                and ext in SUPPORTED_EXTENSIONS
                and (
                    item["status"] in {"待正式下载渠道", "点击后未收到文件"}
                    or encoding_failed
                    or (item["status"] == "响应超出大小预算" and ext in DOCUMENT_EXTENSIONS)
                )
            )
            if not (ccnu_target or embedded or static):
                continue
            if not ccnu_target and store.is_paused(url.hostname):
                continue
            # 浏览器可能直接预览 PDF。官网已经公开文件地址时，按正常文件请求保存原件。
            disk.protect_database(store)
            if ccnu_target and ccnu_client is None:
                ccnu_client = CCNUDownloadClient()
            result = fetch_attachment(
                store, item["attachment_id"], access, item=item, filename=filename,
                allowed_hosts=allowed_hosts if static else None,
                download_client=ccnu_client if ccnu_target else None,
                staging_dir=disk.folder if ccnu_target else None,
                allow_http=bool(static and campus_host and not official_host),
                allow_ccnu_subdomains=bool(static and campus_host),
            )
            print(f"官网文件 {result['attachment_id']} {result['status']}", flush=True)
            publish()
    finally:
        if ccnu_client is not None:
            ccnu_client.close()

    batch = 0
    # 网页批次间穿插附件下载。集中补附件时放大单批容量以减少浏览器冷启，单站访问间隔仍由浏览器保持。
    limit, workers = batch_size, attachment_workers
    if browser_batches is not None:
        limit, workers = min(36, limit), min(3, workers)
    print(f"附件浏览器调度最多 {workers} 个并行站点，每批最多 {limit} 项。", flush=True)
    while browser_batches is None or batch < browser_batches:
        batch_started = monotonic()
        disk.protect_database(store)
        results = browser_downloads(store, limit, disk=disk, rules_cache=browser_rules, workers=workers)
        if not results:
            break
        batch += 1
        saved = sum(item["status"].startswith("原件已保存") for item in results)
        missing = sum("不存在" in item["status"] or "获取错误" in item["status"] or "无效" in item["status"]
                      for item in results)
        # 只有浏览器明确记录的 429 和超时计入指标，保留实际保存原件数作为吞吐口径。
        limited = sum(item["status"] == "HTTP 429" for item in results)
        timeouts = sum("超时" in item["status"] for item in results)
        elapsed = monotonic() - batch_started
        print(f"本批附件处理 {len(results)} 项，保存原件 {saved} 份，官网缺失/失效 {missing} 项。"
              f"耗时 {elapsed:.1f} 秒，HTTP 429 {limited} 项，标记超时 {timeouts} 项。", flush=True)
        publish()
    final_deduped = dedupe_local_attachments(store)
    if final_deduped["matched"]:
        print(
            f"补采收尾本地复用原件 {final_deduped['matched']} 条"
            f"（同站 {final_deduped['same_host']}，跨站 {final_deduped['cross_host']}）。",
            flush=True,
        )
        publish()
