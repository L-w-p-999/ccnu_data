"""常驻专用Chrome逐篇消费正文队列；响应流与SQLite逐条提交。"""
from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import queue
import shutil
import subprocess
from collections import Counter, deque
import tempfile
import threading
import time

from .browser import collect_url
from .parser import HOST, normalize_url, parse_article

MAX_MESSAGE = 64 * 1024 * 1024


class ProxyQuotaExhausted(Exception):
    """代理提取接口明确返回额度/余量不足：必须停止本次爬取，不能继续用旧出口。"""


VIEWPORTS = [(1200, 900), (1280, 800), (1366, 768), (1440, 900), (1536, 864),
             (1600, 900), (1680, 1050), (1920, 1080), (2560, 1440)]
DEVICE_SCALES = [1, 1.25, 1.5, 2]
COLOR_SCHEMES = ['light', 'dark']


def fingerprint_candidates():
    """候选指纹组合：视口 × 像素比 × 配色方案；locale/时区保持中国区，避免明显异常。"""
    for width, height in VIEWPORTS:
        for scale in DEVICE_SCALES:
            for scheme in COLOR_SCHEMES:
                yield {'viewport': [width, height], 'device_scale_factor': scale,
                       'color_scheme': scheme, 'locale': 'zh-CN', 'timezone': 'Asia/Shanghai'}


def fingerprint_signature(fp):
    """把一套指纹压成可比较的字符串，用于会话记录与统计。"""
    viewport = fp.get('viewport') or [0, 0]
    return '|'.join(str(v) for v in (
        fp.get('ua_version') or '', f'{viewport[0]}x{viewport[1]}',
        fp.get('device_scale_factor'), fp.get('color_scheme'), fp.get('timezone'),
        fp.get('accept_language'), fp.get('hardware_concurrency'), fp.get('device_memory'),
        fp.get('webgl_vendor'), fp.get('dnt'),
    ))


def fingerprint_key(fp):
    return '|'.join([f"{fp['viewport'][0]}x{fp['viewport'][1]}", str(fp['device_scale_factor']),
                     fp['color_scheme'], fp['locale'], fp['timezone']])


FP_UA_VERSIONS = [141, 142, 143, 144, 145, 146, 147, 148]
FP_LANG = ['en-US,en;q=0.9', 'en-GB,en;q=0.8', 'en-CA,en;q=0.7', 'en-AU,en;q=0.6']
FP_VIEWPORTS = [[1920, 1080], [2560, 1440], [1600, 900], [1366, 768],
                [1536, 864], [1680, 1050], [1280, 800], [1440, 900]]
FP_SCALES = [2, 1.5, 1.25, 1]
FP_SCREENS = [[2560, 1440], [1920, 1080], [1600, 900], [1366, 768]]
FP_DEPTH = [24, 30]
FP_TZ = ['America/New_York', 'America/Los_Angeles', 'America/Chicago',
         'Europe/London', 'America/Toronto', 'Australia/Sydney']
FP_CORES = [4, 8, 12, 16]
FP_MEM = [4, 8, 16]
FP_GPU = [
    ('Google Inc. (NVIDIA)', 'ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)'),
    ('Google Inc. (Intel)', 'ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)'),
    ('Google Inc. (AMD)', 'ANGLE (AMD, AMD Radeon RX 580 Direct3D11 vs_5_0 ps_5_0, D3D11)'),
    ('Google Inc. (NVIDIA)', 'ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 SUPER Direct3D11 vs_5_0 ps_5_0, D3D11)'),
]


def generate_fingerprint_family(count=8, seed=0):
    """生成一组差异明显的极端指纹；相邻成员至少改动 10 项参数。"""
    members = []
    for i in range(count):
        k = i + seed
        version = FP_UA_VERSIONS[k % len(FP_UA_VERSIONS)]
        viewport = FP_VIEWPORTS[k % len(FP_VIEWPORTS)]
        screen = FP_SCREENS[(k + 1) % len(FP_SCREENS)]
        vendor, renderer = FP_GPU[k % len(FP_GPU)]
        members.append({
            'user_agent': (f'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                           f'(KHTML, like Gecko) Chrome/{version}.0.0.0 Safari/537.36'),
            'ua_version': version,
            'accept_language': FP_LANG[k % len(FP_LANG)],
            'viewport': list(viewport),
            'device_scale_factor': FP_SCALES[k % len(FP_SCALES)],
            'color_scheme': 'dark' if k % 2 == 0 else 'light',
            'locale': 'en-US',
            'timezone': FP_TZ[k % len(FP_TZ)],
            'platform': 'Win32',
            'hardware_concurrency': FP_CORES[k % len(FP_CORES)],
            'device_memory': FP_MEM[k % len(FP_MEM)],
            'screen_width': screen[0],
            'screen_height': screen[1],
            'color_depth': FP_DEPTH[k % len(FP_DEPTH)],
            'webgl_vendor': vendor,
            'webgl_renderer': renderer,
            'dnt': 1 if k % 3 == 0 else 0,
        })
    return members


FP_REAL_UA_VERSION = 158
FP_MAC_UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
             '(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36')
