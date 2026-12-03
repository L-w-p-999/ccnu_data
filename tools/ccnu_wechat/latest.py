"""官方后台会话的 URL 发现入口；频率限制持久停采，结果不包含登录凭据。"""
from __future__ import annotations

import csv
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path


def run_platform(**options):
    env = os.environ.copy()
    modules = Path(__file__).resolve().parents[1] / 'ccnu_pilot/node_modules'
    env['NODE_PATH'] = str(modules) + (os.pathsep + env['NODE_PATH'] if env.get('NODE_PATH') else '')
    result = subprocess.run(['node', str(Path(__file__).with_name('platform.cjs'))],
        input=json.dumps({**options, 'profile': str(options['profile']),
                         'channel': os.environ.get('CCNU_BROWSER_CHANNEL', 'chrome')}),
        capture_output=True, text=True, env=env, timeout=600 + options.get('verify_wait_seconds', 0))
    if result.returncode:
        raise RuntimeError('公众号列表读取失败；请检查专用浏览器会话或网络。')
    return json.loads(result.stdout)


def collect_latest(*, account, output, profile, biz_id='', limit=20, headless=False,
                   verify_wait_seconds=0, resume=False, runner=None):
    if not account.strip() or not 1 <= limit <= 100 or not 0 <= verify_wait_seconds <= 300:
        raise ValueError('需提供公众号名称，条数为 1—100，扫码等待为 0—300 秒')
    output, profile = Path(output), Path(profile)
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    pause = profile / 'latest_urls_pause.json'
    if pause.exists() and not resume:
        return {'status': 'paused', 'latest_verified': False, 'articles': [],
                'detail': '此前微信返回频率限制，尚未恢复；请稍后人工确认，再用 --resume 显式重试。',
                'pause_path': str(pause)}
    result = (runner or run_platform)(account=account, biz_id=biz_id, limit=limit,
        profile=profile, headless=headless, verify_wait_seconds=verify_wait_seconds)
    result.setdefault('checked_at', datetime.now(timezone.utc).isoformat())
    result.setdefault('account', account)
    result.setdefault('biz_id', biz_id)
    result.setdefault('requested', limit)
    if result['status'] == 'rate_limited':
        pause.write_text(json.dumps({'status': result['status'], 'code': result.get('code'),
            'checked_at': result['checked_at']}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    elif result['status'] in {'ok', 'insufficient_articles'}:
        # 只有真实取得列表后才清除旧限制。启动失败或登录失效不证明限制已解除。
        pause.unlink(missing_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    csv_path, json_path = output / 'latest_urls.csv', output / 'latest_urls.json'
    # 每次导出当前结果，避免失败后留下可被误认为本次成功的旧 CSV。
    fields = ['rank', 'title', 'published', 'url', 'biz_id', 'evidence_url']
    with csv_path.with_suffix('.csv.tmp').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for rank, article in enumerate(result.get('articles', []), 1):
            writer.writerow({**{k: article.get(k, '') for k in fields}, 'rank': rank,
                             'evidence_url': 'https://mp.weixin.qq.com/'})
    csv_path.with_suffix('.csv.tmp').replace(csv_path)
    result.update({'csv_path': str(csv_path), 'json_path': str(json_path)})
    json_path.with_suffix('.json.tmp').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    json_path.with_suffix('.json.tmp').replace(json_path)
    return result
