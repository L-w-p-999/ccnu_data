"""显式文章链接的在线浏览器阅读与归档，不自动解决验证或读取现有用户配置。"""
from __future__ import annotations

import base64
import json
import random
import os
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urldefrag
from zoneinfo import ZoneInfo

from .parser import HOST, normalize_url, parse_article
from .collector import _image_bytes_valid, FILE_LIMIT, RUN_LIMIT


def run_browser(*, url, profile, headless=False, verify_wait_seconds=0, keep_verification_open=False, proxy=None):
    script = Path(__file__).with_suffix('.cjs')
    options = {'url': url, 'profile': str(profile), 'headless': headless,
               'verify_wait_seconds': verify_wait_seconds,
               'keep_verification_open': bool(keep_verification_open),
               'channel': os.environ.get('CCNU_BROWSER_CHANNEL', 'chrome')}
    if proxy:
        options['proxy'] = proxy
    env = os.environ.copy()
    modules = Path(__file__).resolve().parents[1] / 'ccnu_pilot/node_modules'
    env['NODE_PATH'] = str(modules) + (os.pathsep + env['NODE_PATH'] if env.get('NODE_PATH') else '')
    result = subprocess.run(['node', str(script)], input=json.dumps(options), capture_output=True,
                            text=True, env=env, timeout=100 + verify_wait_seconds)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or '浏览器采集失败')
    return json.loads(result.stdout)


def collect_url(repo, url, output, *, profile=None, headless=False, verify_wait_seconds=0,
                allow_history=False, keep_verification_open=False, proxy=None, runner=None,
                min_gap_seconds=3.5):
    url = normalize_url(url)
    output = Path(output)
    profile = Path(profile or output / 'browser-profile')
    repo.enqueue(url, 'explicit online browser', force=True)
    # 显式浏览器阅读独立于站点BFS/robots；仍按文章串行节流，并记录原始结果。
    # 全局最小间隔可通过配置降低（用户显式要求时），所有并行窗口共享同一预约时间轴。
    if isinstance(min_gap_seconds, bool) or not isinstance(min_gap_seconds, (int, float)) or not 0.5 <= min_gap_seconds <= 60:
        raise ValueError('min_gap_seconds必须为0.5—60秒')
    throttle_key = (proxy or {}).get('server') or 'direct'
    # 间隔随机化：在 [base, base*1.8] 内采样，避免每次恰好 3.5 秒的固定节奏。
    gap = min_gap_seconds * random.uniform(1.0, 1.8)
    stamp = repo.store.record_request(HOST, url, min_gap=gap, bucket=throttle_key)
    delay = repo.store.last_request(HOST, bucket=throttle_key) - time.time()
    if delay > 0:
        time.sleep(delay)
    try:
        result = (runner or run_browser)(url=url, profile=profile, headless=headless,
                                        verify_wait_seconds=verify_wait_seconds,
                                        keep_verification_open=keep_verification_open, proxy=proxy)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        repo.store.record_response(stamp, None, 'browser:error')
        with repo.db:
            repo.db.execute("UPDATE wx_jobs SET status='failed',detail=? WHERE url=?", (str(exc), url))
        raise
    status = result['status']
    repo.store.record_response(stamp, result.get('http_status'), 'browser:' + status)
    if status != 'ok':
        with repo.db:
            repo.db.execute('UPDATE wx_jobs SET status=?,detail=? WHERE url=?', (status, result.get('detail', ''), url))
        return {k: v for k, v in result.items() if k not in ('html', 'images')}
    resolved = normalize_url(result['url'])
    raw = result['html'].encode('utf-8')
    cutoff = None if allow_history else (datetime.now(ZoneInfo('Asia/Shanghai')).date() - timedelta(days=365)).isoformat()
    did = repo.capture(url, raw, resolved_url=resolved, cutoff=cutoff, max_bytes=32*1024*1024)
    received = 0
    asset_urls = {}
    for asset in repo.store.rows('SELECT url FROM wx_assets WHERE doc_id=?', (did,)):
        asset_urls.setdefault(urldefrag(asset['url'])[0], []).append(asset['url'])
    for image in result.get('images', []):
        data = base64.b64decode(image['data'], validate=True)
        received += len(data)
        if len(data)>FILE_LIMIT or received>RUN_LIMIT:
            break
        # 浏览器结果中的其他资源不能进入正文图片表。
        if _image_bytes_valid(data,image['mime']):
            for asset_url in asset_urls.get(urldefrag(image['url'])[0], []):
                repo.save_asset(did,asset_url,data,image['mime'])
    output.mkdir(parents=True, exist_ok=True)
    article = parse_article(raw, resolved)
    # 正文只存数据库一份；磁盘仅保留轻量元数据JSON，不再写HTML/TXT副本。
    row = repo.db.execute('SELECT content_status FROM wx_articles WHERE doc_id=?',(did,)).fetchone()
    saved = repo.db.execute('SELECT COUNT(*) FROM wx_assets WHERE doc_id=? AND data IS NOT NULL',(did,)).fetchone()[0]
    result = {'status':'ok','acquisition':'online_browser','html_source':result.get('html_source','rendered_dom'),'doc_id':did,'url':url,'title':article['title'],
              'account':article['account_name'],'published':article['published'],'body_chars':len(article['body']),
              'content_status':row['content_status'],'images_saved':saved}
    (output/(did+'.json')).write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    return result