FP_REGIONS = {
    'cn': {'accept_language': 'zh-CN,zh;q=0.9', 'locale': 'zh-CN', 'timezones': ['Asia/Shanghai']},
    'us': {'accept_language': 'en-US,en;q=0.9', 'locale': 'en-US',
           'timezones': ['America/New_York', 'America/Los_Angeles', 'America/Chicago', 'America/Toronto']},
}
FP_VIEW_LIST = [[1440, 900], [1512, 982], [1680, 1050], [1920, 1080], [2560, 1440],
                [1728, 1117], [1280, 800], [1366, 768]]
FP_SCHEME_LIST = ['light', 'dark']
FP_CORE_LIST = [8, 10, 12]
FP_MEM_LIST = [8, 16]
FP_SCALE_LIST = [2, 1.5, 1]
FP_SCREEN_LIST = [[1440, 900], [1512, 982], [1680, 1050], [1920, 1080], [2560, 1600], [1280, 800]]
FP_DEPTH_LIST = [24, 30]
FP_DNT_LIST = [0, 1]


def fingerprint_space(region='cn'):
    r = FP_REGIONS.get(region) or FP_REGIONS['cn']
    return (len(FP_VIEW_LIST) * len(FP_SCALE_LIST) * len(FP_SCHEME_LIST) * len(r['timezones'])
            * len(FP_CORE_LIST) * len(FP_MEM_LIST) * len(FP_SCREEN_LIST)
            * len(FP_DEPTH_LIST) * len(FP_DNT_LIST))


def fingerprint_from_index(n, region='cn'):
    """按混合进制展开成与真实机器一致的指纹。

    真实 Chrome 158 + macOS + 真实 Apple GPU（不再伪造 WebGL），
    语言/时区跟随出口地区；序号先线性同余打散，避免相邻会话只差一项。
    """
    region = region if region in FP_REGIONS else 'cn'
    r = FP_REGIONS[region]
    space = fingerprint_space(region)
    n = (48271 * (n % space) + 12345) % space
    dims = [FP_VIEW_LIST, FP_SCALE_LIST, FP_SCHEME_LIST, r['timezones'],
            FP_CORE_LIST, FP_MEM_LIST, FP_SCREEN_LIST, FP_DEPTH_LIST, FP_DNT_LIST]
    parts = []
    for dim in dims:
        parts.append(dim[n % len(dim)])
        n //= len(dim)
    viewport, scale, scheme, tz, cores, mem, screen, depth, dnt = parts
    screen_w = max(int(screen[0]), int(viewport[0]))
    screen_h = max(int(screen[1]), int(viewport[1]))
    return {
        'user_agent': FP_MAC_UA,
        'ua_version': FP_REAL_UA_VERSION,
        'accept_language': r['accept_language'],
        'viewport': list(viewport),
        'device_scale_factor': scale,
        'color_scheme': scheme,
        'locale': r['locale'],
        'timezone': tz,
        'platform': 'MacIntel',
        'hardware_concurrency': cores,
        'device_memory': mem,
        'screen_width': screen_w,
        'screen_height': screen_h,
        'color_depth': depth,
        'dnt': dnt,
    }


def pick_fingerprint(repo, region='cn'):
    """用全局自增序号生成指纹：每个新建浏览器都拿到此前没用过的组合。"""
    with repo.db:
        repo.db.execute('CREATE TABLE IF NOT EXISTS wx_fingerprint_counter(id INTEGER PRIMARY KEY CHECK (id=1), value INTEGER NOT NULL)')
        repo.db.execute('INSERT OR IGNORE INTO wx_fingerprint_counter(id,value) VALUES(1,0)')
        repo.db.execute('UPDATE wx_fingerprint_counter SET value=value+1 WHERE id=1')
    seq = repo.db.execute('SELECT value FROM wx_fingerprint_counter WHERE id=1').fetchone()[0]
    return fingerprint_from_index(seq, region)


