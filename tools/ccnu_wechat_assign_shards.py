#!/usr/bin/env python3
"""把待抓队列按 rowid 顺序轮转均衡分片，写入 wx_shard_assign。

窗口用 --shard N/i 时，browser_batch 会优先按本表取任务，避免 rowid 取模
因为队列稀疏、按账号成块插入而出现某片上千条、另一片一两百条的情况。
之后新入队的任务（表里没有）仍按 rowid 取模兜底。
"""
from __future__ import annotations

import argparse
import sqlite3

DEFAULT_DB = '/Users/qzh/Desktop/ccnu_data/data/ccnu_wechat_datax/single-account-test/pilot.sqlite3'
RESET_STATUSES = ('needs_verification', 'restricted', 'rate_limited', 'needs_login',
                  'cooldown', 'timeout', 'failed', 'unavailable', 'browser_error')


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default=DEFAULT_DB)
    ap.add_argument('--shards', type=int, default=15)
    ap.add_argument('--no-reset', action='store_true', help='不把验证/超时任务放回队列，只重新分片')
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()
    if args.shards < 1:
        raise SystemExit('--shards 必须为正整数')

    con = sqlite3.connect(args.db, timeout=30)
    con.execute('PRAGMA busy_timeout=30000')
    marks = ','.join('?' for _ in RESET_STATUSES)
    with con:
        if not args.no_reset:
            con.execute(
                "UPDATE wx_jobs SET status='pending', attempts=0, detail='' "
                f"WHERE status IN ({marks}) AND url NOT IN (SELECT url FROM wx_aliases)",
                RESET_STATUSES)
            con.execute('DELETE FROM wx_url_cooldown')
        con.execute('CREATE TABLE IF NOT EXISTS wx_shard_assign('
                    'url TEXT PRIMARY KEY, shard INTEGER NOT NULL)')
        con.execute('CREATE INDEX IF NOT EXISTS idx_wx_shard_assign_shard ON wx_shard_assign(shard)')
        total = con.execute("SELECT COUNT(*) FROM wx_jobs WHERE status='pending'").fetchone()[0]
        if args.dry_run:
            print(f'[dry-run] pending={total} shards={args.shards}')
            return 0
        con.execute('DELETE FROM wx_shard_assign')
        con.execute(
            "INSERT INTO wx_shard_assign(url, shard) "
            "SELECT url, (rn % ?) FROM (SELECT url, ROW_NUMBER() OVER (ORDER BY rowid) - 1 AS rn "
            "FROM wx_jobs WHERE status='pending')", (args.shards,))
    rows = con.execute('SELECT shard, COUNT(*) FROM wx_shard_assign GROUP BY shard ORDER BY shard').fetchall()
    counts = {s: n for s, n in rows}
    print(f'pending={total} shards={args.shards}')
    for i in range(args.shards):
        print(f'  片{i:>2}: {counts.get(i, 0)}')
    con.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
