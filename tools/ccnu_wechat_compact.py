"""微信采集库存储压缩与数据归并：正文只留一份，并把URL↔公众号↔正文对应导出。

子命令：
  compact     清空 wx_versions / pages 中的整页HTML副本（保留哈希与元数据），可选删除磁盘HTML/TXT副本
  consolidate 生成 accounts.csv / articles.csv / articles.jsonl / INTEGRITY_REPORT.md

默认 dry-run，只有显式 --apply / --write 才落盘。
"""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / 'data/ccnu_wechat_datax/single-account-test/pilot.sqlite3'
DEFAULT_OUT = ROOT / 'data/ccnu_wechat_datax/single-account-test/consolidated'
WECHAT_PREFIX = 'https://mp.weixin.qq.com/%'


def connect(db_path):
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys = ON')
    return db


def size_stats(db):
    try:
        rows = {r['name']: r['sz'] for r in db.execute(
            'SELECT name, SUM(pgsize) sz FROM dbstat GROUP BY name')}
    except sqlite3.OperationalError:
        rows = {}
    try:
        free = db.execute('PRAGMA freelist_count').fetchone()[0] * db.execute('PRAGMA page_size').fetchone()[0]
    except sqlite3.OperationalError:
        free = 0
    return {'dbstat': rows, 'freelist_bytes': free}


def _chunked_update(db, sql_select, sql_update, params=(), batch=50, apply=False):
    """按rowid分批更新大BLOB，提交间隔可控，避免日志和回滚空间过大。"""
    ids = [r[0] for r in db.execute(sql_select, params)]
    changed = 0
    for start in range(0, len(ids), batch):
        batch_ids = ids[start:start + batch]
        if not apply:
            changed += len(batch_ids)
            continue
        with db:
            db.executemany(sql_update, [(i,) for i in batch_ids])
        changed += len(batch_ids)
    return changed


def compact(db_path, output_dir, *, apply=False, purge_dir=None):
    db = connect(db_path)
    report = {'db': str(db_path), 'apply': apply}
    before = size_stats(db)
    report['before_bytes'] = before['dbstat']
    report['versions_to_clear'] = db.execute("SELECT COUNT(*) FROM wx_versions WHERE LENGTH(html)>0").fetchone()[0]
    report['pages_to_clear'] = db.execute(
        "SELECT COUNT(*) FROM pages WHERE LENGTH(html)>0 AND url LIKE ?", (WECHAT_PREFIX,)).fetchone()[0]
    report['versions_cleared'] = _chunked_update(
        db, "SELECT rowid FROM wx_versions WHERE LENGTH(html)>0",
        "UPDATE wx_versions SET html=X'' WHERE rowid=?", apply=apply)
    report['pages_cleared'] = _chunked_update(
        db, "SELECT rowid FROM pages WHERE LENGTH(html)>0 AND url LIKE ?",
        "UPDATE pages SET html=X'' WHERE rowid=?", params=(WECHAT_PREFIX,), apply=apply)
    if purge_dir is not None:
        target = Path(purge_dir)
        victims = sorted(target.glob('*.html')) + sorted(target.glob('*.txt'))
        report['disk_copies'] = {'dir': str(target), 'files': len(victims),
                                 'bytes': sum(p.stat().st_size for p in victims), 'applied': apply}
        if apply:
            for path in victims:
                path.unlink()
    if apply:
        report['quick_check'] = db.execute('PRAGMA quick_check').fetchone()[0]
        after = size_stats(db)
        report['after_bytes'] = after['dbstat']
        report['freelist_bytes_after'] = after['freelist_bytes']
    db.close()
    return report


