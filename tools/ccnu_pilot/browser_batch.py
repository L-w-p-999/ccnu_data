"""通过父通知中的可见链接限速批量接收附件。"""

import json
import os
import subprocess
import tempfile
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from .access import PAUSE_REASONS, classify, send_http
from .attachment_batch import missing_originals
from .attachment_formats import (
    IMAGE_EXTENSIONS, MAX_ATTACHMENT_BYTES, MAX_DOCUMENT_BYTES,
    detect_supported_extension, extract_legacy_word_batch, is_legacy_binary_doc,
    looks_like_document_item,
)
from .attachments import (
    CCNU_RETRYABLE_STATUSES, commit_prepared_attachment, fetch_attachment, is_ccnu_host,
    prepare_attachment_import, read_local_file, resolve_ccnu_target_url,
)
from .ccnu_download import CCNUDownloadClient
from .disk_budget import GIB, SpaceCheckError, SpaceLimit
from .robots import Robots

DEFAULT_ATTACHMENT_WORKERS = 4
MAX_ATTACHMENT_WORKERS = 6
DEFAULT_MAX_WORKERS_PER_ORIGIN = 3
MIN_TASKS_PER_SHARD = 4
MAX_BATCH_LIMIT = 180
DEFAULT_PARSE_WORKERS = min(6, os.cpu_count() or 4)
STAGING_LIMIT = "浏览器暂存达到空间预算"
STAGING_CHECK_FAILED = "浏览器暂存无法核对"
RETRYABLE_BROWSER_STATUSES = {
    "点击后未收到文件",
    "无法打开父通知",
    "通知中找不到原附件链接",
    "原件下载超时",
    "原件保存超时",
}
TERMINAL_ATTACHMENT_STATUSES = {
    "HTTP 400",
    "HTTP 404",
    "HTTP 410",
    "官网返回空文件",
    "响应超出大小预算",
    "原件超过 32 MiB 上限",
    "原件超过 128 MiB 上限",
    "官网无效附件链接",
    "官网文件不存在或获取错误",
    "官网文件不存在（HTTP 400）",
    "官网文件不存在（HTTP 404）",
    "官网文件不存在（HTTP 410）",
    "父通知不存在（HTTP 404）",
    "父通知不存在（HTTP 410）",
}
NEWLY_SUPPORTED_UNSUPPORTED_STATUSES = {
    f"原件未保存（暂不支持的文件类型 {ext}）" for ext in (IMAGE_EXTENSIONS | {".wps"})
}
UPGRADED_OVERSIZE_STATUSES = {
    "下载来源或大小有异常",
    "响应超出大小预算",
    "原件超过 32 MiB 上限",
}


def _is_transient_robots(status):
    return bool(status) and (
        "连接异常" in status
        or any(f"HTTP {code}" in status for code in range(500, 600))
    )


def _is_retryable_status(status):
    return (
        status in RETRYABLE_BROWSER_STATUSES
        or _is_transient_robots(status)
        or status.startswith("原件未保存（文件类型与附件名不符")
        or status.startswith("官网文件响应异常（HTTP 5")
    )


def _is_upgraded_status(item, status):
    if status in NEWLY_SUPPORTED_UNSUPPORTED_STATUSES:
        return True
    if status in UPGRADED_OVERSIZE_STATUSES and looks_like_document_item(item["name"], item["url"]):
        return True
    return False


