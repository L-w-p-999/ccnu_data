"""导出试点报告和附件清单，所有统计均从本地数据库取得。"""

import csv
from pathlib import Path

from .attachments import attachment_items
from .bfs_report import breadth_report


def export_report(store, folder: Path):
    directory = folder.resolve()
    directory.mkdir(parents=True, exist_ok=True)

    # 附件 ID 让通过浏览器保存的文件能和正确的父通知及下载入口一一对应。
    attachments = attachment_items(store)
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
        FROM jobs j LEFT JOIN pages p ON j.url=p.url LEFT JOIN documents d ON d.url=j.url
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
    lines.extend(breadth_report(store))
    has_dfs = store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dfs_jobs'").fetchone()
    if has_dfs:
        lines += ["", "## 官网深度优先访问", ""]
        for row in store.rows("""
            SELECT url,depth,status FROM dfs_jobs WHERE status<>'待访问' ORDER BY scope,rank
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
    browser_log = store.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='browser_attachment_attempts'"
    ).fetchone()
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
