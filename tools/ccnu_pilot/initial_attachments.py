"""分批获取初始库中同源、公开的附件和内嵌 PDF。"""

from time import monotonic
from urllib.parse import unquote, urlsplit

from .access import Access
from .attachment_batch import missing_originals
from .attachment_formats import (
    DOCUMENT_EXTENSIONS, MAX_DOCUMENT_BYTES, SUPPORTED_EXTENSIONS, file_extension,
)
from .attachments import (
    CCNU_RETRYABLE_STATUSES, dedupe_local_attachments, fetch_attachment, is_ccnu_host,
    resolve_ccnu_target_url,
)
from .browser_batch import DEFAULT_ATTACHMENT_WORKERS, browser_downloads
from .ccnu_download import CCNUDownloadClient


def collect_attachments(store, disk, publish, browser_rules, *, browser_batches=None,
                        attachment_workers=DEFAULT_ATTACHMENT_WORKERS, allowed_hosts=None):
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
    limit, workers = (180, attachment_workers) if browser_batches is None else (36, min(3, attachment_workers))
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
