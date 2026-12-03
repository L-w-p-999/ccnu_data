"""DataX名称精确解析、全分页URL发现及可审计映射导出。"""
from __future__ import annotations
import csv
import hashlib
import json
import uuid
from decimal import Decimal,InvalidOperation
from datetime import datetime,timezone
from pathlib import Path
from urllib.parse import urlsplit,urlunsplit
from .datax_client import DataXError
from .datax_state import initialize,dumps,rows
from .parser import normalize_url

TABS=('articles','videos','images')

def load_names(path):
    path=Path(path)
    with path.open(encoding='utf-8-sig',newline='') as f:
        if path.suffix.lower()=='.csv':values=list(csv.DictReader(f))
        elif path.suffix.lower()=='.json':values=json.load(f)
        else:values=[line.strip() for line in f if line.strip()]
    if not isinstance(values,list) or not values:raise ValueError('公众号清单必须为非空数组或一行一个名称')
    result={}
    for value in values:
        item={'account_name':value} if isinstance(value,str) else dict(value)
        name=item.get('account_name')
        if not isinstance(name,str) or not name.strip():raise ValueError('公众号名称为空或缺少account_name')
        item['account_name']=name.strip()
        if 'organization_ids' in item and (not isinstance(item['organization_ids'],list) or any(not isinstance(x,str) for x in item['organization_ids'])):raise ValueError('organization_ids必须为字符串数组')
        if item.get('authority_tier',3) not in (1,2,3):raise ValueError('非法authority_tier')
        previous=result.get(item['account_name'])
        if previous and previous!=item:raise ValueError('重复公众号名称的元数据冲突')
        result[item['account_name']]=item
    return list(result.values())

def _walk(repo,client,key,endpoint,params,consume,*,restart=False,stop_when=None):
    db=repo.db
    row=db.execute('SELECT * FROM wx_dx_walks WHERE walk_key=?',(key,)).fetchone()
    if restart or row is None:
        with db:db.execute('INSERT OR REPLACE INTO wx_dx_walks(walk_key,endpoint,params,generation) VALUES(?,?,?,?)',(key,endpoint,dumps(params),str(uuid.uuid4())))
        row=db.execute('SELECT * FROM wx_dx_walks WHERE walk_key=?',(key,)).fetchone()
    if row['params']!=dumps(params):raise ValueError('遍历参数变更，请显式restart')
    if row['complete'] or row['status'] in {'invalid_page','gaps','cursor_loop'}:return bool(row['complete'])
    if stop_when and row['status']=='matched':return True
    while True:
        row=db.execute('SELECT * FROM wx_dx_walks WHERE walk_key=?',(key,)).fetchone()
        try:
            if row['cursor'] and row['expires'] and datetime.fromisoformat(row['expires'].replace('Z','+00:00'))<=datetime.now(timezone.utc):raise DataXError('cursor_expired')
            request={**params,**({'cursor':row['cursor']} if row['cursor'] else {})}
            payload=client.call(endpoint,request,scope=row['generation'])
            if any(not isinstance(payload.get(k),dict) for k in ('data','page','meta')):raise DataXError('invalid_page')
            items=payload['data'].get('items');page=payload['page'];meta=payload['meta']
            more=page.get('has_more');cursor=page.get('next_cursor')
            if (not isinstance(items,list) or type(more)is not bool or not isinstance(payload.get('request_id'),str)
                or page.get('returned')!=len(items) or meta.get('capability')!=endpoint
                or not isinstance(meta.get('result_status'),str) or meta.get('result_status') not in {'complete','empty','partial'}
                or (more and (not isinstance(cursor,str) or not cursor or not isinstance(page.get('cursor_expires_at'),str)))
                or (not more and cursor is not None)):
                raise DataXError('invalid_page')
            seen=json.loads(row['seen'])
            if more and (cursor==row['cursor'] or cursor in seen):raise DataXError('cursor_loop')
            problems=json.loads(row['problems'])
            warnings=payload.get('warnings',[])
            if not isinstance(warnings,list) or any(not isinstance(w,dict) or w.get('code')!='text_truncated' for w in warnings):problems.append('response_warnings')
            if meta['result_status']=='partial':problems.append('partial_response')
            if meta['result_status']=='empty' and items:problems.append('invalid_empty_response')
            with db:
                for item in items:
                    try:consume(item,payload['request_id'])
                    except (ValueError,KeyError,TypeError) as exc:problems.append('invalid_item:'+type(exc).__name__)
                matched=bool(stop_when and stop_when() and not problems)
                db.execute('UPDATE wx_dx_walks SET cursor=?,expires=?,pages=pages+1,complete=?,status=?,detail=?,seen=?,problems=? WHERE walk_key=?',
                    (cursor,page.get('cursor_expires_at'),int(not more and not problems),'matched' if matched and more else 'paging' if more else 'gaps' if problems else 'complete',dumps(problems),dumps(seen+([cursor] if more else [])),dumps(problems),key))
            if matched:return True
            if not more:return not problems
        except (DataXError,ValueError) as exc:
            code=exc.code if isinstance(exc,DataXError) else 'invalid_page'
            with db:db.execute('UPDATE wx_dx_walks SET status=?,detail=? WHERE walk_key=?',(code,code,key))
            return False