def consolidate(db_path, out_dir, *, write=False, accounts_config=None):
    db = connect(db_path)
    accounts = {}
    for r in db.execute('SELECT account_id, metadata FROM wx_accounts'):
        accounts[r['account_id']] = json.loads(r['metadata'])
    jobs = [dict(r) for r in db.execute('SELECT url, expected_account, evidence, status, detail FROM wx_jobs')]
    job_by_url = {j['url']: j for j in jobs}
    aliases = {r['url']: r['doc_id'] for r in db.execute('SELECT url, doc_id FROM wx_aliases')}
    documents = {r['url']: dict(r) for r in db.execute('SELECT url, title, published, body, source FROM documents')}
    fulltext_urls = {r[0] for r in db.execute('SELECT url FROM fulltext')}
    articles = []
    versions = {}
    for r in db.execute('SELECT doc_id, COUNT(*) n, MAX(raw_hash) raw_hash FROM wx_versions GROUP BY doc_id'):
        versions[r['doc_id']] = {'versions': r['n'], 'raw_hash': r['raw_hash']}
    for r in db.execute('SELECT * FROM wx_articles ORDER BY doc_id'):
        meta = json.loads(r['metadata'])
        url = r['url']
        doc = documents.get(url)
        body = doc['body'] if doc and doc['body'].strip() else (meta.get('body') or '')
        body_source = 'documents' if doc and doc['body'].strip() else ('metadata' if meta.get('body') else 'none')
        account = accounts.get(r['account_id'], {})
        job = job_by_url.get(url) or {}
        articles.append({
            'url': url, 'doc_id': r['doc_id'], 'account_id': r['account_id'],
            'account_name': account.get('display_name', ''),
            'original_id': account.get('original_id', ''),
            'username': account.get('username', ''),
            'biz_id': account.get('biz_id', ''),
            'title': doc['title'] if doc else (meta.get('title') or ''),
            'published': doc['published'] if doc else (meta.get('published') or ''),
            'content_status': r['content_status'],
            'job_status': job.get('status', ''),
            'job_expected_account': job.get('expected_account', ''),
            'body_chars': len(body), 'body_source': body_source, 'body': body,
            'versions': versions.get(r['doc_id'], {}).get('versions', 0),
            'raw_hash': versions.get(r['doc_id'], {}).get('raw_hash', ''),
            'content_hash': r['content_hash'],
            'in_documents': bool(doc), 'in_fulltext': url in fulltext_urls,
        })
    # 完整性检查
    problems = []
    done_jobs = [j for j in jobs if j['status'] == 'done']
    wechat_jobs = [j for j in jobs if j['expected_account']]
    for j in done_jobs:
        did = aliases.get(j['url'])
        if not did:
            problems.append({'kind': 'done_without_article', 'url': j['url']})
            continue
        match = next((a for a in articles if a['doc_id'] == did), None)
        if match is None:
            problems.append({'kind': 'alias_without_article', 'url': j['url']})
        elif match['job_expected_account'] and match['account_id'] != match['job_expected_account']:
            problems.append({'kind': 'account_mismatch', 'url': j['url'],
                             'article': match['account_id'], 'job': match['job_expected_account']})
    by_status = {}
    for a in articles:
        by_status[a['content_status']] = by_status.get(a['content_status'], 0) + 1
    for a in articles:
        if a['content_status'] in {'readable', 'partial'} and a['body_chars'] == 0:
            problems.append({'kind': 'empty_body_for_readable', 'url': a['url']})
        if a['in_documents'] and not a['in_fulltext']:
            problems.append({'kind': 'documents_without_fulltext', 'url': a['url']})
        if a['in_fulltext'] and not a['in_documents']:
            problems.append({'kind': 'fulltext_without_documents', 'url': a['url']})
    # 账号总表：配置清单(58个公众号) ∪ 台账 ∪ DataX发现输入 ∪ 导入包；缺的字段留空。
    registry = {r['account_id'] for r in db.execute('SELECT account_id FROM wx_accounts')}
    config_accounts = []
    if accounts_config and Path(accounts_config).is_file():
        config_accounts = json.loads(Path(accounts_config).read_text(encoding='utf-8'))
    cfg_by_aid = {c['wechat_account_id']: c for c in config_accounts if c.get('wechat_account_id')}
    cfg_by_original = {c['original_id']: c for c in config_accounts if c.get('original_id')}
    cfg_by_name = {c['account_name']: c for c in config_accounts if c.get('account_name')}
    matched_cfg = set()
    def attach_config(aid, meta):
        cfg = (cfg_by_aid.get(aid) or cfg_by_original.get(meta.get('original_id'))
               or cfg_by_name.get(meta.get('display_name')))
        if cfg is not None:
            matched_cfg.add(id(cfg))
        return cfg
    account_cfg = {}
    for aid, meta in accounts.items():
        account_cfg[aid] = attach_config(aid, meta)
    dx_inputs = {}
    try:
        for r in db.execute('SELECT name, original_id, account_id, status FROM wx_dx_inputs'):
            key = r['account_id'] or ('name:' + r['name'])
            dx_inputs[key] = dict(r)
            if key not in accounts:
                accounts[key] = {'wechat_account_id': r['account_id'], 'display_name': r['name'],
                                 'original_id': r['original_id']}
                account_cfg[key] = attach_config(key, accounts[key])
    except sqlite3.OperationalError:
        pass
    imports = {}
    try:
        for r in db.execute('SELECT import_id, external_account_id, account_id, metadata FROM wx_url_import_accounts'):
            meta = json.loads(r['metadata'])
            key = r['account_id'] or ('ext:' + r['external_account_id'])
            entry = imports.setdefault(key, {'import_ids': [], 'external_ids': [],
                'name': meta.get('name', ''), 'biz': meta.get('biz', ''),
                'records': None, 'earliest': '', 'latest': ''})
            entry['import_ids'].append(r['import_id'])
            entry['external_ids'].append(r['external_account_id'])
            if isinstance(meta.get('article_record_count'), int):
                entry['records'] = max(entry['records'] or 0, meta['article_record_count'])
            if meta.get('earliest_published_at'):
                entry['earliest'] = min(x for x in (entry['earliest'], meta['earliest_published_at']) if x)
            if meta.get('latest_published_at'):
                entry['latest'] = max(x for x in (entry['latest'], meta['latest_published_at']) if x)
            if key not in accounts:
                accounts[key] = {'wechat_account_id': r['account_id'], 'display_name': meta.get('name', ''),
                                 'biz_id': meta.get('biz', '')}
                account_cfg[key] = attach_config(key, accounts[key])
    except sqlite3.OperationalError:
        pass
    # 配置清单中尚未进入采集库的公众号：整行保留，统计字段留空。
    for cfg in config_accounts:
        if id(cfg) not in matched_cfg:
            key = 'cfg:' + cfg['account_name']
            accounts[key] = {'wechat_account_id': cfg.get('wechat_account_id', ''),
                             'display_name': cfg['account_name'],
                             'original_id': cfg.get('original_id', ''),
                             'username': cfg.get('username', '')}
            account_cfg[key] = cfg
    account_rows = []
    def order_key(item):
        aid, meta = item
        in_library = bool(meta.get('wechat_account_id')) and aid in registry
        return (0 if in_library else 1, meta.get('display_name', ''))
    for aid, meta in sorted(accounts.items(), key=order_key):
        mine = [j for j in wechat_jobs if j['expected_account'] == aid]
        counts = {}
        for j in mine:
            counts[j['status']] = counts.get(j['status'], 0) + 1
        docs = [a for a in articles if a['account_id'] == aid]
        dx = dx_inputs.get(aid, {})
        imp = imports.get(aid, {})
        cfg = account_cfg.get(aid) or {}
        registered = aid in registry
        has_data = registered or bool(mine)
        account_rows.append({
            'account_id': aid if not aid.startswith(('name:', 'ext:', 'cfg:')) else '',
            'display_name': meta.get('display_name') or imp.get('name', '') or cfg.get('account_name', ''),
            'original_id': meta.get('original_id') or cfg.get('original_id') or dx.get('original_id', ''),
            'username': meta.get('username') or cfg.get('username', ''),
            'biz_id': meta.get('biz_id') or imp.get('biz', ''),
            'owner_name': meta.get('owner_name', ''),
            'identity_verified': bool(meta.get('identity_verified')) if registered else '',
            'identity_status': cfg.get('identity_status') or meta.get('identity_status', ''),
            'identity_evidence': cfg.get('identity_evidence') or meta.get('identity_evidence', ''),
            'verified': cfg.get('verified', ''),
            'checked': cfg.get('checked', ''),
            'source_selection': meta.get('source_selection', ''),
            'discovery_status': dx.get('status', ''),
            'import_ids': ';'.join(dict.fromkeys(imp.get('import_ids', []))),
            'external_account_id': ';'.join(dict.fromkeys(imp.get('external_ids', []))),
            'known_article_records': imp.get('records') if imp.get('records') is not None else '',
            'earliest_published': imp.get('earliest', ''),
            'latest_published': imp.get('latest', ''),
            'jobs_total': len(mine) if has_data else '',
            'jobs_done': counts.get('done', 0) if has_data else '',
            'jobs_pending': counts.get('pending', 0) if has_data else '',
            'jobs_skipped': counts.get('skipped', 0) if has_data else '',
            'jobs_needs_verification': counts.get('needs_verification', 0) if has_data else '',
            'jobs_unavailable': counts.get('unavailable', 0) if has_data else '',
            'jobs_other': (len(mine) - sum(counts.get(k, 0) for k in ('done', 'pending', 'skipped', 'needs_verification', 'unavailable'))) if has_data else '',
            'articles': len(docs) if has_data else '',
            'articles_with_body': (sum(1 for d in docs if d['body_chars'] > 0)) if has_data else '',
        })
    summary = {
        'articles': len(articles), 'jobs': len(jobs), 'accounts': len(accounts),
        'content_status': by_status,
        'body_total_chars': sum(a['body_chars'] for a in articles),
        'problems': len(problems), 'problem_kinds': {},
    }
    for p in problems:
        summary['problem_kinds'][p['kind']] = summary['problem_kinds'].get(p['kind'], 0) + 1
    result = {'accounts': account_rows, 'articles': articles, 'problems': problems, 'summary': summary}
    if not write:
        result['dry_run'] = True
        return result
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    def write_csv(name, rows, fields):
        temp = out / (name + '.tmp')
        with temp.open('w', encoding='utf-8-sig', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
            writer.writeheader()
            writer.writerows(rows)
        temp.replace(out / name)
    write_csv('accounts.csv', account_rows,
              ['account_id', 'display_name', 'original_id', 'username', 'biz_id', 'owner_name',
               'identity_verified', 'identity_status', 'identity_evidence', 'verified', 'checked',
               'source_selection', 'discovery_status', 'import_ids',
               'external_account_id', 'known_article_records', 'earliest_published', 'latest_published',
               'jobs_total', 'jobs_done', 'jobs_pending',
               'jobs_skipped', 'jobs_needs_verification', 'jobs_unavailable', 'jobs_other',
               'articles', 'articles_with_body'])
    write_csv('articles.csv', articles,
              ['url', 'account_id', 'account_name', 'original_id', 'title', 'published',
               'content_status', 'job_status', 'body_chars', 'in_documents', 'doc_id'])
    temp = out / 'articles.jsonl.tmp'
    with temp.open('w', encoding='utf-8') as f:
        for a in articles:
            f.write(json.dumps({k: v for k, v in a.items() if k not in {'body_source'}},
                               ensure_ascii=False) + '\n')
    temp.replace(out / 'articles.jsonl')
    report = out / 'INTEGRITY_REPORT.md'
    lines = ['# 微信采集数据归并完整性报告', '',
             f'- 文章：{summary["articles"]}（有正文 {sum(1 for a in articles if a["body_chars"] > 0)}）',
             f'- 任务：{summary["jobs"]}，账号：{summary["accounts"]}',
             f'- 正文总量：{summary["body_total_chars"]:,} 字符',
             f'- 内容状态：{json.dumps(by_status, ensure_ascii=False)}',
             f'- 发现问题：{summary["problems"]}', '']
    if problems:
        lines.append('## 问题明细')
        for p in problems[:200]:
            lines.append(f'- {p["kind"]}: {p.get("url", "")}')
        lines.append('')
    lines.append('## 账号汇总')
    for row in account_rows:
        label = f'{row["display_name"]}（{row["original_id"] or "原始ID缺失"}）'
        if row["jobs_total"] == '':
            lines.append(f'- {label}：未入队')
        else:
            lines.append(f'- {label}：done {row["jobs_done"]}/{row["jobs_total"]}，正文 {row["articles_with_body"]}/{row["articles"]}')
    report.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    result['written'] = [str(out / n) for n in
                         ('accounts.csv', 'articles.csv', 'articles.jsonl', 'INTEGRITY_REPORT.md')]
    db.close()
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=['compact', 'consolidate'])
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT)
    parser.add_argument('--apply', action='store_true', help='compact：真正执行清理（默认dry-run）')
    parser.add_argument('--purge-dir', type=Path, help='compact：删除该目录下*.html/*.txt本地副本')
    parser.add_argument('--write', action='store_true', help='consolidate：写出导出文件（默认dry-run）')
    parser.add_argument('--accounts-config', type=Path, default=Path('configs/ccnu_wechat_accounts.json'),
                        help='consolidate：全校公众号清单（默认configs/ccnu_wechat_accounts.json）')
    args = parser.parse_args(argv)
    if not args.db.is_file():
        print(f'数据库不存在：{args.db}', file=sys.stderr)
        return 2
    if args.command == 'compact':
        result = compact(args.db, args.out, apply=args.apply, purge_dir=args.purge_dir)
    else:
        result = consolidate(args.db, args.out, write=args.write, accounts_config=args.accounts_config)
        result['articles'] = len(result['articles'])
        result['accounts'] = len(result['accounts'])
        result['problems'] = result['problems'][:20]
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
