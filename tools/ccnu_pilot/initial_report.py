"""按官网台账和持久化队列生成初始库覆盖报告。"""

from collections import Counter
from datetime import datetime, timedelta, timezone
import shutil
from urllib.parse import urlsplit

from .attachment_batch import missing_originals
from .attachments import is_ccnu_host
from .bfs import document_count
from .disk_budget import GIB


def write_coverage(store, folder, registry, seeds, disk, state):
    """同一快照内报告站点与附件缺口，保留官网地址供复核。"""

    db = store.db
    sources = {urlsplit(url).hostname for url, _ in seeds}
    domains = {row["host"]: row for row in store.rows("""
        SELECT host, SUM(status='待采') AS pending, COUNT(*) AS found,
               SUM(status IN ('已展开栏目','已展开站点地图','已入库','复用已收录','已有附件入口',
                              '正文重复或不足')) AS read
        FROM bfs_jobs GROUP BY host
    """)}
    documents = Counter(urlsplit(row[0]).hostname for row in db.execute("SELECT url FROM documents"))
    pending_files = missing_originals(store)
    file_statuses = Counter(item["status"] for item in pending_files)
    paused = {row["host"]: row["status"] for row in store.pauses()}
    total_files = db.execute("SELECT COUNT(*) FROM attachment_links").fetchone()[0]
    pending = sum(row["pending"] for host, row in domains.items() if host in sources)
    deferred = sum(row["pending"] for host, row in domains.items() if host in paused and host in sources)
    total_records = document_count(store)
    timestamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        "# 华师官网初始数据库覆盖报告", "",
        f"快照时间 {timestamp}（北京时间）。运行状态为{state}。", "",
        f"SQLite 中有 {total_records:,} 条可检索记录，含 {documents.total():,} 篇网页，"
        f"覆盖 {len(documents)} 个有正文入库的主机。",
        f"本轮纳入官网台账中的 {len(seeds)} 个去重入口、{len(sources)} 个主机。"
        f"范围内已登记但仍在队列的网页地址有 {pending:,} 个，其中 {deferred:,} 个来自暂停主机。",
        f"附件登记 {total_files:,} 条，已取得原件 {total_files - len(pending_files):,} 条，"
        f"待取得 {len(pending_files):,} 条。",
        f"数据库占用 {(folder / 'pilot.sqlite3').stat().st_size / GIB:.3f} GiB。"
        f"采集目录预算 {disk.limit / GIB:g} GiB，磁盘当前可用 {shutil.disk_usage(folder).free / GIB:.1f} GiB，"
        f"预留空间 {disk.reserve / GIB:g} GiB。", "",
        "## 各官网主机", "",
        "| 主机 | 已发现地址 | 已读取网页或地图 | 已入库网页 | 待采 | 访问状态 |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for host in sorted(sources):
        row = domains.get(host, {})
        lines.append(f"| {host} | {row.get('found', 0)} | {row.get('read', 0)} | "
                     f"{documents[host]} | {row.get('pending', 0)} | {paused.get(host, '')} |")

    lines.extend(["", "## 官网台账里的其他入口", ""])
    for row in registry:
        url = row["suggested_url"]
        parts = urlsplit(url)
        if (row["use"] == "公开内容入口" and parts.hostname in sources
            and not parts.fragment and not parts.query):
            continue
        if row["use"] == "公开内容入口":
            reason = "页面路由依赖脚本" if parts.fragment else "入口在本轮官网域名或路径范围之外"
        else:
            reason = f"{row['use']}，{row['status']}"
        address = url or row.get("original_url", "")
        link = f"[官网入口]({address})" if address.startswith(("http://", "https://")) else ""
        lines.append(f"- {row['name']}，{reason}。{link}")

    outcomes = store.rows("""SELECT status,COUNT(*) AS count FROM bfs_jobs GROUP BY status
                             ORDER BY count DESC,status""")
    lines.extend(["", "## 网页队列结果", ""])
    lines.extend(f"- {row['status']} {row['count']:,} 个地址。" for row in outcomes)
    lines.extend(["", "## 未取得原件的原因", ""])
    for item in pending_files:
        parent = urlsplit(item["parent_url"])
        target = urlsplit(item["url"])
        if item["status"] in {"待正式下载渠道", "内嵌 PDF 待验证"}:
            same_host = (
                parent.scheme == "https" and target.scheme in {"http", "https"}
                and target.netloc == parent.netloc
            )
            campus_subdomain = (
                parent.scheme == "https" and target.scheme in {"http", "https"}
                and is_ccnu_host(parent.hostname) and is_ccnu_host(target.hostname)
            )
            official_static = (
                parent.scheme == "https" and target.scheme in {"http", "https"}
                and target.hostname in sources and not target.query
            )
            if not (same_host or campus_subdomain or official_static):
                file_statuses[item["status"]] -= 1
                file_statuses["附件地址未满足官网采集范围"] += 1
            elif target.hostname in paused:
                file_statuses[item["status"]] -= 1
                file_statuses[f"主机已暂停（{paused[target.hostname]}）"] += 1
    lines.extend(f"- {status} {count:,} 条。" for status, count in file_statuses.most_common() if count)
    lines.extend(["", "已读网页通过官网链接、公开栏目分页和站点声明的地图发现。"
                  "孤页及需要账号的页面可能需要校方发布清单补齐。", ""])
    path = folder / "初始库覆盖报告.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
