"""DataX名称→账号/全量URL映射→常驻Chrome→SQLite→模型知识库交付。"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from ccnu_pilot.storage import Store
from ccnu_wechat.repository import Repository,load_accounts
from ccnu_wechat.browser_batch import ProxyQuotaExhausted
from ccnu_wechat.datax import discover,export_mappings,load_names,discovery_status,TABS
from ccnu_wechat.datax_client import DataXClient,DataXError
from ccnu_wechat.source_policy import eligible
from ccnu_wechat_pilot import crawl_lock
from ccnu_kb.pipeline import PipelineConfig,load_dotenv_if_present,run_pipeline

ROOT=Path(__file__).resolve().parents[1]
VIEWPORT_VARIANTS = ((1200, 900), (1280, 800), (1366, 768), (1440, 900), (1536, 864))


def parse_proxy(value):
    """解析 --proxy 参数：http(s)://[user:pass@]host[:port]。凭据只留在进程内，不落盘。"""
    from urllib.parse import urlsplit
    if not isinstance(value, str) or not value.strip():
        return None
    u = urlsplit(value.strip())
    if u.scheme not in ('http', 'https', 'socks5', 'socks5h') or not u.hostname:
        raise ValueError('--proxy 须为 http(s):// 或 socks5(h)://[user:pass@]host[:port]')
    # Chromium 只接受 socks5://（本身即远端解析域名）；socks5h 统一映射过去。
    scheme = 'socks5' if u.scheme == 'socks5h' else u.scheme
    default_port = {'http': 80, 'https': 443, 'socks5': 1080}[scheme]
    server = f"{scheme}://{u.hostname}:{u.port or default_port}"
    result = {'server': server}
    if u.username:
        result['username'] = u.username
    if u.password is not None:
        result['password'] = u.password
    return result


def kdl_proxy_provider(api_url, username, password, *, timeout=15, fetch=None):
    """快代理 dps 提取回调：每调用一次取一个新 IP，失败返回 None（保持当前代理）。"""
    def provider():
        try:
            raw = (fetch or (lambda url: __import__('urllib.request').request.urlopen(url, timeout=timeout).read()))(api_url)
        except Exception:
            return None
        ip = ''
        try:
            payload = json.loads(raw)
            ip = payload['data']['proxy_list'][0]
        except Exception:
            # 兼容 result_type=text&split=1：响应是逐行 ip:port 纯文本。
            text = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else str(raw)
            for line in text.splitlines():
                line = line.strip()
                host, sep, port = line.partition(':')
                if sep and port.isdigit() and host.count('.') == 3:
                    ip = line
                    break
        if not ip:
            return None
        return {'server': f'http://{ip}', 'username': username, 'password': password}
    return provider


def _juliang_extract(api_url, timeout, fetch):
    """从单个巨量提取链接取一个 IP。额度不足抛 ProxyQuotaExhausted，其他失败返回 None。"""
    try:
        raw = (fetch or (lambda url: __import__('urllib.request').request.urlopen(url, timeout=timeout).read()))(api_url)
        payload = json.loads(raw)
    except Exception:
        return None
    proxies = (payload.get('data') or {}).get('proxy_list') or []
    if proxies:
        return {'server': f'http://{proxies[0]}'}
    code = payload.get('code')
    msg = str(payload.get('msg') or payload.get('message') or '')
    if code == 408 or any(word in msg for word in ('余量', '额度', '可用')):
        raise ProxyQuotaExhausted(msg or f'code={code}')
    return None


def juliangip_provider(api_url, *, timeout=15, fetch=None):
    """巨量代理 dynamic/getips 回调：auto_white=1 时无需代理账号密码。

    接口明确返回“无可用余量/额度不足”（通常是 filter=1 的唯一 IP 池耗尽）时，
    抛 ProxyQuotaExhausted 终止本次爬取；其他网络或格式错误仍返回 None，
    由上层保留当前代理继续抓。
    """
    def provider():
        return _juliang_extract(api_url, timeout, fetch)
    return provider


