"""官网采集结果导出。报告与 JSON 共用当前批次的附件快照，保持统计口径一致。"""

import csv
import json
import shutil
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from ccnu_app.storage.database import disk_info

from .attachment_batch import AttachmentSnapshot
from .attachments import attachment_items, is_ccnu_host
from .bfs import document_count
from .disk_budget import GIB


def export_report(store, folder: Path, *, snapshot: AttachmentSnapshot | None = None):
    directory = folder.resolve()
    directory.mkdir(parents=True, exist_ok=True)

    # 附件 ID 让通过浏览器保存的文件能和正确的父通知及下载入口一一对应。
    if snapshot is None:
        snapshot = AttachmentSnapshot.read(store)
    attachments = snapshot.items
    csv_path = directory / "附件清单.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["父通知", "附件地址", "名称", "状态", "附件ID"])
        writer.writerows((a["parent_url"], a["url"], a["name"], a["status"], a["attachment_id"])
                         for a in attachments)

    totals = store.rows("""
        SELECT j.source, SUM(j.kind='list' AND p.url IS NOT NULL) AS listing_pages,
               SUM(j.kind='article') AS discovered, COUNT(d.url) AS indexed,
               SUM(j.kind='article' AND j.depth>0 AND d.url IS NOT NULL) AS archived,
               SUM(j.kind='article' AND j.status='待处理') AS pending
        FROM web_jobs j LEFT JOIN pages p ON j.url=p.url LEFT JOIN web_documents d ON d.url=j.url
        GROUP BY j.source ORDER BY j.source
    """)
    requests = store.rows("""
        SELECT host, COUNT(*) AS count,
               SUM(url LIKE '%/robots.txt') AS robots
        FROM requests GROUP BY host ORDER BY host
    """)
    lines = [
        "# 华师官网采集试点", "",
        "| 来源 | 已读取栏目页 | 发现正文链接 | 已入库正文 | 其中来自翻页 | 待采正文 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in totals:
        lines.append(f"| {row['source']} | {row['listing_pages']} | {row['discovered']} | "
                     f"{row['indexed']} | {row['archived']} | {row['pending']} |")
    pdfs = store.rows("SELECT title,parent_url FROM pdf_documents ORDER BY title")
    attachment_count = store.db.execute("SELECT COUNT(*) FROM current_attachments").fetchone()[0]
    lines += ["", f"已登记附件和内嵌文件共 {len(attachments)} 条。",
              f"已索引内嵌 PDF {len(pdfs)} 份，已索引新增附件 {attachment_count} 份。", ""]
    for pdf in pdfs:
        lines.append(f"- {pdf['title']}。[父通知]({pdf['parent_url']})")
    browser_log = store.db.execute("SELECT 1 FROM browser_attachment_attempts LIMIT 1").fetchone()
    lines.extend(_breadth_report(store, snapshot, browser_log))
    has_dfs = store.db.execute("SELECT 1 FROM dfs_jobs LIMIT 1").fetchone()
    if has_dfs:
        lines += ["", "## 官网深度优先访问", ""]
        for row in store.rows("""
            SELECT url,depth,status FROM dfs_jobs WHERE status<>'待访问' ORDER BY scope,`rank`
        """):
            lines.append(f"- 第 {row['depth']} 层，{row['status']}。[页面]({row['url']})")
        counter = store.db.execute("""
            SELECT SUM(filtered),SUM(status='待访问') FROM dfs_jobs
        """).fetchone()
        lines.append(f"- 域外链接拦截 {counter[0] or 0} 次，队列仍有 {counter[1] or 0} 项。")
    lines += ["",
              "待采条目可从当前数据库继续处理。报告覆盖当前试点采集了的栏目页。", "",
              "## 请求记录", ""]
    for row in requests:
        lines.append(f"- {row['host']} 共 {row['count']} 次请求，其中 robots.txt {row['robots']} 次。")
    lines += ["", "## 暂停及异常", ""]
    pauses, reviews = store.pauses(), store.review()
    if not pauses and all(row["status"] == "正文为内嵌 PDF" for row in reviews):
        lines.append("本轮没有停站或采集异常。")
    for row in pauses:
        suffix = f"。Retry-After 为 {row['retry_after']}" if row["retry_after"] else ""
        lines.append(f"- {row['host']} 的 HTTP 直连已暂停。{row['status']}{suffix}。[触发地址]({row['url']})")
    if browser_log:
        for row in store.rows("""SELECT origin,status,COUNT(*) AS count FROM browser_attachment_attempts
                                 GROUP BY origin,status ORDER BY origin,status"""):
            lines.append(f"- 浏览器附件任务 {row['origin']}，{row['status']} {row['count']} 项。")
    for row in reviews:
        if row["status"] == "正文为内嵌 PDF" and any(pdf["parent_url"] == row["url"] for pdf in pdfs):
            continue
        detail = f"（{row['detail']}）" if row["detail"] and row["detail"] != row["status"] else ""
        lines.append(f"- {row['source']} {row['status']}{detail}。[原地址]({row['url']})")

    path = directory / "试点报告.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _breadth_report(store, snapshot: AttachmentSnapshot, browser_log):
    """以实际访问记录给出逐层收录量和验证来源。"""

    exists = store.db.execute("SELECT 1 FROM bfs_jobs LIMIT 1").fetchone()
    if not exists:
        return [f"当前全库待取得附件原件 {len(snapshot.missing)} 条。"]
    layers = store.rows("""
        SELECT depth, COUNT(*) AS discovered, SUM(status='待采') AS pending,
               SUM(status='已入库') AS indexed
        FROM bfs_jobs GROUP BY depth ORDER BY depth
    """)
    lines = ["", "## 官网广度优先采集", "",
             "| 距种子层数 | 发现地址 | 尚在队列 | 新收录网页 |",
             "| ---: | ---: | ---: | ---: |"]
    lines.extend(f"| {row['depth']} | {row['discovered']} | {row['pending']} | {row['indexed']} |"
                 for row in layers)
    indexed_hosts = store.db.execute("SELECT COUNT(DISTINCT host) FROM bfs_jobs WHERE status='已入库'").fetchone()[0]
    lines.extend(["", f"本轮广度优先新增网页来自 {indexed_hosts} 个官网主机。"
                  f"当前全库待取得附件原件 {len(snapshot.missing)} 条。", "", "### 验证码和访问限制", ""])
    outcomes = store.rows("""
        SELECT host,status,url FROM bfs_jobs
        WHERE status IN ('验证码','HTTP 401','HTTP 403','HTTP 429','访问受限','需要登录')
        ORDER BY host, id
    """)
    lines.append(f"网页采集记录中有 {sum(row['status'] == '验证码' for row in outcomes)} 个验证码响应，"
                 f"有 {sum(row['status'] != '验证码' for row in outcomes)} 个其他访问限制响应。")
    for row in outcomes:
        lines.append(f"- {row['host']} 返回 {row['status']}。[页面]({row['url']})")

    grouped_pauses = {row["host"] for row in outcomes}
    earlier = [row for row in store.pauses() if row["host"] not in grouped_pauses and row["status"] == "验证码"]
    for row in earlier:
        lines.append(f"- {row['host']} 上轮 HTTP 直连曾遇验证码，该暂停记录仍有效。")

    if browser_log:
        sample = _browser_sample(store, snapshot.items)
        count = sum(row["status"] == "需要官网验证码" for row in sample)
        success = sum(row["status"].startswith("原件已保存") for row in sample)
        n_hosts = len({urlsplit(row["origin"]).hostname for row in sample})
        lines.append(f"新增网页关联附件的浏览器抽查执行了 {len(sample)} 项，涉及 {n_hosts} 个主机，"
                     f"保存原件 {success} 项，出现验证码 {count} 项。")
        for row in sample:
            if not row["status"].startswith("原件已保存"):
                lines.append(f"- {row['status']}。[父通知]({row['parent_url']})")
    return lines


def _browser_sample(store, attachments):
    """用附件 ID 关联广度优先涉及的父通知，剔除试点阶段的下载记录。"""

    parents = {row["url"] for row in store.rows("SELECT url FROM bfs_jobs WHERE status IN ('已入库','已有附件入口')")}
    by_key = {item["attachment_id"]: item["parent_url"] for item in attachments
              if item["parent_url"] in parents}
    return [dict(row, parent_url=by_key[row["attachment_id"]])
            for row in store.rows("SELECT * FROM browser_attachment_attempts ORDER BY origin,attachment_id")
            if row["attachment_id"] in by_key]


def write_coverage(store, folder, seeds, disk, state, *, snapshot: AttachmentSnapshot):
    """同一快照内报告站点与附件缺口，保留官网地址供复核。"""

    db = store.db
    sources = {urlsplit(url).hostname for url, _ in seeds}
    domains = {row["host"]: row for row in store.rows("""
        SELECT host, SUM(status='待采') AS pending, COUNT(*) AS found,
               SUM(status IN ('已展开栏目','已展开站点地图','已入库','复用已收录','已有附件入口',
                              '正文重复或不足')) AS `read`
        FROM bfs_jobs GROUP BY host
    """)}
    documents = Counter(urlsplit(row[0]).hostname for row in db.execute("SELECT url FROM web_documents"))
    pending_files = snapshot.missing
    file_statuses = Counter(item["status"] for item in pending_files)
    paused = {row["host"]: row["status"] for row in store.pauses()}
    total_files = len(snapshot.items)
    pending = sum(row["pending"] for host, row in domains.items() if host in sources)
    deferred = sum(row["pending"] for host, row in domains.items() if host in paused and host in sources)
    total_records = document_count(store)
    timestamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        "# 华师官网初始数据库覆盖报告", "",
        f"快照时间 {timestamp}（北京时间）。运行状态为{state}。", "",
        f"MySQL 中有 {total_records:,} 条可检索记录，含 {documents.total():,} 篇网页，"
        f"覆盖 {len(documents)} 个有正文入库的主机。",
        f"本轮纳入官网清单中的 {len(seeds)} 个去重入口、{len(sources)} 个主机。"
        f"范围内已登记但仍在队列的网页地址有 {pending:,} 个，其中 {deferred:,} 个来自暂停主机。",
        f"附件登记 {total_files:,} 条，已取得原件 {total_files - len(pending_files):,} 条，"
        f"待取得 {len(pending_files):,} 条。",
        f"数据库占用 {disk_info(store.db.engine)['estimated_bytes'] / GIB:.3f} GiB。"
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


# JSON 导出将网页与对应的附件组合成完整快照，先写临时文件，成功后再替换上次的导出。
def _base_documents(store):
    """兼容首次试点的 HTML 和内嵌 PDF，返回统一的对外文档字段。"""

    rows = store.rows("""
        SELECT 'webpage' AS type, d.url, d.title, d.source, NULLIF(d.published,'') AS published,
               d.body, NULL AS parent_url, j.parent AS discovered_from, p.sha256
        FROM web_documents d JOIN web_jobs j USING(url) JOIN pages p USING(url)
        UNION ALL
        SELECT 'pdf', url, title, source, NULLIF(published,''), body, parent_url, NULL, sha256
        FROM pdf_documents p WHERE NOT EXISTS(SELECT 1 FROM current_attachments a WHERE a.url=p.url)
    """)
    for row in rows:
        row.update(visibility="public", parse_status="可读",
                   raw_storage={"provider": "mysql", "table": "pages" if row["type"] == "webpage"
                                else "pdf_documents", "key": row["url"]})
    return rows


def _add_attachments(store, documents, attachments):
    """每个附件只输出当前状态，原件通过内容摘要引用。"""
    by_key = {item["attachment_id"]: item for item in attachments}
    provenance = {row["url"]: row for row in store.rows("""
        SELECT j.url,j.source,NULLIF(d.published,'') AS published
        FROM web_jobs j LEFT JOIN web_documents d USING(url)
    """)}
    for row in store.rows("SELECT * FROM web_attachments ORDER BY attachment_id"):
        item = by_key[row["attachment_id"]]
        raw = {"provider": "mysql", "table": "attachment_originals", "key": row["sha256"]}
        metadata = {key: row[key] for key in ("visibility", "parse_status",
                                             "acquired_at", "acquisition", "sha256", "parse_detail")}
        item["original"] = dict(metadata, raw_storage=raw)
        if not row["body"]:
            continue
        parent = provenance[row["parent_url"]]
        documents.append(dict(metadata, type=row["kind"], title=row["title"] or item["name"], source=parent["source"],
                              published=parent["published"], url=row["url"], parent_url=row["parent_url"],
                              attachment_id=row["attachment_id"], body=row["body"], raw_storage=raw))
        item["has_text"] = True


def export_json(store, folder: Path, *, disk=None, snapshot: AttachmentSnapshot | None = None):
    """导出可检索正文和附件清单。原始文件保存在 MySQL 中。"""

    # 仅在导出副本上补充原件信息，避免改动同一轮其他报表的基础记录。
    attachments = attachment_items(store) if snapshot is None else [item.copy() for item in snapshot.items]
    documents = _base_documents(store)
    legacy = {row["url"] for row in documents if row["type"] == "pdf"}
    _add_attachments(store, documents, attachments)
    for item in attachments:
        item["has_text"] = bool(item.get("has_text") or item["url"] in legacy)
    summary = {
        "webpages": sum(row["type"] == "webpage" for row in documents),
        "pdfs": sum(row["type"] == "pdf" for row in documents),
        "attachments": len(attachments),
        "pending_attachments": sum(not item["has_text"] for item in attachments),
        "attachments_with_text": sum(bool(item["has_text"]) for item in attachments),
        "attachments_with_original": sum(bool(item.get("original") or item["url"] in legacy) for item in attachments),
    }
    payload = {"schema_version": 4, "summary": summary, "documents": documents, "attachments": attachments}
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
