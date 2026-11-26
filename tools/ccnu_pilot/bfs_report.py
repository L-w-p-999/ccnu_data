"""汇总广度优先采集和附件验证结果。"""

from urllib.parse import urlsplit

from .attachment_batch import missing_originals


def breadth_report(store):
    """以实际访问记录给出逐层收录量和验证来源。"""

    exists = store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bfs_jobs'").fetchone()
    if not exists:
        return []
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
                  f"当前全库待取得附件原件 {len(missing_originals(store))} 条。", "", "### 验证码和访问限制", ""])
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

    browser_log = store.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='browser_attachment_attempts'"
    ).fetchone()
    if browser_log:
        sample = _browser_sample(store)
        count = sum(row["status"] == "需要官网验证码" for row in sample)
        success = sum(row["status"].startswith("原件已保存") for row in sample)
        n_hosts = len({urlsplit(row["origin"]).hostname for row in sample})
        lines.append(f"新增网页关联附件的浏览器抽查执行了 {len(sample)} 项，涉及 {n_hosts} 个主机，"
                     f"保存原件 {success} 项，出现验证码 {count} 项。")
        for row in sample:
            if not row["status"].startswith("原件已保存"):
                lines.append(f"- {row['status']}。[父通知]({row['parent_url']})")
    return lines


def _browser_sample(store):
    """用附件 ID 关联广度优先涉及的父通知，剔除试点阶段的下载记录。"""

    from .attachments import attachment_items

    parents = {row["url"] for row in store.rows("SELECT url FROM bfs_jobs WHERE status IN ('已入库','已有附件入口')")}
    by_key = {item["attachment_id"]: item["parent_url"] for item in attachment_items(store)
              if item["parent_url"] in parents}
    return [dict(row, parent_url=by_key[row["attachment_id"]])
            for row in store.rows("SELECT * FROM browser_attachment_attempts ORDER BY origin,attachment_id")
            if row["attachment_id"] in by_key]