def _next_extract_seq(db_path):
    """多个 worker 进程共享的提取序号；SQLite 原子自增，返回从 1 开始的序号。"""
    con = sqlite3.connect(str(db_path), timeout=30)
    try:
        con.execute('PRAGMA busy_timeout=30000')
        with con:
            con.execute('CREATE TABLE IF NOT EXISTS wx_proxy_extract_seq('
                        'id INTEGER PRIMARY KEY CHECK(id=1), n INTEGER NOT NULL DEFAULT 0)')
            con.execute('INSERT INTO wx_proxy_extract_seq(id,n) VALUES(1,1) '
                        'ON CONFLICT(id) DO UPDATE SET n=n+1')
            return con.execute('SELECT n FROM wx_proxy_extract_seq WHERE id=1').fetchone()[0]
    finally:
        con.close()


def alternating_juliangip_provider(primary_url, secondary_url, *, db_path, batch=15, timeout=15, fetch=None):
    """两家运营商按提取次数轮换：前 batch 个用 primary，接下来 batch 个用 secondary，循环。

    序号写在 db_path 的 wx_proxy_extract_seq 表里，所有 worker 进程共同计数。
    当前链接额度不足时自动改用另一家；两家都取不到才抛 ProxyQuotaExhausted 停止。
    """
    if isinstance(batch, bool) or not isinstance(batch, int) or batch < 1:
        raise ValueError('batch必须为正整数')
    order = (primary_url, secondary_url)
    def provider():
        n = _next_extract_seq(db_path)
        start = 0 if ((n - 1) // batch) % 2 == 0 else 1
        errors = []
        for offset in range(2):
            try:
                result = _juliang_extract(order[(start + offset) % 2], timeout, fetch)
            except ProxyQuotaExhausted as exc:
                errors.append(str(exc)); continue
            if result:
                return result
        if errors:
            raise ProxyQuotaExhausted('；'.join(errors))
        return None
    return provider


def child_account_ids():
    raw = os.environ.get('CCNU_ACCOUNT_IDS', '')
    return json.loads(raw) if raw else None


def run_fetch(cfg, args, repo, account_ids, *, shard=None, viewport=None):
    profile = Path(args.profile).resolve() if args.profile else cfg['db_path'].parent/'wechat_browser_profile'
    kwargs = dict(limit=cfg['browser_limit'], profile=profile,
                  headless=args.headless or cfg['headless'], verify_wait_seconds=cfg['verify_wait_seconds'],
                  resume=args.resume_browser, retry_failed=args.retry_failed, account_ids=account_ids,
                  shard=shard, viewport=viewport, blink_automation_off=args.blink_off or cfg['blink_automation_off'],
                  article_timeout_seconds=cfg['article_timeout_seconds'],
                  max_verification_skips=cfg['max_verification_skips'],
                  min_gap_seconds=cfg['min_gap_seconds'],
                  proxy=getattr(args, 'proxy', None),
                  verification_rotate=True, error_rotate=True,
                  verification_window=cfg.get('verification_window', 10),
                  verification_window_max=cfg.get('verification_window_max', 5),
                  max_verification_attempts=cfg.get('max_verification_attempts', 3),
                  url_cooldown_seconds=cfg.get('verification_cool_seconds', 21600),
                  user_agent=getattr(args, 'user_agent', None),
                  accept_language=getattr(args, 'accept_language', None),
                  fingerprint_region=getattr(args, 'fingerprint_region', None) or cfg.get('fingerprint_region','cn'),
                  account_quota=(getattr(args, 'account_quota', None) if getattr(args, 'account_quota', None) is not None else cfg.get('account_quota', 0)),
                  rotation_min_interval_seconds=(getattr(args, 'rotation_min_interval', None) if getattr(args, 'rotation_min_interval', None) is not None else cfg.get('rotation_min_interval_seconds', 0)),
                  fingerprint=getattr(args, 'fingerprint', None),
                  max_consecutive_errors=cfg.get('max_consecutive_errors', 3))
    if args.auto_restart or cfg['auto_restart']:
        from ccnu_wechat.browser_batch import fetch_batch_resilient
        return fetch_batch_resilient(repo, cfg['output_dir']/'browser_articles', **kwargs,
                                     proxy_provider=getattr(args, 'proxy_provider', None),
                                     fingerprints=getattr(args, 'fingerprints', None),
                                     max_crash_restarts=cfg['max_crash_restarts'],
                                     crash_cooldown_seconds=cfg['crash_cooldown_seconds'],
                                     verification_retries=cfg['verification_retries'],
                                     verification_cooldown_seconds=cfg['verification_cooldown_seconds'],
                                     restart_cap_per_hour=cfg['restart_cap_per_hour'],
                                     max_article_attempts=cfg['max_article_attempts'])
    from ccnu_wechat.browser_batch import fetch_batch
    return fetch_batch(repo, cfg['output_dir']/'browser_articles', **kwargs)

def collection_status(repo,discovery):
    aids={a['account_id'] for a in discovery.get('accounts',[]) if a['account_id']}
    jobs=[]
    for r in repo.store.rows('SELECT * FROM wx_jobs ORDER BY url'):
        if r['expected_account'] not in aids:continue
        article=repo.db.execute('SELECT a.doc_id,a.content_status,a.account_id,a.content_hash FROM wx_articles a JOIN wx_aliases b USING(doc_id) WHERE b.url=?',(r['url'],)).fetchone()
        source=repo.db.execute('SELECT metadata FROM wx_accounts WHERE account_id=?',(r['expected_account'],)).fetchone()
        source_ok=bool(source and eligible(json.loads(source[0])))
        projection=repo.db.execute('SELECT 1 FROM documents WHERE url IN (SELECT a.url FROM wx_articles a JOIN wx_aliases b USING(doc_id) WHERE b.url=?)',(r['url'],)).fetchone()
        readable=bool(source_ok and projection and article and article['account_id']==r['expected_account'] and article['content_status'] in {'readable','partial'} and r['status']=='done')
        unreadable=False
        if r['status'] in {'media_only','deleted'} and repo.db.execute("SELECT 1 FROM sqlite_master WHERE name='wx_browser_unreadable'").fetchone():
            saved=repo.db.execute('SELECT html FROM wx_browser_unreadable WHERE url=?',(r['url'],)).fetchone()
            unreadable=bool(saved and saved['html'])
        terminal=source_ok and unreadable and r['status'] in {'media_only','deleted'}
        jobs.append({**r,'content_hash':article['content_hash'] if article else '',
                     'source_policy':json.loads(source[0]) if source else {},'doc_id':article['doc_id'] if article else '', 'content_status':article['content_status'] if article else '', 'complete':bool(readable or terminal)})
    existing={j['url'] for j in jobs}
    if repo.db.execute("SELECT 1 FROM sqlite_master WHERE name='wx_dx_articles'").fetchone():
        for mapping in repo.store.rows('SELECT url,account_id FROM wx_dx_articles'):
            if mapping['account_id'] in aids and mapping['url'] not in existing:
                jobs.append({'url':mapping['url'],'expected_account':mapping['account_id'],'status':'missing_job','complete':False})
    return {'discovery':discovery,'api_enumeration_complete':discovery['api_enumeration_complete'],
            'collection_complete':discovery['api_enumeration_complete'] and all(j['complete'] for j in jobs),
            'jobs':jobs,'gaps':[j for j in jobs if not j['complete']]}

def publish(repo,cfg,discovery,*,output,allow_partial=False,run_id=None,resume_dir=None):
    if cfg.m2_backend=='skip' or cfg.min_m2_coverage_pct<95:raise ValueError('正式DataX交付必须启用模型，M2覆盖率至少95%')
    if cfg.db_path.resolve()!=Path(repo.store.db.execute('PRAGMA database_list').fetchone()[2]).resolve():raise ValueError('采集与发布数据库不一致')
    if cfg.run_crawl or cfg.run_wechat:raise ValueError('DataX发布使用已完成的采集库，请关闭run_crawl/run_wechat')
    status=collection_status(repo,discovery)
    if not status['collection_complete'] and not allow_partial:raise ValueError('发现或抓取尚未完成，不能正式发布；查看status并续跑')
    stamp={'db_path':str(cfg.db_path.resolve()),'collection_sha256':hashlib.sha256(json.dumps(status,ensure_ascii=False,sort_keys=True).encode()).hexdigest(),
           'm2_backend':cfg.m2_backend,'m2_model':cfg.m2_model,'m2_pool':cfg.m2_pool,'min_m2_coverage_pct':cfg.min_m2_coverage_pct}
    if resume_dir is None and run_id is None:
        run_id=datetime.now(ZoneInfo('Asia/Shanghai')).strftime('wechat-%Y%m%d-%H%M%S-%f')
    release=Path(resume_dir).resolve() if resume_dir is not None else (cfg.releases_root/run_id).resolve()
    stamp_path=release/'datax_input.json'
    if stamp_path.exists():
        if json.loads(stamp_path.read_text())!=stamp:raise ValueError('发布恢复输入或模型配置已变化，请创建新run-id')
    elif release.exists() and any(release.iterdir()):
        raise ValueError('发布目录缺少匹配的DataX输入凭据，拒绝复用旧快照')
    release.mkdir(parents=True,exist_ok=True)
    stamp_path.write_text(json.dumps(stamp,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    output=Path(output);output.mkdir(parents=True,exist_ok=True)
    (output/'collection_status.json').write_text(json.dumps(status,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    # 冻结同次发现和缺口到微信辅助快照，随账号目录和校验清单发布。
    with repo.db:
        repo.db.execute("INSERT OR REPLACE INTO wx_dx_settings VALUES('publication_status',?)",(json.dumps(status,ensure_ascii=False),))
    return run_pipeline(cfg,run_id=run_id,resume_dir=resume_dir)

def load_settings(path):
    raw=json.loads(Path(path).read_text(encoding='utf-8-sig'))
    defaults={'db_path':'data/ccnu_web_pilot/pilot.sqlite3','accounts_path':'configs/wechat_accounts.json',
              'registry_path':'data/ccnu_targets/registry.json','output_dir':'data/ccnu_wechat_datax',
              'names_path':'configs/wechat_names.example.txt','pipeline_config':'configs/kb_pipeline.json',
              'tabs':list(TABS),'max_calls':100,'max_spend':'2.00','browser_limit':1000,'api_interval':1,
              'headless':False,'verify_wait_seconds':0,'auto_restart':False,'max_crash_restarts':5,
              'crash_cooldown_seconds':60,'verification_retries':2,'verification_cooldown_seconds':1800,
              'restart_cap_per_hour':6,'blink_automation_off':False,'max_article_attempts':3,
              'article_timeout_seconds':0,'max_verification_skips':0,'min_gap_seconds':3.5,
              'verification_window':10,'verification_window_max':5,
              'max_verification_attempts':3,'verification_cool_seconds':21600,
              'max_consecutive_errors':3,'fingerprint_region':'cn','account_quota':0,
              'rotation_min_interval_seconds':0}
    defaults.update(raw)
    for k in ('db_path','accounts_path','registry_path','output_dir','names_path','pipeline_config'):
        if defaults[k]:
            p=Path(defaults[k]);defaults[k]=p if p.is_absolute() else ROOT/p
        else:defaults[k]=None
    if not defaults['db_path'] or not defaults['output_dir']:raise ValueError('必须配置数据库和输出目录')
    if defaults['api_interval']<1:raise ValueError('DataX请求间隔至少1秒')
    if isinstance(defaults['article_timeout_seconds'],bool) or not isinstance(defaults['article_timeout_seconds'],int) or not 0<=defaults['article_timeout_seconds']<=300:raise ValueError('article_timeout_seconds必须为0—300秒')
    if isinstance(defaults['max_verification_skips'],bool) or not isinstance(defaults['max_verification_skips'],int) or defaults['max_verification_skips']<0:raise ValueError('max_verification_skips必须为非负整数')
    if isinstance(defaults['min_gap_seconds'],bool) or not isinstance(defaults['min_gap_seconds'],(int,float)) or not 0.5<=defaults['min_gap_seconds']<=60:raise ValueError('min_gap_seconds必须为0.5—60秒')
    if not defaults['tabs'] or set(defaults['tabs'])-set(TABS):raise ValueError('非法tabs')
    return defaults

def _run_one(cfg,args,names,shard=None,viewport=None):
    """单个进程执行：shard 非空为并行子进程，不抢采集锁、不写共享状态文件、不走API。"""
    store=Store(cfg['db_path'])
    try:
        repo=Repository(store)
        if shard is None:
            # 分片子进程只读父进程已同步的账号；并行启动时不重复 DELETE/重写 wx_accounts，
            # 否则多个子进程同时写同一张表会撞 database is locked。
            current={r['account_id']:json.loads(r['metadata']) for r in store.rows('SELECT * FROM wx_accounts')}
            for a in load_accounts(cfg['registry_path'],cfg['accounts_path']):current[a['wechat_account_id']]={**current.get(a['wechat_account_id'],{}),**a}
            repo.sync_accounts(list(current.values()))
        if shard is None:
            if args.command in {'discover','run'}:
                client=DataXClient(store.db,os.environ.get('DATAXAPI_API_KEY',''),max_calls=cfg['max_calls'],max_spend=cfg['max_spend'],interval=cfg['api_interval'])
                discover(repo,client,names,tabs=cfg['tabs'],restart=args.restart)
            state=export_mappings(repo,cfg['output_dir'],names=names,tabs=cfg['tabs'])
        else:
            ids=child_account_ids()
            state={'accounts':[{'account_id':a} for a in (ids or [])],'api_enumeration_complete':False}
        if args.command in {'fetch','run'}:
            result=run_fetch(cfg,args,repo,[a['account_id'] for a in state['accounts'] if a['account_id']],
                             shard=shard,viewport=viewport)
            print(json.dumps({'browser':result},ensure_ascii=False))
        if shard is not None:return 0
        status=collection_status(repo,state)
        (cfg['output_dir']/'collection_status.json').write_text(json.dumps(status,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        if args.command in {'publish','run'}:
            pcfg=PipelineConfig.from_json(cfg['pipeline_config'],repo_root=ROOT)
            pcfg.db_path=cfg['db_path'];pcfg.run_wechat=False;pcfg.run_crawl=False;pcfg.wait_for_crawl=False
            pcfg.as_of=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
            result=publish(repo,pcfg,state,output=cfg['output_dir'],allow_partial=args.allow_partial_publish,run_id=args.run_id,resume_dir=args.resume_release)
            print(json.dumps(result,ensure_ascii=False,indent=2))
        else:print(json.dumps(status,ensure_ascii=False,indent=2))
        return 0 if (state['api_enumeration_complete'] if args.command=='discover' else status['collection_complete']) else 2
    finally:store.close()


def parallel_worker_plan(account_ids, workers, *, by_account=False):
    """拆分并行抓取工作：默认按 rowid 分片，by_account 时一个公众号一个浏览器进程。

    两种模式都共用 SQLite requests 表的全局最小间隔预约和 host_pauses 停批，
    所以并行只提高本地页面处理吞吐，不会突破 5 秒全局节流。
    """
    ids=list(dict.fromkeys(account_ids or []))
    if by_account:
        if not ids:raise ValueError('按公众号并行需要至少一个已解析的公众号')
        if len(ids)>8:raise ValueError('按公众号并行最多8个公众号')
        return [{'shard':(1,0),'accounts':[account_id]} for account_id in ids]
    return [{'shard':(workers,index),'accounts':list(ids) or None} for index in range(workers)]


def _parallel_fetch(cfg,args,names,workers,by_account=False):
    """父进程持采集锁；先做账号同步与映射导出，再派 N 个子进程抓取并通过
    SQLite 共享全局5秒节流与停批；父进程等待全部结束并汇总。
    by_account=True 时每个公众号独占一个浏览器进程（--workers-by-account）。"""
    store=Store(cfg['db_path'])
    try:
        repo=Repository(store)
        current={r['account_id']:json.loads(r['metadata']) for r in store.rows('SELECT * FROM wx_accounts')}
        for a in load_accounts(cfg['registry_path'],cfg['accounts_path']):current[a['wechat_account_id']]={**current.get(a['wechat_account_id'],{}),**a}
        repo.sync_accounts(list(current.values()))
        state=export_mappings(repo,cfg['output_dir'],names=names,tabs=cfg['tabs'])
        account_ids=[a['account_id'] for a in state['accounts'] if a['account_id']]
        plan=parallel_worker_plan(account_ids,workers,by_account=by_account)
        workers=len(plan)
        base=[sys.executable,'-X','utf8','-u',str(Path(__file__).resolve()),'fetch',
              '--config',str(Path(args.config).resolve())]
        if args.headless or cfg['headless']:base.append('--headless')
        if args.auto_restart or cfg['auto_restart']:base.append('--auto-restart')
        if args.resume_browser:base.append('--resume-browser')
        if args.retry_failed:base.append('--retry-failed')
        if args.blink_off or cfg['blink_automation_off']:base.append('--blink-off')
        if args.verify_wait is not None:base+=['--verify-wait',str(args.verify_wait)]
        if args.browser_limit is not None:base+=['--browser-limit',str(args.browser_limit)]
        if args.min_gap is not None:base+=['--min-gap',str(args.min_gap)]
        if args.max_verification_skips is not None:base+=['--max-verification-skips',str(args.max_verification_skips)]
        if args.article_timeout is not None:base+=['--article-timeout',str(args.article_timeout)]
        if getattr(args,'proxy_raw',None):base+=['--proxy',args.proxy_raw]
        if getattr(args,'proxy_api',None):base+=['--proxy-api',args.proxy_api]
        if getattr(args,'proxy_auth',None):base+=['--proxy-auth',args.proxy_auth]
        procs=[]
        profile_root=cfg['db_path'].parent
        for index,item in enumerate(plan):
            width,height=VIEWPORT_VARIANTS[index%len(VIEWPORT_VARIANTS)]
            count,shard_index=item['shard']
            env=os.environ.copy()
            env['CCNU_ACCOUNT_IDS']=json.dumps(item['accounts'],ensure_ascii=False)
            profile=profile_root/(f"wechat_browser_profile.{item['accounts'][0]}" if by_account
                                  else f'wechat_browser_profile.w{index}')
            cmd=base+['--shard',f'{count}/{shard_index}','--viewport',f'{width}x{height}',
                      '--profile',str(profile)]
            procs.append(subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,env=env))
        workers_out=[]
        combined={'status':'ok','attempted':0,'succeeded':0,'terminal':0,'failed':0,
                  'restarts':0,'verification_retries_used':0,'sleep_seconds':0,'workers':workers,
                  'mode':'by_account' if by_account else 'rowid_shard'}
        for index,proc in enumerate(procs):
            out,err=proc.communicate()
            entry={'worker':index,'returncode':proc.returncode,'stderr':err.strip()[-400:]}
            try:
                browser=json.loads(out.strip() or '{}').get('browser') or {}
                entry['browser']=browser
                for field in ('attempted','succeeded','terminal','failed','restarts','verification_retries_used','sleep_seconds'):
                    combined[field]+=browser.get(field,0)
                if browser.get('status') in ('stopped','paused'):
                    combined['status']=browser['status'];combined['stop_reason']=browser.get('stop_reason')
            except ValueError:
                entry['output']=out.strip()[-400:]
            workers_out.append(entry)
        print(json.dumps({'parallel':combined,'workers':workers_out},ensure_ascii=False,indent=2))
        return 0 if all(e['returncode'] in (0,2) for e in workers_out) else 2
    finally:store.close()


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['discover','fetch','status','run','publish'])
    parser.add_argument('--config',type=Path,default=ROOT/'configs/wechat_datax.json')
    parser.add_argument('--names',type=Path)
    parser.add_argument('--max-calls',type=int)
    parser.add_argument('--max-spend')
    parser.add_argument('--browser-limit',type=int)
    parser.add_argument('--restart',action='store_true',help='显式重新开始API遍历，保存旧URL并重建结束证据；会重新计费')
    parser.add_argument('--resume-browser',action='store_true',help='人工确认微信限制解除后恢复批量浏览器')
    parser.add_argument('--auto-restart',action='store_true',help='监督式采集：崩溃/超时自动冷却换新浏览器续跑，验证码限次重试，限流立即停批')
    parser.add_argument('--retry-failed',action='store_true')
    parser.add_argument('--headless',action='store_true',help='无头Chrome对照实验（不能推断与有界面等价）')
    parser.add_argument('--blink-off',action='store_true',help='去除navigator.webdriver自动化标记（仅用户要求的对照实验）')
    parser.add_argument('--verify-wait',type=int,help='覆盖配置验证窗口秒数（无头建议0）')
    parser.add_argument('--min-gap',type=float,help='覆盖全局最小请求间隔秒数（默认5；用户显式要求时可低于5）')
    parser.add_argument('--max-verification-skips',type=int,help='连续验证页跳过上限；达到后持久停批（用户要求跑到底时可调高）')
    parser.add_argument('--article-timeout',type=int,help='覆盖单篇取正文超时秒数（默认取配置，如8）')
    parser.add_argument('--proxy',help='出口代理 http(s)://[user:pass@]host[:port]；凭据仅留在本进程，不落盘')
    parser.add_argument('--proxy-api',help='代理提取API：连续第二轮验证时调用它换新IP（如快代理 getdps）')
    parser.add_argument('--user-agent',help='对照实验：覆盖浏览器 User-Agent')
    parser.add_argument('--accept-language',help='对照实验：覆盖 Accept-Language 请求头')
    parser.add_argument('--fingerprint-json',help='对照实验：显式指定指纹对象或数组（数组时每次重建切换到下一个）')
    parser.add_argument('--fingerprint-family',type=int,help='对照实验：自动生成 N 套差异明显的极端指纹，每次重建切换一套')
    parser.add_argument('--fingerprint-region',choices=['cn','us'],help='默认指纹出口地区：cn=zh-CN/Asia/Shanghai，us=en-US/美国时区')
    parser.add_argument('--account-quota',type=int,help='同一浏览器会话对同一公众号最多抓多少条，达到后换指纹轮转（0=关闭）')
    parser.add_argument('--rotation-min-interval',type=int,help='两次换 IP 之间的最小间隔秒数；间隔内撞浏览器错误不再提取新 IP，保持当前出口继续抓（0=关闭）')
    parser.add_argument('--proxy-auth',help='代理提取API返回IP的认证 user:pass')
    parser.add_argument('--workers',type=int,default=1,help='并行分片工作进程数；>1时每个子进程一个独立无头/有头浏览器与profile')
    parser.add_argument('--workers-by-account',action='store_true',help='按公众号并行：每个公众号一个浏览器进程（最多8个，忽略--workers）')
    parser.add_argument('--shard',help='内部参数：子进程分片 总数/下标（不抢采集锁）')
    parser.add_argument('--viewport',help='内部参数：子进程视口 宽x高')
    parser.add_argument('--profile',type=Path,help='内部参数：子进程独立浏览器profile目录')
    parser.add_argument('--allow-partial-publish',action='store_true')
    parser.add_argument('--run-id')
    parser.add_argument('--resume-release',type=Path)
    parser.add_argument('--dry-run',action='store_true')
    args=parser.parse_args(argv)
    try:
        cfg=load_settings(args.config);load_dotenv_if_present(ROOT/'.env')
        if args.names:cfg['names_path']=args.names.resolve()
        names=load_names(cfg['names_path'])
        for field,arg in [('max_calls',args.max_calls),('max_spend',args.max_spend),('browser_limit',args.browser_limit)]:
            if arg is not None:cfg[field]=arg
        if args.verify_wait is not None:cfg['verify_wait_seconds']=args.verify_wait
        if args.min_gap is not None:cfg['min_gap_seconds']=args.min_gap
        if args.max_verification_skips is not None:cfg['max_verification_skips']=args.max_verification_skips
        if args.article_timeout is not None:cfg['article_timeout_seconds']=args.article_timeout
        args.fingerprint = args.fingerprints = None
        if args.fingerprint_family:
            from ccnu_wechat.browser_batch import generate_fingerprint_family
            if not 1 <= args.fingerprint_family <= 32:
                raise ValueError('--fingerprint-family 必须在1—32之间')
            args.fingerprints = generate_fingerprint_family(args.fingerprint_family)
        elif args.fingerprint_json:
            parsed = json.loads(args.fingerprint_json)
            if isinstance(parsed, list):
                if not parsed or any(not isinstance(x, dict) or not isinstance(x.get('viewport'), list) for x in parsed):
                    raise ValueError('--fingerprint-json 数组元素必须为含 viewport 的对象')
                args.fingerprints = parsed
            elif isinstance(parsed, dict) and isinstance(parsed.get('viewport'), list):
                args.fingerprint = parsed
            else:
                raise ValueError('--fingerprint-json 必须为对象或对象数组')
        args.proxy_raw = args.proxy
        args.proxy = parse_proxy(args.proxy)
        if args.proxy_api:
            if 'juliangip.com' in args.proxy_api:
                alt = os.environ.get('JULIANGIP_API_URL_ALT', '').strip()
                if alt and 'juliangip.com' in alt:
                    try:
                        batch = int(os.environ.get('JULIANGIP_BATCH_SIZE', '15') or 15)
                    except ValueError:
                        batch = 15
                    args.proxy_provider = alternating_juliangip_provider(
                        args.proxy_api, alt, db_path=cfg['db_path'], batch=batch)
                else:
                    args.proxy_provider = juliangip_provider(args.proxy_api)
            else:
                if not args.proxy_auth or ':' not in args.proxy_auth:
                    raise ValueError('--proxy-api 需要 --proxy-auth user:pass')
                user, _, pwd = args.proxy_auth.partition(':')
                args.proxy_provider = kdl_proxy_provider(args.proxy_api, user, pwd)
            if args.proxy is None:
                args.proxy = args.proxy_provider()
        else:
            args.proxy_provider = None
        if not 1<=args.workers<=8:raise ValueError('--workers必须在1—8之间')
        if args.dry_run:
            print(json.dumps({'dry_run':True,'accounts':len(names),'db_path':str(cfg['db_path']),'output_dir':str(cfg['output_dir']),
                'tabs':cfg['tabs'],'max_calls':cfg['max_calls'],'max_spend':cfg['max_spend'],
                'api_key_configured':bool(os.environ.get('DATAXAPI_API_KEY','').strip()),'command':args.command,
                'workers':args.workers,'workers_by_account':args.workers_by_account,
                'headless':args.headless or cfg['headless'],
                'auto_restart':args.auto_restart or cfg['auto_restart'],
                'blink_off':args.blink_off or cfg['blink_automation_off'],
                'verify_wait_seconds':cfg['verify_wait_seconds'],
                'article_timeout_seconds':cfg['article_timeout_seconds'],
                'max_verification_skips':cfg['max_verification_skips'],
                'min_gap_seconds':cfg['min_gap_seconds'],
                'proxy_configured':bool(args.proxy),'proxy_api_configured':bool(args.proxy_api)},ensure_ascii=False,indent=2));return 0
        shard=None
        if args.shard:shard=tuple(int(v) for v in args.shard.split('/',1))
        viewport=None
        if args.viewport:
            parts=[int(v) for v in args.viewport.lower().split('x',1)]
            if len(parts)!=2:raise ValueError('--viewport须为 宽x高')
            viewport=parts
        if (args.workers>1 or args.workers_by_account) and shard is None:
            if args.command not in {'fetch','run'}:
                raise ValueError('并行抓取只用于 fetch/run；discover 请单进程按预算续跑')
            with crawl_lock(cfg['db_path'].parent):
                return _parallel_fetch(cfg,args,names,args.workers,by_account=args.workers_by_account)
        if shard is not None:
            return _run_one(cfg,args,names,shard=shard,viewport=viewport)
        with crawl_lock(cfg['db_path'].parent):
            return _run_one(cfg,args,names)
    except ProxyQuotaExhausted as exc:
        sentinel=os.environ.get('CCNU_QUOTA_SENTINEL')
        if sentinel:
            try:Path(sentinel).write_text(str(exc),encoding='utf-8')
            except OSError:pass
        print(f'代理提取额度已用尽，停止本次爬取：{exc}',file=sys.stderr);return 3
    except (ValueError,OSError,RuntimeError,DataXError) as exc:
        print(str(exc),file=sys.stderr);return 2

if __name__=='__main__':raise SystemExit(main())