def requeue_attachments(store, *, origins=None, include_paused=False, include_retryable=False,
                        include_upgraded=False, unpause_hosts=None, dry_run=False):
    """按复核范围清理误判停站、可重试失败或因能力升级已可恢复的记录，保留已有原件和确认失效条目。"""

    with store.db:
        store.db.execute("""CREATE TABLE IF NOT EXISTS browser_attachment_attempts (
            attachment_id TEXT PRIMARY KEY, origin TEXT NOT NULL, status TEXT NOT NULL,
            paused INTEGER NOT NULL
        )""")
    origin_filter = set(origins) if origins else None
    missing_by_id = {item["attachment_id"]: item for item in missing_originals(store)}
    attempts = store.rows("SELECT attachment_id, origin, status, paused FROM browser_attachment_attempts")
    attempts_by_id = {row["attachment_id"]: row for row in attempts}

    paused_ids = []
    paused_origins = set()
    retryable_ids = []
    upgraded_ids = []
    seen_ids = set()
    for row in attempts:
        aid = row["attachment_id"]
        if aid not in missing_by_id:
            continue
        if origin_filter is not None and row["origin"] not in origin_filter:
            continue
        item = missing_by_id[aid]
        if include_paused and row["paused"] == 1:
            paused_ids.append(aid)
            paused_origins.add(row["origin"])
            seen_ids.add(aid)
        elif include_retryable and row["paused"] == 0 and _is_retryable_status(row["status"]):
            retryable_ids.append(aid)
            seen_ids.add(aid)
        elif include_upgraded and row["paused"] == 0 and _is_upgraded_status(item, row["status"]):
            upgraded_ids.append(aid)
            seen_ids.add(aid)

    # 静态直链下载的“响应超出大小预算”或新增支持后缀可能不在 browser_attachment_attempts 中，一并纳入升级重排。
    if include_upgraded or include_retryable:
        for aid, item in missing_by_id.items():
            if aid in seen_ids or aid in attempts_by_id:
                continue
            parts = urlsplit(item["parent_url"])
            origin = f"{parts.scheme}://{parts.netloc}"
            if origin_filter is not None and origin not in origin_filter:
                continue
            status = item.get("status", "")
            if include_retryable and _is_retryable_status(status):
                retryable_ids.append(aid)
                seen_ids.add(aid)
            elif include_upgraded and _is_upgraded_status(item, status):
                upgraded_ids.append(aid)
                seen_ids.add(aid)

    existing_pauses = {row["host"] for row in store.pauses()}
    hosts_to_unpause = sorted(set(unpause_hosts or ()) & existing_pauses)

    if not dry_run:
        target_ids = paused_ids + retryable_ids + upgraded_ids
        with store.db:
            for aid in target_ids:
                item = missing_by_id[aid]
                store.db.execute("DELETE FROM browser_attachment_attempts WHERE attachment_id=?", (aid,))
                store.db.execute(
                    "UPDATE attachment_links SET status='待正式下载渠道' WHERE parent_url=? AND url=?",
                    (item["parent_url"], item["url"]),
                )
            for host in hosts_to_unpause:
                store.db.execute("DELETE FROM host_pauses WHERE host=?", (host,))
    return {
        "dry_run": dry_run,
        "unpaused_origins": sorted(paused_origins),
        "cleared_paused_attempts": len(paused_ids),
        "cleared_retryable_attempts": len(retryable_ids),
        "cleared_upgraded_attempts": len(upgraded_ids),
        "unpaused_hosts": hosts_to_unpause,
    }


def _split_origin_tasks(tasks, shards):
    """按父通知尽量均衡地将单站任务切分为多个分片，减少同一通知页在不同浏览器重复加载。"""

    if shards <= 1 or len(tasks) <= 1:
        return [list(tasks)]
    by_parent = []
    index = {}
    for task in tasks:
        parent = task["parent_url"]
        if parent not in index:
            index[parent] = len(by_parent)
            by_parent.append([])
        by_parent[index[parent]].append(task)
    if len(by_parent) >= shards:
        # 保留大致顺序的同时采用最小桶优先（LPT），使各分片任务数接近且同父页集中于同一分片。
        buckets = [[] for _ in range(shards)]
        ordered = sorted(enumerate(by_parent), key=lambda pair: (-len(pair[1]), pair[0]))
        for _, group in ordered:
            target = min(buckets, key=len)
            target.extend(group)
        return [bucket for bucket in buckets if bucket]
    # 单个巨型父页包含大量附件时直接按条均分，各分片仍使用独立浏览器上下文与暂存目录。
    size = (len(tasks) + shards - 1) // shards
    return [list(tasks[start:start + size]) for start in range(0, len(tasks), size)]


