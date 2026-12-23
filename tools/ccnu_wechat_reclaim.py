"""离线重新认领已抓公众号正文的归属：只读本地库，不访问网络，不重新抓取。

用法:
  python3.14 -I tools/ccnu_wechat_reclaim.py --db <pilot.sqlite3>            # 只统计
  python3.14 -I tools/ccnu_wechat_reclaim.py --db <pilot.sqlite3> --apply    # 写回并重投影
"""
from __future__ import annotations
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ccnu_pilot.storage import Store
from ccnu_wechat.repository import Repository, text_status


def main(argv=None):
    ap = argparse.ArgumentParser(description='离线认领已抓正文归属')
    ap.add_argument('--db', required=True, help='pilot.sqlite3 路径')
    ap.add_argument('--apply', action='store_true', help='写回认领结果并重投影 documents')
    ap.add_argument('--limit', type=int, default=0, help='最多处理多少篇（0 表示全部）')
    args = ap.parse_args(argv)

    store = Store(Path(args.db))
    repo = Repository(store)
    sql = "SELECT * FROM wx_articles WHERE content_status='unverified' ORDER BY doc_id"
    rows = list(store.rows(sql))
    if args.limit:
        rows = rows[:args.limit]
    delegated = set()
    if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='wx_delegated_accounts'").fetchone():
        delegated = {r['account_id'] for r in store.rows('SELECT account_id FROM wx_delegated_accounts')}
    stats = {'total': len(rows), 'claimed_page': 0, 'claimed_queue': 0,
             'delegated_skipped': 0, 'no_expected_account': 0, 'no_eligible_account': 0,
             'no_list_evidence': 0, 'biz_conflict': 0, 'projected': 0, 'pending_ocr': 0}
    for row in rows:
        p = json.loads(row['metadata'])
        job = store.db.execute("SELECT expected_account FROM wx_jobs WHERE url=?", (row['url'],)).fetchone()
        expected = job['expected_account'] if job else ''
        if expected and expected in delegated:
            stats['delegated_skipped'] += 1
            continue
        account, claim = repo.claim(p, row['url'], row['url'])
        if not account:
            if not expected:
                stats['no_expected_account'] += 1
                continue
            candidate = repo.account_by_id(expected)
            if not candidate:
                stats['no_eligible_account'] += 1
            elif candidate.get('biz_id') and p.get('biz_id') and candidate['biz_id'] != p['biz_id']:
                stats['biz_conflict'] += 1
            else:
                stats['no_list_evidence'] += 1
            continue
        stats['claimed_page' if claim == 'page' else 'claimed_queue'] += 1
        if not args.apply:
            continue
        status = text_status({**p, 'blocks': p.get('blocks') or []})
        p.update({'account_id': account['wechat_account_id'],
                  'source_id': account['wechat_account_id'],
                  'organization_ids': account.get('organization_ids', []),
                  'authority_tier': account.get('authority_tier', 3),
                  'org_group': account.get('org_group', 'affiliated_or_media'),
                  'evidence_url': account.get('evidence_url', ''),
                  'identity_claim': claim,
                  'content_status': status})
        p.update({k: account.get(k) for k in ('source_selection', 'identity_verified',
                                              'subject_verified', 'original_id')})
        if status == 'pending_ocr':
            stats['pending_ocr'] += 1
        with store.db:
            store.db.execute("UPDATE wx_articles SET account_id=?, metadata=?, content_status=?, checked=? "
                             "WHERE doc_id=?", (account['wechat_account_id'],
                                                json.dumps(p, ensure_ascii=False), status,
                                                time.time(), row['doc_id']))
            repo._project(row['doc_id'])
        stats['projected'] += 1
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    store.close()


if __name__ == '__main__':
    main()