class BrowserSession:
    """一个Node工作进程拥有一个Chrome context，不读取个人浏览器配置。"""

    def __init__(self, profile, headless=False, verify_wait_seconds=0, viewport=None,
                 blink_automation_off=False, proxy=None, article_timeout_seconds=0, fingerprint=None,
                 user_agent=None, accept_language=None):
        if not 0 <= verify_wait_seconds <= 300:
            raise ValueError('verify_wait_seconds必须为0—300秒')
        if isinstance(article_timeout_seconds, bool) or not isinstance(article_timeout_seconds, int) \
                or not 0 <= article_timeout_seconds <= 300:
            raise ValueError('article_timeout_seconds必须为0—300秒')
        if fingerprint is not None:
            if not isinstance(fingerprint, dict) or not isinstance(fingerprint.get('viewport'), list):
                raise ValueError('fingerprint必须为含viewport的字典')
            viewport = fingerprint['viewport']
        if viewport is not None:
            viewport = list(viewport)
            if len(viewport) != 2 or not all(isinstance(v, int) and 320 <= v <= 4096 for v in viewport):
                raise ValueError('viewport必须为[宽,高]且各在320—4096之间')
        if proxy is not None:
            if not isinstance(proxy, dict) or not isinstance(proxy.get('server'), str) or not proxy['server']:
                raise ValueError('proxy必须为含server的字典，如{"server":"http://127.0.0.1:7890"}')
            proxy = {'server': proxy['server'],
                     **({'username': str(proxy['username'])} if proxy.get('username') else {}),
                     **({'password': str(proxy['password'])} if proxy.get('password') else {})}
        self.options = {'profile': str(Path(profile).resolve()), 'headless': bool(headless),
                        'verify_wait_seconds': verify_wait_seconds,
                        'article_timeout_seconds': article_timeout_seconds,
                        'channel': os.environ.get('CCNU_BROWSER_CHANNEL', 'chrome')}
        if viewport is not None:
            self.options['viewport'] = viewport
        if fingerprint is not None:
            self.options['fingerprint'] = fingerprint
        if user_agent:
            self.options['user_agent'] = str(user_agent)
        if accept_language:
            self.options['accept_language'] = str(accept_language)
        if blink_automation_off:
            # 对照试验选项：移除 navigator.webdriver 自动化标记，仅按用户明确要求启用。
            self.options['blink_automation_off'] = True
        if proxy is not None:
            # Playwright 默认不跟随系统代理，需要显式传入出口。
            self.options['proxy'] = proxy
        self.timeout = 100 + verify_wait_seconds
        self.process = None
        self.stderr_file = None
        self.responses = queue.Queue(maxsize=1)
        self.stop_reader = threading.Event()
        self.reader = None

    def __enter__(self):
        env = os.environ.copy()
        modules = Path(__file__).resolve().parents[1]/'ccnu_pilot/node_modules'
        env['NODE_PATH'] = str(modules)+(os.pathsep+env['NODE_PATH'] if env.get('NODE_PATH') else '')
        self.stderr_file = tempfile.TemporaryFile()
        try:
            self.process = subprocess.Popen(['node', str(Path(__file__).with_name('browser_worker.cjs'))],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr_file, env=env)
            self.reader = threading.Thread(target=self._read_responses, args=(self.process.stdout,), daemon=True)
            self.reader.start()
            ready = self._exchange({'action': 'init', **self.options}, timeout=45)
            if ready.get('status') != 'ready':
                raise RuntimeError(ready.get('detail') or 'Chrome工作进程未启动')
            return self
        except BaseException:
            self.close()
            raise

    def _read_responses(self, stream):
        """管道使用线程读，兼容Windows；每次最多保留一个有界响应。"""
        while not self.stop_reader.is_set():
            try:
                raw = stream.readline(MAX_MESSAGE+1)
                if not raw:
                    result = RuntimeError('Chrome工作进程在返回正文前退出')
                elif len(raw) > MAX_MESSAGE:
                    result = RuntimeError('Chrome工作进程响应超过64MiB')
                else:
                    result = raw
            except (OSError, ValueError):
                result = RuntimeError('Chrome工作进程通信失败')
            while not self.stop_reader.is_set():
                try:
                    self.responses.put(result, timeout=0.2)
                    break
                except queue.Full:
                    continue
            if isinstance(result, Exception):
                return

    def _exchange(self, request, *, timeout=None):
        if self.process is None or self.process.poll() is not None:
            raise RuntimeError('Chrome工作进程已退出')
        try:
            self.process.stdin.write((json.dumps(request, ensure_ascii=False)+'\n').encode())
            self.process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise RuntimeError('Chrome工作进程通信失败') from exc
        try:
            raw = self.responses.get(timeout=timeout if timeout is not None else self.timeout)
        except queue.Empty:
            self.close()
            raise TimeoutError('Chrome工作进程响应超时') from None
        if isinstance(raw, Exception):
            self.close()
            raise raw
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise RuntimeError('Chrome工作进程返回无效JSON') from exc
        if not isinstance(result, dict) or not isinstance(result.get('status'), str):
            raise RuntimeError('Chrome工作进程返回无效状态')
        return result

    def fetch(self, url):
        return self._exchange({'action': 'fetch', 'url': normalize_url(url)})

    def close(self):
        self.stop_reader.set()
        process, self.process = self.process, None
        if process is not None:
            try:
                if process.poll() is None:
                    try:
                        process.stdin.write(b'{"action":"close"}\n')
                        process.stdin.flush()
                        process.stdin.close()
                        process.wait(timeout=5)
                    except (OSError, subprocess.TimeoutExpired):
                        process.terminate()
                        try:
                            process.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=3)
            finally:
                for pipe in (process.stdin, process.stdout):
                    if pipe is not None and not pipe.closed:
                        pipe.close()
        if self.reader is not None:
            self.reader.join(timeout=1)
            self.reader = None
        if self.stderr_file is not None:
            self.stderr_file.close()
            self.stderr_file = None

    def __exit__(self, *args):
        self.close()


def _round_robin_by_account(jobs):
    """按公众号轮询排列任务，避免同一个号连续扎堆。"""
    buckets = {}
    order = []
    for job in jobs:
        aid = job['expected_account']
        if aid not in buckets:
            buckets[aid] = []
            order.append(aid)
        buckets[aid].append(job)
    out = []
    while order:
        remaining = []
        for aid in order:
            bucket = buckets[aid]
            out.append(bucket.pop(0))
            if bucket:
                remaining.append(aid)
            else:
                buckets.pop(aid, None)
        order = remaining
    return out