def _allocate_origin_shards(entries, workers, max_per_origin):
    """当剩余站点数少于并发槽位时，将无严格 Crawl-delay 的大站按剩余量拆分为 2~3 个分片。"""

    counts = {entry["origin"]: 1 for entry in entries}
    if max_per_origin <= 1 or len(entries) >= workers:
        return counts
    while sum(counts.values()) < workers:
        best = None
        best_load = 0.0
        for entry in entries:
            origin = entry["origin"]
            current = counts[origin]
            if current >= max_per_origin or entry["interval"] > 2000:
                continue
            if len(entry["approved"]) < (current + 1) * MIN_TASKS_PER_SHARD:
                continue
            load = len(entry["approved"]) / current
            if load > best_load:
                best_load = load
                best = origin
        if best is None:
            break
        counts[best] += 1
    return counts


def browser_downloads(store, limit, parent=None, spread=False, *, disk=None, rules_cache=None, workers=1,
                      origins=None, max_per_origin=DEFAULT_MAX_WORKERS_PER_ORIGIN):
    """按官网公开页面尝试下载。已保存、已尝试和已暂停的任务均保留状态。"""

    if not 1 <= limit <= MAX_BATCH_LIMIT:
        raise ValueError(f"每轮附件数量须在 1 到 {MAX_BATCH_LIMIT} 之间")
    if not 1 <= workers <= MAX_ATTACHMENT_WORKERS:
        raise ValueError(f"附件并行站点数须在 1 到 {MAX_ATTACHMENT_WORKERS} 之间")
    if not 1 <= max_per_origin <= MAX_ATTACHMENT_WORKERS:
        raise ValueError(f"单站并发分片数须在 1 到 {MAX_ATTACHMENT_WORKERS} 之间")
    with store.db:
        store.db.execute("""CREATE TABLE IF NOT EXISTS browser_attachment_attempts (
            attachment_id TEXT PRIMARY KEY, origin TEXT NOT NULL, status TEXT NOT NULL,
            paused INTEGER NOT NULL
        )""")
    attempted = {row["attachment_id"] for row in store.rows("SELECT attachment_id FROM browser_attachment_attempts")}
    paused = {row["origin"] for row in store.rows("SELECT origin FROM browser_attachment_attempts WHERE paused=1")}
    if spread or disk is not None:
        # 抽样时沿用网页采集记录的停站结果，避免对受限主机开启新访问。
        paused.update(f"https://{row['host']}" for row in store.pauses())
    origin_filter = set(origins) if origins else None
    ccnu_items = []
    groups = defaultdict(list)
    for item in missing_originals(store):
        if parent and item["parent_url"] != parent:
            continue
        parts = urlsplit(item["parent_url"])
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin_filter is not None and origin not in origin_filter:
            continue
        target = urlsplit(item["url"])
        if (item["attachment_id"] in attempted or parts.scheme != "https"
            or item.get("status") in TERMINAL_ATTACHMENT_STATUSES
            or target.scheme not in {"http", "https"} or not parts.hostname):
            continue
        if (resolve_ccnu_target_url(item) is not None
            and item.get("status") in CCNU_RETRYABLE_STATUSES):
            ccnu_items.append((origin, item))
            continue
        same_host = target.netloc == parts.netloc
        cross_subdomain = (
            not same_host
            and is_ccnu_host(parts.hostname)
            and is_ccnu_host(target.hostname)
        )
        target_origin = f"https://{target.netloc}" if target.hostname else ""
        if (origin in paused or target_origin in paused
            or (target.hostname and store.is_paused(target.hostname))
            or not (same_host or cross_subdomain)):
            continue
        if disk is not None and item["name"] == "页面内嵌 PDF":
            # 内嵌 PDF 走已登记的文件地址，不应交给仅处理可见锚点的浏览器流程。
            continue
        groups[origin].append(item)
    results = []
    if ccnu_items:
        with CCNUDownloadClient() as active:
            for origin, item in ccnu_items[:limit]:
                if disk:
                    disk.protect_database(store)
                outcome = fetch_attachment(
                    store, item["attachment_id"], None, item=item, download_client=active,
                    staging_dir=disk.folder if disk else None,
                )
                status = (
                    "原件已保存，" + outcome["status"]
                    if "version" in outcome
                    else outcome["status"]
                )
                _record(store, item, origin, status, False)
                results.append({"attachment_id": item["attachment_id"], "status": status})
        limit -= len(results)
        if limit <= 0 or not groups:
            return results
    if not groups:
        return results
    selected = []
    if disk:
        # 接近空间预算时缩小下载批次。另预留 SQLite 日志和每并发浏览器一份最大文档的空间。
        reserve_overhead = (3 + 2 * workers) * MAX_DOCUMENT_BYTES
        available = disk.remaining() - GIB - 2 * MAX_DOCUMENT_BYTES
        capacity = (available - reserve_overhead) // MAX_ATTACHMENT_BYTES
        if capacity <= 0:
            workers = 1
            disk.require(GIB + 4 * MAX_DOCUMENT_BYTES)
            capacity = 1
        limit = min(limit, capacity)
        workers = min(workers, limit)
    remaining = limit
    quotas = {}
    if spread:
        # 跨站轮流取样，每站从不同通知先选一份，避免同一篇通知占满名额。
        candidates = {}
        for origin, tasks in groups.items():
            distinct = {}
            for item in tasks:
                distinct.setdefault(item["parent_url"], item)
            candidates[origin] = deque(distinct.values())
        groups.clear()
        while any(candidates.values()) and sum(quotas.values()) < limit:
            for origin, queue in candidates.items():
                if queue:
                    groups[origin].append(queue.popleft())
                    quotas[origin] = quotas.get(origin, 0) + 1
                if sum(quotas.values()) >= limit:
                    break
    # 初始库为每个浏览器准备约两组站点任务。一个站点慢下来时，其他浏览器仍可领取下一站。
    # 剩余站点数少于并发数时，允许对无慢速 Crawl-delay 的大站按父页拆分为最多 max_per_origin 个并发分片。
    allow_sharding = bool(disk and not spread and len(groups) < workers and max_per_origin > 1)
    effective_workers = max(1, min(workers, len(groups)))
    site_count = min(max(len(groups), effective_workers), 2 * effective_workers) if disk and not spread else effective_workers
    site_quota = (limit + site_count - 1) // site_count
    max_site_quota = limit if allow_sharding else (limit + effective_workers - 1) // effective_workers
    batch_robots_cache = {}
    def _cached_robots(site_origin):
        if site_origin in batch_robots_cache:
            return batch_robots_cache[site_origin]
        if rules_cache is not None:
            if site_origin not in rules_cache:
                site_rules, site_status = _read_robots(store, site_origin)
                # 短暂断网或 5xx 不能写入永久缓存与停站表，避免休眠/波动一次锁死整批站点。
                if site_rules is not None or not _is_transient_robots(site_status):
                    rules_cache[site_origin] = (site_rules, site_status)
            else:
                site_rules, site_status = rules_cache[site_origin]
        else:
            site_rules, site_status = _read_robots(store, site_origin)
        batch_robots_cache[site_origin] = (site_rules, site_status)
        return site_rules, site_status

    approved_entries = []
    overflow = []
    transient_robots = 0
    for origin, tasks in groups.items():
        if not allow_sharding and not remaining:
            break
        rules, status = _cached_robots(origin)
        if rules is None and _is_transient_robots(status):
            transient_robots += 1
            if transient_robots >= 3:
                break
            continue
        approved = []
        for item in tasks:
            parent_parts = urlsplit(item["parent_url"])
            target_parts = urlsplit(item["url"])
            parent_path = parent_parts.path + (f"?{parent_parts.query}" if parent_parts.query else "")
            target_path = target_parts.path + (f"?{target_parts.query}" if target_parts.query else "")
            if not (rules and rules.allows(parent_path)):
                reason = status or "robots 禁止"
                _record(store, item, origin, reason, not rules)
                results.append({"attachment_id": item["attachment_id"], "status": reason})
                if not rules:
                    break
                continue
            if target_parts.netloc == parent_parts.netloc:
                if rules.allows(target_path):
                    if len(approved) < max_site_quota:
                        approved.append(item)
                    continue
                reason = status or "robots 禁止"
                _record(store, item, origin, reason, False)
                results.append({"attachment_id": item["attachment_id"], "status": reason})
                continue
            # 校内跨子域名附件额外核对目标子域名的 robots 规则，但不因目标子域异常误停父站。
            target_origin = f"https://{target_parts.netloc}"
            target_rules, target_status = _cached_robots(target_origin)
            if target_rules and target_rules.allows(target_path):
                if len(approved) < max_site_quota:
                    approved.append(item)
                continue
            reason = target_status or "robots 禁止"
            _record(store, item, origin, reason, False)
            results.append({"attachment_id": item["attachment_id"], "status": reason})
        if not approved:
            continue
        interval = int(max(2, rules.delay) * 1000)
        if allow_sharding:
            approved_entries.append({"origin": origin, "approved": approved, "interval": interval})
            continue
        scheduled = approved[:min(remaining, site_quota)]
        if scheduled:
            group = {"origin": origin, "tasks": scheduled, "interval": interval}
            selected.append(group)
            remaining -= len(scheduled)
            if len(approved) > len(scheduled):
                overflow.append((group, approved[len(scheduled):]))
    if allow_sharding and approved_entries:
        shard_counts = _allocate_origin_shards(approved_entries, workers, max_per_origin)
        total_shards = sum(shard_counts.values())
        per_shard_quota = (limit + total_shards - 1) // total_shards
        allocated = []
        for entry in approved_entries:
            if not remaining:
                break
            target_quota = shard_counts[entry["origin"]] * per_shard_quota
            scheduled = list(entry["approved"][:min(remaining, target_quota)])
            if scheduled:
                allocated.append((entry, scheduled))
                remaining -= len(scheduled)
                if len(entry["approved"]) > len(scheduled):
                    overflow.append((scheduled, entry["approved"][len(scheduled):]))
        for scheduled, extra in overflow:
            if not remaining:
                break
            take = extra[:remaining]
            scheduled.extend(take)
            remaining -= len(take)
        for entry, scheduled in allocated:
            desired = min(shard_counts[entry["origin"]], max(1, len(scheduled) // MIN_TASKS_PER_SHARD))
            for chunk in _split_origin_tasks(scheduled, desired):
                selected.append({"origin": entry["origin"], "tasks": chunk, "interval": entry["interval"]})
    else:
        # 候选站点不足或被 robots 排除时，用已核验站点补足名额，每站仍受原有份额上限约束。
        for group, extra in overflow:
            if not remaining:
                break
            scheduled = extra[:remaining]
            group["tasks"].extend(scheduled)
            remaining -= len(scheduled)
    if selected:
        results.extend(_run_browser(store, selected, limit, disk=disk, workers=workers))
    elif transient_robots and disk is not None:
        # 整批仅因短暂断网未取到 robots，稍候再由外层循环续跑，避免误以为队列已清空。
        time.sleep(20)
        return [{"attachment_id": "", "status": "robots 连接短暂异常，等待重试"}]
    return results


def _read_robots(store, origin):
    """核对站点当前 robots 规则和最低访问间隔，浏览器继续遵守同一规则。"""

    interval = store.last_request() + 2 - time.time()
    if interval > 0:
        time.sleep(interval)
    url = origin + "/robots.txt"
    host = urlsplit(origin).hostname
    ident = store.record_request(host, url)
    response = send_http(url, max_bytes=100_000)
    state = classify(response, max_bytes=100_000)
    pause = (host, url, state, response.retry_after) if state in PAUSE_REASONS else None
    store.record_response(ident, response.code, state, pause)
    if response.code in {404, 410}:
        return Robots(""), None
    if state == "正常" and "html" not in response.content_type:
        rules = Robots(response.text)
        if rules.delay <= 60:
            return rules, None
    return None, f"robots 需复核（{state}）"


def _run_browser(store, groups, limit, *, disk=None, workers=1):
    script = Path(__file__).with_name("page_download_batch.cjs")
    allowed = {task["attachment_id"]: (group["origin"], task) for group in groups for task in group["tasks"]}
    active_workers = max(1, min(workers, len(groups)))
    headroom = active_workers * MAX_DOCUMENT_BYTES
    budget = limit * MAX_ATTACHMENT_BYTES + (3 + 2 * workers) * MAX_DOCUMENT_BYTES
    if disk:
        disk.require(budget)
    with tempfile.TemporaryDirectory(prefix="ccnu-browser-batch-", dir=disk.folder if disk else None) as directory:
        env = os.environ.copy()
        if disk:
            # 浏览器下载、浏览器配置文件和另存副本均放在同一受控数据卷。
            env.update(TMP=directory, TEMP=directory, TMPDIR=directory)
        browser_started = time.monotonic()
        try:
            result = subprocess.run(
                ["node", str(script)], input=json.dumps({
                    "groups": groups, "destination": directory,
                    "workers": workers,
                    "maxDocBytes": MAX_DOCUMENT_BYTES,
                    "stagingBudget": budget if disk else None,
                    "reserveBytes": disk.reserve if disk else None,
                    "headroomBytes": headroom if disk else None,
                }),
                encoding="utf-8", capture_output=True, timeout=limit * 45 + 90,
                env=env,
            )
            output = result.stdout
            problem = result.stderr if result.returncode else ""
        except subprocess.TimeoutExpired as exc:
            # Windows 在超时时仍会返回已接收的 stdout。仍可回收已完成的下载。
            output = exc.stdout or b""
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            problem = "浏览器批次超时，已完成的下载仍会导入。"
        browser_finished = time.monotonic()
        records = []
        space_status = None
        space_detail = ""
        parsed_rows = []
        # 浏览器即使中途异常也可能已经收到部分文件。先汇总结果，再并行提取与单事务落库。
        for line in output.splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            if isinstance(row.get("spaceStatus"), str):
                # Node 在整批退出时发出汇总，附带原始文件系统错误。
                space_status = row["spaceStatus"]
                detail = row.get("spaceDetail")
                space_detail = detail if isinstance(detail, str) else ""
                continue
            key = row.get("attachment_id")
            status = row.get("status")
            if not isinstance(key, str) or key not in allowed or not isinstance(status, str):
                continue
            if status in {STAGING_LIMIT, STAGING_CHECK_FAILED}:
                space_status = status
                continue
            parsed_rows.append((key, row))

        # 1. 读取已下载文件并筛选需交由 Node 批量解析的旧版二进制 .doc。
        downloaded_blobs = {}
        download_errors = {}
        legacy_doc_entries = []
        staged_paths = []
        for key, row in parsed_rows:
            if row.get("status") != "已下载":
                continue
            staged = Path(directory) / key
            staged_paths.append(staged)
            try:
                data = read_local_file(staged)
            except OSError as exc:
                download_errors[key] = f"原件未保存（{exc}）"
                continue
            downloaded_blobs[key] = data
            detected = detect_supported_extension(data)
            if detected == ".doc" and is_legacy_binary_doc(".doc", data):
                legacy_doc_entries.append((key, staged))

        # 2. 单次启动 Node 批量提取本批全部旧版 .doc，随后立即清理暂存文件释放磁盘。
        pre_extracted_docs = extract_legacy_word_batch(legacy_doc_entries)
        for staged in staged_paths:
            staged.unlink(missing_ok=True)

        # 3. 使用线程池并行完成格式校验、SHA-256 与 PDF/Office 正文提取。
        prepared_map = {}

        def _prepare_one(key, row):
            _, task = allowed[key]
            return prepare_attachment_import(
                key,
                downloaded_blobs[key],
                item=task,
                filename=row.get("filename"),
                pre_extracted=pre_extracted_docs.get(key),
            )

        download_jobs = [(key, row) for key, row in parsed_rows if key in downloaded_blobs]
        if download_jobs:
            parse_workers = max(1, min(DEFAULT_PARSE_WORKERS, len(download_jobs)))
            with ThreadPoolExecutor(max_workers=parse_workers) as pool:
                futures = {key: pool.submit(_prepare_one, key, row) for key, row in download_jobs}
                for key, future in futures.items():
                    try:
                        prepared_map[key] = future.result()
                    except (OSError, ValueError) as exc:
                        download_errors[key] = f"原件未保存（{exc}）"

        # 4. 单次核对数据库空间并在同一个 SQLite 事务中批量写入原件、索引与状态记录。
        if parsed_rows:
            if disk and prepared_map:
                disk.protect_database(store)
            with store.db:
                for key, row in parsed_rows:
                    origin, task = allowed[key]
                    status = row.get("status")
                    if status == "已下载":
                        if key in prepared_map:
                            record = commit_prepared_attachment(
                                store,
                                prepared_map[key],
                                acquisition="官网通知页浏览器下载",
                                commit=False,
                            )
                            status = "原件已保存，" + record["parse_status"]
                        else:
                            status = download_errors.get(key, "原件未保存（未知错误）")
                    # 旧版浏览器在找不到父通知或附件链接时省略 stop。显式停站状态也应保留。
                    # 跨子域名附件命中验证码/403 仅记录本条状态，不误停父站或目标站的同源增量采集；HTTP 429 仍停目标站。
                    is_cross = urlsplit(task["url"]).netloc != urlsplit(task["parent_url"]).netloc
                    hit_stop = row.get("stop") is True or status in PAUSE_REASONS | {"需要官网验证码", "官网限制访问"}
                    if is_cross:
                        if status == "HTTP 429":
                            record_origin = f"https://{urlsplit(task['url']).netloc}"
                            paused = True
                        else:
                            record_origin = origin
                            paused = False
                    else:
                        record_origin = origin
                        paused = hit_stop
                    _record(store, task, record_origin, status, paused, commit=False)
                    records.append({"attachment_id": key, "status": status})
        if disk:
            unique_origins = len({group["origin"] for group in groups})
            shard_note = f"（{len(groups)} 个并发分片）" if len(groups) > unique_origins else ""
            print(f"本批调度 {unique_origins} 个站点{shard_note}，{min(workers, len(groups))} 个浏览器，"
                  f"浏览器阶段 {browser_finished - browser_started:.1f} 秒，"
                  f"结果处理与入库 {time.monotonic() - browser_finished:.1f} 秒。", flush=True)
        if problem:
            print("浏览器任务中止。", problem.strip()[:350])
        if space_status == STAGING_CHECK_FAILED:
            message = f"{space_status}。{space_detail}" if space_detail else space_status
            raise SpaceCheckError(message)
        if space_status:
            raise SpaceLimit(space_status)
        return records


def _record(store, item, origin, status, paused, *, commit=True):
    def _write():
        store.db.execute("INSERT OR REPLACE INTO browser_attachment_attempts VALUES(?,?,?,?)",
                         (item["attachment_id"], origin, status, paused))
        store.db.execute(
            "UPDATE attachment_links SET status=? WHERE parent_url=? AND url=?",
            (status, item["parent_url"], item["url"]),
        )

    if commit:
        with store.db:
            _write()
    else:
        _write()