def _account(repo,name,meta,candidate,request_evidence):
    original=candidate['id'];aid='WXA-'+hashlib.sha256(original.encode()).hexdigest()[:16]
    existing=[json.loads(r['metadata']) for r in repo.db.execute('SELECT metadata FROM wx_accounts')]
    matches=[a for a in existing if a.get('original_id')==original or a.get('wechat_id')==original]
    if len(matches)>1:raise ValueError('原始ID关联多个已有账号')
    if matches:aid=matches[0]['wechat_account_id']
    a={'wechat_account_id':aid,'display_name':name,'original_id':original,'wechat_id':original,
       'username':candidate.get('username'),'organization_ids':meta.get('organization_ids',[]),
       'authority_tier':meta.get('authority_tier',3),'org_group':meta.get('org_group','affiliated_or_media'),
       'review_status':'未审核','enabled':True,'source_selection':'user_selected','identity_verified':True,
       'subject_verified':False,'evidence_url':'https://dataxapi.com/apis/wechat/accounts/search/',
       'identity_evidence':request_evidence,'owner_name':candidate.get('ext',{}).get('owner_name') if isinstance(candidate.get('ext'),dict) else None}
    if matches:
        # 已有人工审核、撤销、组织与权威字段优先，搜索不得改变。
        a={**a,**matches[0],'original_id':original,'identity_evidence':request_evidence}
    repo.db.execute('INSERT INTO wx_accounts VALUES(?,?) ON CONFLICT(account_id) DO UPDATE SET metadata=excluded.metadata',(aid,dumps(a)))
    return aid

