"""微信采集进度表：按公众号输出总数/已抓/正文/完成率/剩余分类。

用法：
  python3.14 -I tools/ccnu_wechat_progress.py                     # 全部有任务的公众号
  python3.14 -I tools/ccnu_wechat_progress.py --names task.json   # 只看指定公众号（JSON/TXT 名单）
"""
from __future__ import annotations
import argparse, json, sqlite3, sys
from pathlib import Path

DEFAULT_DB = Path('data/ccnu_wechat_datax/single-account-test/pilot.sqlite3')
UNRESOLVED = "('pending','needs_verification','timeout','failed','browser_error')"


def load_names(path):
    text = Path(path).read_text(encoding='utf-8-sig').strip()
    if path.endswith('.json'):
        values = json.loads(text)
    else:
        values = [line.strip() for line in text.splitlines() if line.strip()]
    out = []
    for v in values:
        out.append(v['account_name'] if isinstance(v, dict) else str(v))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description='微信采集进度表')
    ap.add_argument('--db', default=str(DEFAULT_DB))
    ap.add_argument('--names', help='只统计名单中的公众号（JSON 数组或一行一个名称）')
    args = ap.parse_args(argv)
    db = sqlite3.connect(args.db, timeout=60)
    db.row_factory = sqlite3.Row
    wanted = load_names(args.names) if args.names else None
    accounts = [dict(r) for r in db.execute("""select account_id, json_extract(metadata,'$.display_name') name
        from wx_accounts order by name""")]
    by_name = {a['name']: a['account_id'] for a in accounts}
    if wanted:
        rows = [(n, by_name.get(n)) for n in wanted]
    else:
        rows = [(a['name'], a['account_id']) for a in accounts]
    total = dict(total=0, done=0, body=0, pend=0, ver=0, tmo=0, err=0)
    lines = []
    for name, aid in rows:
        if not aid:
            lines.append((name, 0, 0, 0, 0, 0, 0, 0, 0)); continue
        r = db.execute(f"""select count(*) total, sum(status='done') done,
            sum(status='pending') pend, sum(status='needs_verification') ver,
            sum(status='timeout') tmo, sum(status in ('failed','browser_error')) err
            from wx_jobs where expected_account=?""", (aid,)).fetchone()
        body = db.execute("""select count(*) from documents d join wx_aliases b on b.url=d.url
            join wx_articles w using(doc_id) where w.account_id=?""", (aid,)).fetchone()[0]
        line = (name, r['total'] or 0, r['done'] or 0, body, r['pend'] or 0, r['ver'] or 0, r['tmo'] or 0, r['err'] or 0,
                (r['pend'] or 0) + (r['ver'] or 0) + (r['tmo'] or 0) + (r['err'] or 0))
        lines.append(line)
    print(f"{'公众号':<26}{'总数':>6}{'已抓':>6}{'正文':>6}{'完成率':>7}{'待抓':>6}{'验证':>5}{'超时':>5}{'错误':>5}{'剩余':>6}")
    print('-' * 84)
    for name, t, d, b, p, v, tm, e, left in lines:
        pct = f'{d / t * 100:.0f}%' if t else '—'
        print(f'{name:<26}{t:>6}{d:>6}{b:>6}{pct:>7}{p:>6}{v:>5}{tm:>5}{e:>5}{left:>6}')
        total['total'] += t; total['done'] += d; total['body'] += b
        total['pend'] += p; total['ver'] += v; total['tmo'] += tm; total['err'] += e
    print('-' * 84)
    pct = total['done'] / total['total'] * 100 if total['total'] else 0
    print(f"{'合计':<26}{total['total']:>6}{total['done']:>6}{total['body']:>6}{pct:>6.1f}%"
          f"{total['pend']:>6}{total['ver']:>5}{total['tmo']:>5}{total['err']:>5}"
          f"{total['pend'] + total['ver'] + total['tmo'] + total['err']:>6}")
    db.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
