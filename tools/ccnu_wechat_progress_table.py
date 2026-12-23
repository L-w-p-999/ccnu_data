"""微信采集固定格式进度表。

用法:
  python3.14 -I tools/ccnu_wechat_progress_table.py --db <pilot.sqlite3> \
      --since "2026-12-13 14:43:50" --targets /tmp/ccnu_main_crawl/accounts.json --markdown

固定列:
  公众号 | 本轮 | 总数 | 完成 | 正文 | 待抓 | 验证 | 超时 | 错误 | 身份不符 | 其他 | 完成率
口径:
  完成 = wx_jobs.status='done'
  正文 = wx_articles.account_id 归属该账号且已进入 documents 的 doc 数
  其他 = 除 done/pending/needs_verification/timeout/browser_error/identity_mismatch 外的状态
  完成率 = 完成 / 总数
"""
from __future__ import annotations
import argparse, json, sqlite3
from datetime import datetime
from pathlib import Path

DEFAULT_DB = Path('data/ccnu_wechat_datax/single-account-test/pilot.sqlite3')
STATUSES = ('done', 'pending', 'needs_verification', 'timeout', 'browser_error', 'identity_mismatch')


def load_targets(path):
    if not path:
        return set()
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except Exception:
        return set()
    out = set()
    for item in data:
        if isinstance(item, str):
            out.add(item)
        elif isinstance(item, dict):
            for key in ('account_id', 'wechat_account_id', 'expected_account'):
                if item.get(key):
                    out.add(item[key]); break
    return out


def fmt(n):
    return f'{n:,}'


def main(argv=None):
    ap = argparse.ArgumentParser(description='微信采集固定格式进度表')
    ap.add_argument('--db', default=str(DEFAULT_DB))
    ap.add_argument('--since', help='本轮开始时间，格式 YYYY-MM-DD HH:MM:SS（本地时区）')
    ap.add_argument('--targets', help='本轮目标账号 JSON（account_id 列表或对象列表）')
    ap.add_argument('--exclude', help='排除的账号 ID，逗号分隔')
    ap.add_argument('--markdown', action='store_true', help='输出 Markdown 表格')
    args = ap.parse_args(argv)

    db = sqlite3.connect(f'file:{args.db}?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    targets = load_targets(args.targets)
    excluded = {x.strip() for x in (args.exclude or '').split(',') if x.strip()}
    # 自动排除“明确不列入进度表”的账号（桌面项目的 wx_delegated_accounts 表）。
    try:
        excluded |= {r[0] for r in db.execute(
            "SELECT account_id FROM wx_delegated_accounts WHERE reason LIKE '%不列入%'")}
    except sqlite3.OperationalError:
        pass

    if args.since:
        start = int(datetime.strptime(args.since, '%Y-%m-%d %H:%M:%S').timestamp())
        mins = max((datetime.now().timestamp() - start) / 60, 1/60)
        o = db.execute("""SELECT COUNT(*) req, SUM(outcome='browser:ok') ok,
            SUM(outcome='browser:needs_verification') ver, SUM(outcome='browser:browser_error') err,
            SUM(outcome='browser:timeout') tout, SUM(outcome NOT LIKE 'browser:%') inflight
            FROM requests WHERE host='mp.weixin.qq.com' AND started>=?""", (start,)).fetchone()
        nd = db.execute("""SELECT COUNT(*) FROM (SELECT doc_id FROM wx_versions
            GROUP BY doc_id HAVING MIN(captured)>=?)""", (start,)).fetchone()[0]
        print(f"本轮开始: {args.since}  |  已运行: {mins:.1f} 分钟")
        print(f"请求: {fmt(o['req'] or 0)} ({ (o['req'] or 0)/mins:.1f}/min)  "
              f"成功: {fmt(o['ok'] or 0)} ({(o['ok'] or 0)/mins:.1f}/min)  "
              f"新增文档: {fmt(nd)} ({nd/mins:.1f}/min)  "
              f"验证: {fmt(o['ver'] or 0)}  超时: {fmt(o['tout'] or 0)}  错误: {fmt(o['err'] or 0)}  在途: {o['inflight'] or 0}")
        print()

    rows = db.execute("""SELECT j.expected_account aid,
        COALESCE(json_extract(a.metadata,'$.display_name'), j.expected_account) name,
        COUNT(*) total, SUM(j.status='done') done, SUM(j.status='pending') pend,
        SUM(j.status='needs_verification') ver, SUM(j.status='timeout') tmo,
        SUM(j.status='browser_error') err, SUM(j.status='identity_mismatch') mis,
        SUM(j.status NOT IN ('done','pending','needs_verification','timeout','browser_error','identity_mismatch')) other
        FROM wx_jobs j LEFT JOIN wx_accounts a ON a.account_id=j.expected_account
        GROUP BY j.expected_account
        ORDER BY (COUNT(*)-SUM(j.status='done')) DESC, name""").fetchall()
    rows = [r for r in rows if r['aid'] not in excluded]

    header = ['公众号', '本轮', '总数', '完成', '正文', '待抓', '验证', '超时', '错误', '身份不符', '其他', '完成率']
    data = []
    tot = {k: 0 for k in ('total', 'done', 'body', 'pend', 'ver', 'tmo', 'err', 'mis', 'other')}
    for r in rows:
        body = db.execute("""SELECT COUNT(DISTINCT w.doc_id) FROM documents d
            JOIN wx_aliases b ON b.url=d.url JOIN wx_articles w ON w.doc_id=b.doc_id
            WHERE w.account_id=?""", (r['aid'],)).fetchone()[0]
        v = {k: (r[k] or 0) for k in ('total', 'done', 'pend', 'ver', 'tmo', 'err', 'mis', 'other')}
        pct = f"{v['done']/v['total']*100:.1f}%" if v['total'] else '—'
        data.append([r['name'], 'Y' if r['aid'] in targets else 'N', fmt(v['total']), fmt(v['done']), fmt(body),
                     fmt(v['pend']), fmt(v['ver']), fmt(v['tmo']), fmt(v['err']), fmt(v['mis']), fmt(v['other']), pct])
        for k in ('total', 'done', 'pend', 'ver', 'tmo', 'err', 'mis', 'other'):
            tot[k] += v[k]
        tot['body'] += body
    pct = f"{tot['done']/tot['total']*100:.1f}%" if tot['total'] else '—'
    data.append(['合计', '', fmt(tot['total']), fmt(tot['done']), fmt(tot['body']), fmt(tot['pend']),
                 fmt(tot['ver']), fmt(tot['tmo']), fmt(tot['err']), fmt(tot['mis']), fmt(tot['other']), pct])

    if args.markdown:
        print('| ' + ' | '.join(header) + ' |')
        print('|' + '|'.join(['---'] * len(header)) + '|')
        for row in data:
            print('| ' + ' | '.join(row) + ' |')
    else:
        widths = [max(len(str(row[i])) for row in [header] + data) for i in range(len(header))]
        widths[0] = max(widths[0], 12)
        line = '  '.join(str(header[i]).ljust(widths[i]) if i == 0 else str(header[i]).rjust(widths[i]) for i in range(len(header)))
        print(line)
        print('  '.join('-' * w for w in widths))
        for row in data:
            print('  '.join(str(row[i]).ljust(widths[i]) if i == 0 else str(row[i]).rjust(widths[i]) for i in range(len(header))))
    db.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