def discover(repo,client,names,*,tabs=TABS,restart=False):
    initialize(repo.db)
    if not tabs or len(set(tabs))!=len(tabs) or set(tabs)-set(TABS):raise ValueError('非法文章tab')
    with repo.db:repo.db.execute("INSERT OR REPLACE INTO wx_dx_settings VALUES('tabs',?)",(dumps(list(tabs)),))
    for meta in names:
        name=meta['account_name'].strip()
        if not name:raise ValueError('公众号名称为空')
        with repo.db:
            prior=repo.db.execute('SELECT * FROM wx_dx_inputs WHERE name=?',(name,)).fetchone()
            if prior and prior['metadata']!=dumps(meta) and not restart:raise ValueError('输入元数据变更，请显式restart')
            if restart or not prior:repo.db.execute('INSERT OR REPLACE INTO wx_dx_inputs(name,metadata) VALUES(?,?)',(name,dumps(meta)))
        state=repo.db.execute('SELECT * FROM wx_dx_inputs WHERE name=?',(name,)).fetchone()
        if not state['original_id']:
            candidates={} if restart else {c['id']:c for c in json.loads(state['candidates'])}
            def consume_account(item,request_id):
                if not isinstance(item,dict) or not isinstance(item.get('id'),str) or not item['id'] or not isinstance(item.get('name'),str):raise ValueError('缺少账号身份')
                if item['name']==name:
                    candidates[item['id']]={**item,'evidence_request_id':request_id}
                    repo.db.execute('UPDATE wx_dx_inputs SET candidates=? WHERE name=?',(dumps(list(candidates.values())),name))
            complete=_walk(repo,client,'search:'+name,'wechat.accounts.search',{'query':name,'view':'full'},consume_account,restart=restart,stop_when=lambda:bool(candidates) and (not meta.get('original_id') or meta['original_id'] in candidates))
            if not complete:
                with repo.db:repo.db.execute("UPDATE wx_dx_inputs SET status='search_incomplete' WHERE name=?",(name,))
                continue
            selected=meta.get('original_id')
            eligible=[c for c in candidates.values() if not selected or c['id']==selected]
            if len(eligible)!=1:
                with repo.db:repo.db.execute('UPDATE wx_dx_inputs SET status=? WHERE name=?',('ambiguous' if eligible else 'not_found',name))
                continue
            candidate=eligible[0]
            with repo.db:
                aid=_account(repo,name,meta,candidate,candidate['evidence_request_id'])
                repo.db.execute("UPDATE wx_dx_inputs SET original_id=?,account_id=?,status='matched' WHERE name=?",(candidate['id'],aid,name))
            state=repo.db.execute('SELECT * FROM wx_dx_inputs WHERE name=?',(name,)).fetchone()
        original=state['original_id'];aid=state['account_id'];complete=True
        for tab in tabs:
            def consume_article(item,request_id):
                if (not isinstance(item,dict) or not isinstance(item.get('id'),str) or not item['id']
                    or not isinstance(item.get('author'),dict) or item['author'].get('id')!=original):raise ValueError('文章发布账号不匹配')
                if not isinstance(item.get('url'),str):raise ValueError('缺少文章URL')
                supplied=item['url']
                parsed=urlsplit(supplied)
                if parsed.scheme=='http' and parsed.hostname=='mp.weixin.qq.com' and not parsed.username and not parsed.password and parsed.port in (None,80):
                    supplied=urlunsplit(('https','mp.weixin.qq.com',parsed.path,parsed.query,parsed.fragment))
                url=normalize_url(supplied)
                prior=repo.db.execute('SELECT * FROM wx_dx_articles WHERE original_id=? AND url=?',(original,url)).fetchone()
                value=json.loads(prior['metadata']) if prior else {**item,'provider_url':item['url'],'url':url,'tabs':[],'request_ids':[]}
                value['tabs']=sorted(set(value['tabs']+[tab]));value['request_ids']=list(dict.fromkeys(value['request_ids']+[request_id]))
                conflict=repo.db.execute('SELECT original_id FROM wx_dx_articles WHERE url=? AND original_id<>?',(url,original)).fetchone()
                if conflict:raise ValueError('文章URL跨账号冲突')
                job=repo.db.execute('SELECT expected_account FROM wx_jobs WHERE url=?',(url,)).fetchone()
                if job and job['expected_account'] and job['expected_account']!=aid:raise ValueError('队列账号冲突')
                repo.db.execute('INSERT INTO wx_dx_articles VALUES(?,?,?,?,?) ON CONFLICT(original_id,url) DO UPDATE SET metadata=excluded.metadata',(original,url,item['id'],aid,dumps(value)))
                repo.db.execute('INSERT OR IGNORE INTO wx_jobs(url,evidence,expected_account) VALUES(?,?,?)',(url,'datax:'+request_id,aid))
                repo.db.execute("UPDATE wx_jobs SET expected_account=? WHERE url=? AND expected_account=''",(aid,url))
            good=_walk(repo,client,'articles:'+original+':'+tab,'wechat_mp.accounts.articles.list',{'id':original,'tab':tab,'view':'full'},consume_article,restart=restart)
            complete=complete and good
        with repo.db:repo.db.execute('UPDATE wx_dx_inputs SET status=? WHERE name=?',('complete' if complete else 'articles_incomplete',name))
    return discovery_status(repo,names,tabs=tabs)

