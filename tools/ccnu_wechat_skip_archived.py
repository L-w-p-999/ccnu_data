"""把已有正文的 pending URL 直接标记为 done，避免重复抓取。

用法:
  python3.14 -I tools/ccnu_wechat_skip_archived.py --db <pilot.sqlite3>          # 只统计
  python3.14 -I tools/ccnu_wechat_skip_archived.py --db <pilot.sqlite3> --apply  # 写回
"""
from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ccnu_pilot.storage import Store


def main(argv=None):
    ap = argparse.ArgumentParser(description='跳过已有正文的 pending URL')
    ap.add_argument('--db', required=True)
    ap.add_argument('--apply', action='store_true')
    args = ap.parse_args(argv)
    store = Store(Path(args.db))
    rows = list(store.rows("""
        SELECT j.url, a.content_status
        FROM wx_jobs j
        JOIN wx_aliases al ON al.url = j.url
        JOIN wx_articles a ON a.doc_id = al.doc_id
        WHERE j.status = 'pending'"""))
    stats = {'total': len(rows)}
    for r in rows:
        stats[r['content_status']] = stats.get(r['content_status'], 0) + 1
    if args.apply:
        with store.db:
            store.db.execute("""
                UPDATE wx_jobs SET status='done', detail='正文已在库，跳过重复抓取'
                WHERE status='pending'
                  AND url IN (SELECT al.url FROM wx_aliases al JOIN wx_articles a ON a.doc_id=al.doc_id)""")
        stats['applied'] = len(rows)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    store.close()


if __name__ == '__main__':
    main()