def fetch_batch(repo, output, *, limit=1000, profile=None, headless=False,
                verify_wait_seconds=0, account_ids=None, resume=False, retry_failed=False,
                session_factory=BrowserSession, shard=None, viewport=None, blink_automation_off=False,
                article_timeout_seconds=0, max_verification_skips=0, min_gap_seconds=3.5, proxy=None,
                verification_rotate=False, error_rotate=False, max_consecutive_errors=5,
                verification_window=10, verification_window_max=5,
                clear_pause_only=False, max_verification_attempts=3,
                url_cooldown_seconds=21600, fingerprint=None, fingerprint_region='cn', user_agent=None,
                accept_language=None, account_quota=0):
    """消费指定来源pending任务；失败不丢旧正文，验证停站须显式解除。

    多进程并行时每篇开始前检查全局停批：任一分片触发验证码/限流写入 host_pauses 后，
    其余分片在下一篇请求前自动停下，避免继续触发平台限制。
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError('limit必须为正整数')
    if not 0 <= verify_wait_seconds <= 300:
        raise ValueError('verify_wait_seconds必须为0—300秒')
    if isinstance(account_quota, bool) or not isinstance(account_quota, int) or account_quota < 0:
        raise ValueError('account_quota必须为非负整数')
    if isinstance(article_timeout_seconds, bool) or not isinstance(article_timeout_seconds, int) \
            or not 0 <= article_timeout_seconds <= 300:
        raise ValueError('article_timeout_seconds必须为0—300秒')
    if isinstance(max_verification_skips, bool) or not isinstance(max_verification_skips, int) or max_verification_skips < 0:
        raise ValueError('max_verification_skips必须为非负整数')
    if isinstance(min_gap_seconds, bool) or not isinstance(min_gap_seconds, (int, float)) or not 0.5 <= min_gap_seconds <= 60:
        raise ValueError('min_gap_seconds必须为0.5—60秒')
    output = Path(output)
    scope, where = _scope(account_ids, shard, _has_shard_map(repo))
    params = scope or []
    with repo.db:
        # 冷却表：同一 URL 多次验证后进入冷却，避免同一批 URL 被无限重试。
        repo.db.execute('CREATE TABLE IF NOT EXISTS wx_url_cooldown(url TEXT PRIMARY KEY, until REAL NOT NULL)')
        if resume:
            repo.db.execute('DELETE FROM host_pauses WHERE host=?', (HOST,))
            if not clear_pause_only:
                # 已有正文的 URL 不再因验证状态整批回队：重抓不会产生新文档。
                repo.db.execute("UPDATE wx_jobs SET status='pending',detail='',attempts=0 WHERE status IN ('needs_verification','restricted','rate_limited','needs_login','cooldown')"
                                " AND url NOT IN (SELECT url FROM wx_aliases)"+where,params)
                repo.db.execute('DELETE FROM wx_url_cooldown')
        if retry_failed:
            # identity_mismatch 是延后认领的终态，不随换 IP 整批重抓。
            repo.db.execute("UPDATE wx_jobs SET status='pending',detail='',attempts=0 WHERE status IN ('failed','timeout','unavailable','browser_error')"
                            " AND url NOT IN (SELECT url FROM wx_aliases)"+where,params)
        # 冷却到期的 URL 自动回到队列。
        repo.db.execute("""UPDATE wx_jobs SET status='pending', attempts=0, detail=''
            WHERE status='cooldown' AND url IN (SELECT url FROM wx_url_cooldown WHERE until<=?)""", (time.time(),))
        repo.db.execute('DELETE FROM wx_url_cooldown WHERE until<=?', (time.time(),))
    pending_sql = "SELECT * FROM wx_jobs WHERE status='pending'"+where+' ORDER BY rowid'
    def pending():
        return repo.store.rows(pending_sql, params)
    def unresolved():
        return repo.db.execute("SELECT COUNT(*) FROM wx_jobs WHERE status NOT IN ('done','media_only','deleted','skipped')"+where, params).fetchone()[0]
    stats = {'status': 'ok', 'attempted': 0, 'succeeded': 0, 'terminal': 0, 'failed': 0,
             'remaining': len(pending()), 'unresolved': unresolved(), 'results': []}
    if repo.store.is_paused(HOST):
        return {**stats, 'status': 'paused'}
    jobs = pending()[:limit]
    if account_quota:
        jobs = _round_robin_by_account(jobs)
    if not jobs:
        if stats['unresolved']:
            stats['status'] = 'incomplete'
        return stats
    profile = Path(profile or output.parent/'wechat_browser_profile')
    with repo.db:
        repo.db.execute('''CREATE TABLE IF NOT EXISTS wx_browser_unreadable(
            url TEXT PRIMARY KEY, status TEXT NOT NULL, http_status INTEGER,
            html BLOB NOT NULL, sha256 TEXT NOT NULL, captured REAL NOT NULL)''')
    def save_unreadable(original, url):
        archive = output/'unreadable'
        archive.mkdir(parents=True, exist_ok=True)
        stem = hashlib.sha256(url.encode()).hexdigest()[:20]
        raw = original.get('html', '').encode('utf-8')
        (archive/(stem+'.html')).write_bytes(raw)
        meta = {k: v for k, v in original.items() if k not in {'html', 'images'}}
        meta['requested_url'] = url
        (archive/(stem+'.json')).write_text(json.dumps(meta, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
        with repo.db:
            repo.db.execute('INSERT OR REPLACE INTO wx_browser_unreadable VALUES(?,?,?,?,?,?)',
                (url, original['status'], original.get('http_status'), raw, hashlib.sha256(raw).hexdigest(), time.time()))
        return raw
    consecutive_verifications = 0
    consecutive_errors = 0
    recent = deque(maxlen=max(1, verification_window))
    if fingerprint is None:
        fingerprint = pick_fingerprint(repo, fingerprint_region)
    with repo.db:
        repo.db.execute('CREATE TABLE IF NOT EXISTS wx_browser_sessions('
                        'id INTEGER PRIMARY KEY AUTOINCREMENT, profile TEXT NOT NULL, '
                        'fingerprint TEXT NOT NULL, created REAL NOT NULL)')
        repo.db.execute('INSERT INTO wx_browser_sessions(profile,fingerprint,created) VALUES(?,?,?)',
                        (str(profile), fingerprint_signature(fingerprint), time.time()))
    with session_factory(profile=profile, headless=headless, verify_wait_seconds=verify_wait_seconds,
                              viewport=viewport, blink_automation_off=blink_automation_off,
                              article_timeout_seconds=article_timeout_seconds, proxy=proxy,
                              fingerprint=fingerprint, user_agent=user_agent,
                              accept_language=accept_language) as session:
        account_counts = Counter()
        quota_hit = False
        for job in jobs:
            account = job['expected_account']
            if account_quota and account_counts[account] >= account_quota:
                quota_hit = True
                continue
            if repo.store.is_paused(HOST):
                stats['failed'] += 1
                stats['results'].append({'url': job['url'], 'status': 'paused_by_peer'})
                stats['status'] = 'paused'
                break
            url = job['url']
            stats['attempted'] += 1
            account_counts[account] += 1
            terminal_response = None
            def runner(**kwargs):
                nonlocal terminal_response
                result = session.fetch(url)
                if result.get('http_status') in (401, 403, 429):
                    result = {**result, 'status': 'restricted', 'detail': f"HTTP {result['http_status']}"}
                elif result.get('status') == 'media_only':
                    terminal_response = result
                    parsed = parse_article(result.get('html', ''), result['url'])
                    if not parsed['blocks']:
                        return result
                    return {**result, 'status': 'ok'}
                elif result.get('status') == 'deleted':
                    terminal_response = result
                return result
            try:
                result = collect_url(repo, url, output, profile=profile, headless=headless,
                    verify_wait_seconds=verify_wait_seconds, allow_history=True, runner=runner,
                    proxy=proxy, min_gap_seconds=min_gap_seconds)
            except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
                with repo.db:
                    repo.db.execute("UPDATE wx_jobs SET status='failed',detail=? WHERE url=?", (str(exc), url))
                stats['failed'] += 1
                stats['results'].append({'url': url, 'status': 'failed', 'detail': str(exc)})
                stats['status'] = 'incomplete'
                break
            if result.get('status') == 'browser_error':
                consecutive_errors += 1
            else:
                consecutive_errors = 0
            if consecutive_errors >= max_consecutive_errors and error_rotate:
                # 连续浏览器错误通常是代理隧道失效：立即要求换 IP，而不是继续空转。
                stats['failed'] += 1
                stats['results'].append(result)
                stats['status'] = 'rotate'
                stats['stop_reason'] = 'browser_error_rotate'
                break
            recent.append(1 if result.get('status') == 'needs_verification' else 0)
            if (verification_rotate and len(recent) >= verification_window
                    and sum(recent) > verification_window_max):
                # 滑动窗口：最近 10 次里验证超过 5 次，立即换 IP（不必等连续 10 次）。
                stats['failed'] += 1
                stats['results'].append(result)
                stats['status'] = 'rotate'
                stats['stop_reason'] = 'verification_window_rotate'
                break
            if result.get('status') == 'needs_verification' and max_verification_attempts > 0:
                # 单 URL 累计验证次数上限：达到后进入冷却，不再参与本轮，避免同一批 URL 死循环。
                with repo.db:
                    row = repo.db.execute('SELECT attempts FROM wx_jobs WHERE url=?', (url,)).fetchone()
                    attempts = int(row[0] if row else 0) + 1
                    # 每次验证都要把计数落库，否则下次仍从 0 开始，冷却永远不会触发。
                    repo.db.execute('UPDATE wx_jobs SET attempts=? WHERE url=?', (attempts, url))
                    if attempts >= max_verification_attempts:
                        repo.db.execute("UPDATE wx_jobs SET status='cooldown',attempts=?,detail=? WHERE url=?",
                                        (attempts, f'验证页{attempts}次，冷却后重试', url))
                        repo.db.execute('INSERT OR REPLACE INTO wx_url_cooldown(url,until) VALUES(?,?)',
                                        (url, time.time()+url_cooldown_seconds))
            if result['status'] != 'needs_verification':
                consecutive_verifications = 0
            if result['status'] == 'needs_verification' and max_verification_skips > 0:
                # 单篇验证不整批停：等满 verify_wait_seconds 后标记该篇并切下一篇。
                # 连续撞验证达到上限才持久停批，防止 IP 已被限制时继续扫全量。
                consecutive_verifications += 1
                stats['failed'] += 1
                stats['results'].append(result)
                if consecutive_verifications < max_verification_skips:
                    if stats['status'] == 'ok':
                        stats['status'] = 'incomplete'
                    continue
                if verification_rotate:
                    # 每个 worker 独立轮换：销毁 profile 冷却后重开，不写全局停批，避免拖停其他 worker。
                    stats['status'] = 'rotate'
                    stats['stop_reason'] = 'verification_rotate'
                    break
            if result['status'] in {'needs_verification', 'restricted', 'rate_limited', 'needs_login'}:
                with repo.db:
                    repo.db.execute('INSERT OR REPLACE INTO host_pauses(host,url,status,retry_after) VALUES(?,?,?,?)',
                        (HOST, url, result['status'], ''))
                stats['status'] = 'paused'
                stats['failed'] += 1
                stats['results'].append(result)
                break
            if terminal_response is not None:
                original = terminal_response
                raw = save_unreadable(original, url)
                if original['status'] == 'deleted':
                    repo.mark_deleted(url, raw)
                elif result.get('status') == 'media_only':
                    parsed = parse_article(raw, result['url'])
                    account, _ = repo.claim(parsed, url, result['url'])
                    if not account:
                        result = {**result, 'status': 'identity_mismatch'}
                        with repo.db:
                            repo.db.execute("UPDATE wx_jobs SET status='identity_mismatch',detail='媒体帖未通过来源身份核对' WHERE url=?", (url,))
                    else:
                        with repo.db:
                            repo.db.execute("UPDATE wx_jobs SET status='media_only',detail='媒体无可读正文，原件已归档' WHERE url=?", (url,))
                elif result.get('content_status') != 'unverified':
                    with repo.db:
                        repo.db.execute("UPDATE wx_jobs SET status='media_only',detail='图片或媒体无可读正文' WHERE url=?", (url,))
                    result = {**result, 'status': 'media_only'}
                if original['status'] == 'deleted' or result['status'] == 'media_only':
                    stats['terminal'] += 1
                    stats['results'].append(result)
                    continue
            if result['status'] == 'ok' and result.get('content_status') == 'unverified':
                result = {**result, 'status': 'identity_mismatch'}
                with repo.db:
                    repo.db.execute("UPDATE wx_jobs SET status='identity_mismatch',detail='文章未通过来源身份核对' WHERE url=?", (url,))
            if result['status'] == 'ok':
                stats['succeeded'] += 1
            else:
                stats['failed'] += 1
                stats['status'] = 'incomplete'
            stats['results'].append(result)
    if account_counts:
        with repo.db:
            repo.db.execute('CREATE TABLE IF NOT EXISTS wx_session_accounts('
                            'id INTEGER PRIMARY KEY AUTOINCREMENT, profile TEXT NOT NULL, fingerprint TEXT NOT NULL, '
                            'account_id TEXT NOT NULL, count INTEGER NOT NULL, created REAL NOT NULL)')
            for aid, count in account_counts.items():
                repo.db.execute('INSERT INTO wx_session_accounts(profile,fingerprint,account_id,count,created) '
                                'VALUES(?,?,?,?,?)',
                                (str(profile), fingerprint_signature(fingerprint), aid, count, time.time()))
    if account_quota and quota_hit and verification_rotate and pending() and stats['status'] in {'ok', 'incomplete'}:
        stats['status'] = 'rotate'
        stats['stop_reason'] = 'account_quota_rotate'
    stats['remaining'] = len(pending())
    stats['unresolved'] = unresolved()
    if stats['unresolved'] and stats['status'] == 'ok':
        stats['status'] = 'incomplete'
    return stats


def _pause_reason(repo):
    for row in repo.store.pauses():
        if row['host'] == HOST and row.get('status'):
            return row['status']
    return None


def _has_shard_map(repo):
    try:
        row = repo.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wx_shard_assign'").fetchone()
        return bool(row)
    except Exception:
        return False


def _scope(account_ids, shard=None, shard_map=False):
    scope = list(dict.fromkeys(account_ids)) if account_ids is not None else None
    parts = []
    if scope is not None:
        parts.append('expected_account IN (' + ','.join('?' for _ in scope) + ')')
    if shard is not None:
        count, index = shard
        if not isinstance(count, int) or not isinstance(index, int) or count < 1 or not 0 <= index < count:
            raise ValueError('shard必须为(总数,下标)，0<=下标<总数')
        if shard_map:
            # 已按 rowid 顺序轮转预分配（tools/ccnu_wechat_assign_shards.py）：
            # 分配过的按表走，之后新入队的仍按取模兜底。
            parts.append(f"(url IN (SELECT url FROM wx_shard_assign WHERE shard={index})"
                         f" OR (url NOT IN (SELECT url FROM wx_shard_assign) AND (rowid % {count}) = {index}))")
        else:
            parts.append(f'(rowid % {count}) = {index}')
    where = (' AND ' + ' AND '.join(parts)) if parts else ''
    return scope, where


def rotated_proxy(current, proxy_provider, rotations):
    """第二轮验证轮换时才换 IP；第一轮只换 profile。rotations 从 1 开始计。"""
    if proxy_provider is not None and rotations % 2 == 0:
        candidate = proxy_provider()
        if candidate:
            return candidate
    return current


def fetch_batch_resilient(repo, output, *, limit=1000, profile=None, headless=False,
                          verify_wait_seconds=0, account_ids=None, resume=False, retry_failed=False,
                          session_factory=BrowserSession, max_crash_restarts=5, crash_cooldown_seconds=60,
                          verification_retries=2, verification_cooldown_seconds=1800,
                          restart_cap_per_hour=6, rotate_profile_on_restart=True,
                          max_article_attempts=3, shard=None, viewport=None, blink_automation_off=False,
                          article_timeout_seconds=0, max_verification_skips=0, min_gap_seconds=3.5, proxy=None,
                          verification_rotate=False, proxy_provider=None,
                          error_rotate=False, max_consecutive_errors=5,
                          verification_window=10, verification_window_max=5,
                          clear_pause_only=False, max_verification_attempts=3,
                          url_cooldown_seconds=21600, fingerprint=None, fingerprints=None, fingerprint_region='cn',
                          account_quota=0, rotation_min_interval_seconds=0,
                          user_agent=None, accept_language=None,
                          sleep_fn=time.sleep, clock=time.time):
    """监督式批量采集：本地故障销毁浏览器冷却后换新配置续跑；验证码按冷却限次数；限流立即停批。

    退出类别与决定纪律：
    - 当轮抛异常（Chrome 进程崩溃/通信失败/超时并标记 failed 的任务）：冷却后换新 profile 自动重开，
      只把当轮 failed 的 URL 重新入队，成功项与 identity_mismatch 等终态不重试。
      单篇连续失败达到 max_article_attempts 次后标记 skipped（保留最后一次异常详情），
      不再重试也不再消耗浏览器重建预算，队列继续推进。
    - needs_verification / restricted / HTTP 限流提示：清 host_pauses 前先按 verification_cooldown
      冷却，最多自动重试 verification_retries 轮；仍失败保留停批（留人工解除）。
    - rate_limited / needs_login：绝不自动重开，立即持久停批返回。
    - 所有重启计入小时窗口上限 restart_cap_per_hour，超限停止留人工；冷却时长记录进结果。
    断点续跑由 SQLite 权威状态保证：成功项 status='done' 不会重抓，skipped 不算未解决。
    """
    for name, value in {'max_crash_restarts': max_crash_restarts, 'verification_retries': verification_retries,
                        'crash_cooldown_seconds': crash_cooldown_seconds,
                        'verification_cooldown_seconds': verification_cooldown_seconds,
                        'restart_cap_per_hour': restart_cap_per_hour,
                        'max_article_attempts': max_article_attempts}.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f'{name}必须为非负整数')
    output = Path(output)
    scope, where = _scope(account_ids, shard, _has_shard_map(repo))
    params = scope or []
    def pending():
        return repo.store.rows("SELECT * FROM wx_jobs WHERE status='pending'" + where + ' ORDER BY rowid', params)
    def unresolved():
        return repo.db.execute("SELECT COUNT(*) FROM wx_jobs WHERE status NOT IN ('done','media_only','deleted','skipped')" + where, params).fetchone()[0]
    base_profile = Path(profile) if profile is not None else output.parent / 'wechat_browser_profile'
    aggregate = {'status': 'ok', 'attempted': 0, 'succeeded': 0, 'terminal': 0, 'failed': 0,
                 'skipped': 0, 'restarts': 0, 'verification_retries_used': 0, 'sleep_seconds': 0,
                 'ip_rotation_skipped': 0, 'stop_reason': None}
    restarts = []
    def rotate_from(previous):
        """换新 profile 前删除上一个 restart 目录，避免长期运行累积几十 GB 缓存。"""
        previous = Path(previous)
        if (previous != base_profile and previous.parent == base_profile.parent
                and previous.name.startswith(base_profile.name + '.restart')):
            shutil.rmtree(previous, ignore_errors=True)
        return base_profile.parent / (base_profile.name + f'.restart{len(restarts)}')
    def cap_exceeded():
        return len([t for t in restarts if clock() - t <= 3600]) >= restart_cap_per_hour
    crash_left = max_crash_restarts
    verify_left = verification_retries
    last_ip_rotation = 0.0
    current_profile = base_profile
    current_proxy = proxy
    rotations = 0
    fp_index = 0
    verify_rotations = 0
    auto_resume = False
    while True:
        if fingerprints:
            fingerprint = fingerprints[fp_index % len(fingerprints)]
        try:
            stats = fetch_batch(repo, output, limit=limit, profile=current_profile, headless=headless,
                                verify_wait_seconds=verify_wait_seconds, account_ids=account_ids,
                                resume=resume or auto_resume, retry_failed=retry_failed,
                                session_factory=session_factory, shard=shard, viewport=viewport,
                                blink_automation_off=blink_automation_off,
                                article_timeout_seconds=article_timeout_seconds,
                                max_verification_skips=max_verification_skips,
                                min_gap_seconds=min_gap_seconds, proxy=current_proxy,
                                verification_rotate=verification_rotate,
                                error_rotate=error_rotate, max_consecutive_errors=max_consecutive_errors,
                                verification_window=verification_window,
                                verification_window_max=verification_window_max,
                                clear_pause_only=clear_pause_only,
                                max_verification_attempts=max_verification_attempts,
                                url_cooldown_seconds=url_cooldown_seconds,
                                fingerprint=fingerprint, fingerprint_region=fingerprint_region,
                                user_agent=user_agent, accept_language=accept_language,
                                account_quota=account_quota)
            auto_resume = False
            retry_failed = False
            broken = False
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            stats = {'status': 'broken', 'attempted': 0, 'succeeded': 0, 'terminal': 0,
                     'failed': 1, 'results': []}
            broken = True
        for field in ('attempted', 'succeeded', 'terminal', 'failed'):
            aggregate[field] += stats.get(field, 0)
        outcome = stats['status']
        if outcome == 'ok':
            break
        if outcome == 'rotate':
            reason = stats.get('stop_reason')
            if (reason == 'browser_error_rotate' and rotation_min_interval_seconds > 0
                    and clock() - last_ip_rotation < rotation_min_interval_seconds):
                # 换 IP 最小间隔：距上次换 IP 不足 N 秒时不再提取新 IP，也不重建浏览器，
                # 保持当前出口把失败 URL 重排后继续抓，避免坏 IP 密集时反复重建烧额度。
                aggregate['ip_rotation_skipped'] = aggregate.get('ip_rotation_skipped', 0) + 1
                retry_failed = True
                sleep_fn(min(crash_cooldown_seconds, 5))
                continue
            rotations += 1
            cooldown = crash_cooldown_seconds if reason == 'browser_error_rotate' else verification_cooldown_seconds
            aggregate['sleep_seconds'] += cooldown
            restarts.append(clock())
            aggregate['restarts'] = len(restarts)
            if cap_exceeded():
                aggregate.update(status='stopped', stop_reason='restart_cap')
                break
            sleep_fn(cooldown)
            # 验证轮换不重置 needs_verification：失败 URL 留在原状态，worker 继续抓后面的新 URL。
            auto_resume = reason == 'browser_error_rotate'
            if rotate_profile_on_restart:
                current_profile = rotate_from(current_profile)
            fp_index += 1
            if reason == 'browser_error_rotate':
                # 只有连续 N 次浏览器错误（IP 失效）才换 IP，并重试失败项。
                retry_failed = True
                aggregate['error_rotations'] = aggregate.get('error_rotations', 0) + 1
                if proxy_provider is not None:
                    # 额度/余量不足时由 provider 抛 ProxyQuotaExhausted，直接终止本次采集。
                    candidate = proxy_provider()
                    if candidate:
                        current_proxy = candidate
                        last_ip_rotation = clock()
                        aggregate['proxy_rotations'] = aggregate.get('proxy_rotations', 0) + 1
            else:
                # 验证/账号配额轮换只重建浏览器（换指纹），不换 IP。
                if reason == 'account_quota_rotate':
                    aggregate['account_quota_rotations'] = aggregate.get('account_quota_rotations', 0) + 1
                else:
                    verify_rotations += 1
                    aggregate['verification_rotations'] = verify_rotations
            continue
        if outcome == 'paused':
            reason = _pause_reason(repo)
            if reason in ('rate_limited', 'needs_login'):
                aggregate.update(status='paused', stop_reason=reason or 'paused')
                break
            if verify_left <= 0:
                aggregate.update(status='stopped', stop_reason='verification_retries_exhausted')
                break
            if cap_exceeded():
                aggregate.update(status='stopped', stop_reason='restart_cap')
                break
            verify_left -= 1
            aggregate['verification_retries_used'] += 1
            restarts.append(clock())
            aggregate['restarts'] = len(restarts)
            aggregate['sleep_seconds'] += verification_cooldown_seconds
            sleep_fn(verification_cooldown_seconds)
            auto_resume = True
            if rotate_profile_on_restart:
                current_profile = rotate_from(current_profile)
            continue
        failed_now = [r['url'] for r in stats.get('results', []) if r.get('status') == 'failed']
        if not broken and not failed_now:
            aggregate.update(status='incomplete', stop_reason='unresolved_non_crash')
            break
        if crash_left <= 0:
            aggregate.update(status='stopped', stop_reason='crash_restarts_exhausted')
            break
        if cap_exceeded():
            aggregate.update(status='stopped', stop_reason='restart_cap')
            break
        # 单篇连续失败预算：达到 max_article_attempts 的标记 skipped 并保留异常详情，
        # 其余重新入队等待重建后续跑；全部被跳过时无需重建浏览器，直接继续队列。
        retry_urls = []
        if failed_now:
            placeholders = ','.join('?' for _ in failed_now)
            rows = repo.store.rows('SELECT url,attempts,detail FROM wx_jobs WHERE url IN (' + placeholders + ')', failed_now)
            by_url = {r['url']: r for r in rows}
            with repo.db:
                for url in failed_now:
                    row = by_url.get(url) or {}
                    attempts = int(row.get('attempts') or 0) + 1
                    if attempts >= max_article_attempts:
                        detail = ((row.get('detail') or '') or '浏览器或入库失败') + f' |连续失败{attempts}次已跳过'
                        repo.db.execute("UPDATE wx_jobs SET status='skipped',attempts=?,detail=? WHERE url=?",
                                        (attempts, detail, url))
                        aggregate['skipped'] += 1
                    else:
                        repo.db.execute("UPDATE wx_jobs SET status='pending',attempts=?,detail='' WHERE url=?",
                                        (attempts, url))
                        retry_urls.append(url)
        if not broken and not retry_urls:
            continue
        crash_left -= 1
        restarts.append(clock())
        aggregate['restarts'] = len(restarts)
        aggregate['sleep_seconds'] += crash_cooldown_seconds
        sleep_fn(crash_cooldown_seconds)
        if rotate_profile_on_restart:
            current_profile = rotate_from(current_profile)
        fp_index += 1
    aggregate['remaining'] = len(pending())
    aggregate['unresolved'] = unresolved()
    if aggregate['unresolved'] and aggregate['status'] == 'ok':
        aggregate['status'] = 'incomplete'
    return aggregate