def discovery_status(repo,names=None,*,tabs=None,initialize_state=True):
    if initialize_state:initialize(repo.db)
    if tabs is None:
        stored=repo.db.execute("SELECT value FROM wx_dx_settings WHERE key='tabs'").fetchone()
        tabs=json.loads(stored[0]) if stored else TABS
    accounts=[]
    selected={n['account_name'] for n in names} if names is not None else None
    for r in rows(repo.db,'SELECT * FROM wx_dx_inputs ORDER BY name'):
        if selected is not None and r['name'] not in selected:continue
        walks=rows(repo.db,'SELECT * FROM wx_dx_walks WHERE walk_key=? OR walk_key LIKE ?',('search:'+r['name'],'articles:'+r['original_id']+':%'))
        for w in walks:w['seen']=json.loads(w['seen'])
        required={f"articles:{r['original_id']}:{t}" for t in tabs}
        good=r['status']=='complete' and required.issubset({w['walk_key'] for w in walks if w['complete']})
        count=repo.db.execute('SELECT COUNT(*) FROM wx_dx_articles WHERE original_id=?',(r['original_id'],)).fetchone()[0]
        dates=[json.loads(a[0]).get('published_at') for a in repo.db.execute('SELECT metadata FROM wx_dx_articles WHERE original_id=?',(r['original_id'],))]
        dates=sorted(d for d in dates if isinstance(d,str) and d)
        accounts.append({**r,'metadata':json.loads(r['metadata']),'candidates':json.loads(r['candidates']),'walks':walks,'known_urls':count,'date_range':[dates[0],dates[-1]] if dates else [],'api_enumeration_complete':good})
    if names is not None:
        present={a['name'] for a in accounts}
        for meta in names:
            if meta['account_name'] not in present:
                accounts.append({'name':meta['account_name'],'metadata':meta,'original_id':'','account_id':'',
                    'status':'not_started','candidates':[],'walks':[],'known_urls':0,'api_enumeration_complete':False})
    calls=rows(repo.db,'SELECT * FROM wx_dx_calls')
    settled=Decimal(0);unknown=0
    for call in calls:
        response=json.loads(call['response']) if call['response'] else {}
        meta=response.get('meta',{})
        billing=meta.get('billing',{}) if isinstance(meta,dict) else {}
        if not isinstance(billing,dict):billing={}
        try:
            amount=Decimal(str(billing.get('amount','0')))
            if not amount.is_finite() or amount<0:raise InvalidOperation
            settled+=amount
        except (InvalidOperation,ValueError,TypeError):unknown+=1
        if call['status']=='pending' and call['attempted']:unknown+=1
    audit={'settled_usd':str(settled.quantize(Decimal('0.01'))),'requests_attempted':sum(c['attempts'] for c in calls),
           'saved_successful_responses':sum(c['status']=='ok' for c in calls),'unresolved_calls':unknown}
    last=repo.db.execute("SELECT value FROM wx_dx_settings WHERE key='last_execution'").fetchone()
    audit['last_execution']=json.loads(last[0]) if last else {}
    return {'billing':audit,'api_enumeration_complete':bool(accounts) and all(a['api_enumeration_complete'] for a in accounts),'history_coverage_complete':False,'tabs':list(tabs),'accounts':accounts}

def export_mappings(repo,output,*,names=None,tabs=TABS):
    output=Path(output);output.mkdir(parents=True,exist_ok=True)
    status=discovery_status(repo,names,tabs=tabs)
    mapping=[]
    for a in status['accounts']:
        source=repo.db.execute('SELECT metadata FROM wx_accounts WHERE account_id=?',(a['account_id'],)).fetchone()
        source=json.loads(source[0]) if source else {}
        mapping.append({'account_name':a['name'],'matched_name':source.get('display_name',''),'original_id':a['original_id'],
            'wechat_account_id':a['account_id'],'username':source.get('username'),'status':a['status'],
            'identity_evidence':source.get('identity_evidence'),'source_selection':source.get('source_selection'),
            'subject_verified':source.get('subject_verified',False),'candidates':a['candidates']})
    allowed={a['original_id'] for a in status['accounts'] if a['original_id']}
    articles=[]
    for r in rows(repo.db,'SELECT * FROM wx_dx_articles ORDER BY original_id,url'):
        if r['original_id'] not in allowed:continue
        articles.append({**json.loads(r['metadata']),'original_id':r['original_id'],'wechat_account_id':r['account_id'],'article_id':r['article_id']})
    for name,value in [('account_mapping.json',mapping),('discovery_status.json',status)]:
        temp=output/(name+'.tmp');temp.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');temp.replace(output/name)
    temp=output/'article_mapping.jsonl.tmp';temp.write_text(''.join(dumps(a)+'\n' for a in articles),encoding='utf-8');temp.replace(output/'article_mapping.jsonl')
    for filename,values,fields in [('account_mapping.csv',mapping,['account_name','matched_name','original_id','wechat_account_id','username','status','identity_evidence']),('article_mapping.csv',articles,['wechat_account_id','original_id','article_id','url','title','published_at'])]:
        temp=output/(filename+'.tmp')
        with temp.open('w',encoding='utf-8-sig',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=fields,extrasaction='ignore');writer.writeheader();writer.writerows(values)
        temp.replace(output/filename)
    return status
