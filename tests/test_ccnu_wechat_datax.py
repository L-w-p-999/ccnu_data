"""DataX API契约、持久分页及来源身份回归。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from ccnu_pilot.storage import Store
from ccnu_wechat.repository import Repository


def envelope(items, cursor=None, **kw):
    return {'code':'ok','request_id':kw.get('request_id','request-1'),'data':{'items':items},
            'page':{'has_more':bool(cursor),'next_cursor':cursor,'cursor_expires_at':'2099-01-01T00:00:00Z' if cursor else None,'returned':len(items)},
            'warnings':kw.get('warnings',[]),'meta':{'result_status':'complete' if items else 'empty','capability':kw.get('capability','wechat.accounts.search'),'billing':{'amount':'0.02','currency':'USD'}}}


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name)/'pilot.sqlite3');self.addCleanup(self.store.close)

    def test_get_bearer_idempotency_and_saved_result(self):
        from ccnu_wechat.datax_client import DataXClient
        calls=[]
        def send(url, headers, timeout):
            calls.append((url,headers));return 200,envelope([{'id':'gh_one','name':'学校发布'}])
        client=DataXClient(self.store.db,'secret-value',send=send,max_calls=2,max_spend='0.04',interval=0)
        a=client.call('wechat.accounts.search',{'query':'学校发布','view':'full'})
        self.assertEqual(a['data']['items'][0]['id'],'gh_one')
        client.call('wechat.accounts.search',{'query':'学校发布','view':'full'})
        self.assertEqual(len(calls),1)
        self.assertEqual(parse_qs(urlsplit(calls[0][0]).query),{'query':['学校发布'],'view':['full']})
        self.assertEqual(calls[0][1]['Authorization'],'Bearer secret-value')
        self.assertTrue(calls[0][1]['Idempotency-Key'])
        self.assertEqual(calls[0][1]['X-Max-Price'],'0.02')
        self.assertNotIn('secret-value',''.join(self.store.db.iterdump()))

    def test_timeout_resume_reuses_key_and_budget_stops_before_request(self):
        from ccnu_wechat.datax_client import DataXClient, DataXError
        keys=[]
        def timeout(url,headers,timeout):keys.append(headers['Idempotency-Key']);raise TimeoutError('secret-value')
        c=DataXClient(self.store.db,'secret-value',send=timeout,max_calls=1,max_spend='0.02',interval=0)
        with self.assertRaises(DataXError) as e:c.call('wechat.accounts.search',{'query':'学校'})
        self.assertNotIn('secret-value',str(e.exception))
        def success(url,headers,timeout):keys.append(headers['Idempotency-Key']);return 200,envelope([])
        c=DataXClient(self.store.db,'secret-value',send=success,max_calls=1,max_spend='0.02',interval=0)
        c.call('wechat.accounts.search',{'query':'学校'})
        self.assertEqual(keys[0],keys[1])
        with self.assertRaises(DataXError) as e:c.call('wechat.accounts.search',{'query':'其他'})
        self.assertEqual(e.exception.code,'budget_exhausted')
        self.assertEqual(len(keys),2)

    def test_business_error_is_saved_without_leaking_key(self):
        from ccnu_wechat.datax_client import DataXClient,DataXError
        c=DataXClient(self.store.db,'secret-value',send=lambda *a:(401,{'code':'unauthorized','message':'secret-value'}),max_calls=2,max_spend='0.04',interval=0)
        with self.assertRaises(DataXError) as e:c.call('wechat.accounts.search',{'query':'学校'})
        self.assertEqual(e.exception.code,'unauthorized')
        self.assertNotIn('secret-value',str(e.exception))
        self.assertNotIn('secret-value',''.join(self.store.db.iterdump()))


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.store=Store(self.root/'pilot.sqlite3');self.addCleanup(self.store.close)
        self.repo=Repository(self.store)

    def client(self,send,max_calls=20):
        from ccnu_wechat.datax_client import DataXClient
        return DataXClient(self.store.db,'fixture',send=send,max_calls=max_calls,max_spend=str(max_calls*.02),interval=0)

    def test_cross_page_exact_name_three_tabs_and_restart_safe_export(self):
        from ccnu_wechat.datax import discover,export_mappings
        calls=[]
        def send(url,headers,timeout):
            q=parse_qs(urlsplit(url).query);calls.append(q)
            if '/search' in url:
                return 200,envelope([{'id':'other','name':'学校发布新闻'}], 'search-2') if 'cursor' not in q else envelope([{'id':'gh_one','name':'学校发布','username':'school'}])
            return 200,envelope([{'id':'article-1','url':'https://mp.weixin.qq.com/s/one','title':'通知','author':{'id':'gh_one'},'published_at':'2020-01-01T00:00:00Z'}],capability='wechat_mp.accounts.articles.list')
        result=discover(self.repo,self.client(send),[{'account_name':'学校发布'}])
        self.assertTrue(result['api_enumeration_complete'])
        self.assertFalse(result['history_coverage_complete'])
        self.assertEqual(len(calls),5)
        self.assertEqual({x['tab'][0] for x in calls if 'tab'in x},{'articles','videos','images'})
        self.assertEqual(len(self.store.rows('SELECT * FROM wx_jobs')),1)
        export_mappings(self.repo,self.root/'export')
        self.assertEqual(len((self.root/'export/article_mapping.jsonl').read_text().splitlines()),1)
        second=discover(self.repo,self.client(lambda *args:self.fail('已成功页不应再次请求')),[{'account_name':'学校发布'}])
        self.assertTrue(second['api_enumeration_complete'])

    def test_ambiguous_same_name_does_not_choose_first(self):
        from ccnu_wechat.datax import discover
        result=discover(self.repo,self.client(lambda *args:(200,envelope([{'id':'gh_one','name':'学校发布'},{'id':'gh_two','name':'学校发布'}]))),[{'account_name':'学校发布'}])
        self.assertFalse(result['api_enumeration_complete'])
        self.assertEqual(result['accounts'][0]['status'],'ambiguous')
        self.assertEqual(self.store.rows('SELECT * FROM wx_jobs'),[])

    def test_cursor_loop_author_mismatch_and_warning_are_not_complete(self):
        from ccnu_wechat.datax import discover
        def send(url,headers,timeout):
            if '/search' in url:return 200,envelope([{'id':'gh_one','name':'学校发布'}])
            return 200,envelope([{'id':'bad','url':'https://mp.weixin.qq.com/s/bad','author':{'id':'gh_other'}}],warnings=[{'code':'items_dropped'}],capability='wechat_mp.accounts.articles.list')
        result=discover(self.repo,self.client(send),[{'account_name':'学校发布'}],tabs=['articles'])
        self.assertFalse(result['api_enumeration_complete'])
        self.assertEqual(self.store.rows('SELECT * FROM wx_jobs'),[])

    def test_input_formats_and_exact_names(self):
        from ccnu_wechat.datax import load_names
        file=self.root/'names.txt';file.write_text('学校发布\n 学校发布 \n学院发布\n')
        self.assertEqual([x['account_name'] for x in load_names(file)],['学校发布','学院发布'])
        file=self.root/'names.csv';file.write_text('account_name\n学校发布\n')
        self.assertEqual(load_names(file),[{'account_name':'学校发布'}])

if __name__=='__main__':unittest.main()

class RecoveryTests(unittest.TestCase):
    setUp=DiscoveryTests.setUp
    client=DiscoveryTests.client
    def test_budget_resume_uses_saved_first_page_and_cursor(self):
        from ccnu_wechat.datax import discover
        calls=[]
        def send(url,headers,timeout):
            q=parse_qs(urlsplit(url).query);calls.append(q)
            if '/search'in url:return 200,envelope([{'id':'gh_one','name':'学校发布'}])
            item={'id':'a','url':'https://mp.weixin.qq.com/s/one','author':{'id':'gh_one'}}
            return 200,envelope([item],None if 'cursor'in q else 'next',capability='wechat_mp.accounts.articles.list')
        first=discover(self.repo,self.client(send,max_calls=2),[{'account_name':'学校发布'}],tabs=['articles'])
        self.assertFalse(first['api_enumeration_complete']);self.assertEqual(len(calls),2)
        second=discover(self.repo,self.client(send),[{'account_name':'学校发布'}],tabs=['articles'])
        self.assertTrue(second['api_enumeration_complete']);self.assertEqual(len(calls),3)
        self.assertEqual(calls[-1]['cursor'],['next'])

    def test_repeated_cursor_marks_incomplete_without_endless_loop(self):
        from ccnu_wechat.datax import discover
        count=[]
        def send(url,headers,timeout):
            count.append(url)
            if '/search'in url:return 200,envelope([{'id':'gh_one','name':'学校发布'}])
            return 200,envelope([], 'same',capability='wechat_mp.accounts.articles.list')
        result=discover(self.repo,self.client(send),[{'account_name':'学校发布'}],tabs=['articles'])
        self.assertFalse(result['api_enumeration_complete']);self.assertEqual(len(count),3)
        self.assertIn('cursor_loop',[w['status'] for w in result['accounts'][0]['walks']])

    def test_single_page_accepts_more_than_twenty_items(self):
        from ccnu_wechat.datax import discover
        def send(url,headers,timeout):
            if '/search'in url:return 200,envelope([{'id':'gh_one','name':'学校发布'}])
            return 200,envelope([{'id':str(i),'url':f'https://mp.weixin.qq.com/s/article-{i}','author':{'id':'gh_one'}} for i in range(63)],capability='wechat_mp.accounts.articles.list')
        result=discover(self.repo,self.client(send),[{'account_name':'学校发布'}],tabs=['articles'])
        self.assertTrue(result['api_enumeration_complete']);self.assertEqual(result['accounts'][0]['known_urls'],63)

    def test_missing_job_does_not_allow_publish(self):
        from ccnu_wechat.datax import discover
        from ccnu_wechat_datax import collection_status
        def send(url,headers,timeout):
            if '/search'in url:return 200,envelope([{'id':'gh_one','name':'学校发布'}])
            return 200,envelope([{'id':'1','url':'https://mp.weixin.qq.com/s/one','author':{'id':'gh_one'}}],capability='wechat_mp.accounts.articles.list')
        d=discover(self.repo,self.client(send),[{'account_name':'学校发布'}],tabs=['articles'])
        with self.store.db:self.store.db.execute('DELETE FROM wx_jobs')
        self.assertFalse(collection_status(self.repo,d)['collection_complete'])

class RobustnessTests(unittest.TestCase):
    setUp=DiscoveryTests.setUp
    client=DiscoveryTests.client
    def test_earlier_gap_survives_later_timeout_and_resume(self):
        from ccnu_wechat.datax import discover
        def first(url,headers,timeout):
            if '/search'in url:return 200,envelope([{'id':'gh_one','name':'学校发布'}])
            if 'cursor='in url:raise TimeoutError()
            return 200,envelope([], 'next',warnings=[{'code':'items_dropped'}],capability='wechat_mp.accounts.articles.list')
        self.assertFalse(discover(self.repo,self.client(first),[{'account_name':'学校发布'}],tabs=['articles'])['api_enumeration_complete'])
        last=lambda *args:(200,envelope([],capability='wechat_mp.accounts.articles.list'))
        self.assertFalse(discover(self.repo,self.client(last),[{'account_name':'学校发布'}],tabs=['articles'])['api_enumeration_complete'])

    def test_malformed_nested_payload_is_recorded_as_incomplete(self):
        from ccnu_wechat.datax import discover
        bad=envelope([]);bad['data']=[]
        result=discover(self.repo,self.client(lambda *args:(200,bad)),[{'account_name':'学校发布'}],tabs=['articles'])
        self.assertFalse(result['api_enumeration_complete'])
        self.assertEqual(result['accounts'][0]['walks'][0]['status'],'invalid_page')

    def test_cost_audit_is_exported_from_saved_responses(self):
        from ccnu_wechat.datax import discover,export_mappings
        result=discover(self.repo,self.client(lambda *args:(200,envelope([]))),[{'account_name':'学校发布'}])
        result=export_mappings(self.repo,self.root/'out')
        self.assertEqual(result['billing']['settled_usd'],'0.02')
        self.assertEqual(result['billing']['requests_attempted'],1)

class IntegrityTests(unittest.TestCase):
    setUp=DiscoveryTests.setUp
    client=DiscoveryTests.client
    def test_unseen_requested_name_keeps_batch_incomplete(self):
        from ccnu_wechat.datax import discover,discovery_status
        discover(self.repo,self.client(lambda *args:(200,envelope([]))),[{'account_name':'学校发布'}])
        result=discovery_status(self.repo,[{'account_name':'学校发布'},{'account_name':'未发现账号'}])
        self.assertEqual(len(result['accounts']),2)
        self.assertFalse(result['api_enumeration_complete'])

    def test_nonstring_result_status_is_incomplete_instead_of_crash(self):
        from ccnu_wechat.datax import discover
        response=envelope([]);response['meta']['result_status']=[]
        result=discover(self.repo,self.client(lambda *args:(200,response)),[{'account_name':'学校发布'}])
        self.assertFalse(result['api_enumeration_complete'])

    def test_null_url_is_retained_as_gap_instead_of_crash(self):
        from ccnu_wechat.datax import discover
        def send(url,headers,timeout):
            if '/search'in url:return 200,envelope([{'id':'gh_one','name':'学校发布'}])
            return 200,envelope([{'id':'1','url':None,'author':{'id':'gh_one'}}],capability='wechat_mp.accounts.articles.list')
        self.assertFalse(discover(self.repo,self.client(send),[{'account_name':'学校发布'}])['api_enumeration_complete'])

class ExpirationTests(unittest.TestCase):
    setUp=DiscoveryTests.setUp
    client=DiscoveryTests.client
    def test_expired_cursor_never_retries_automatically(self):
        from ccnu_wechat.datax import discover
        def send(url,headers,timeout):
            if '/search'in url:return 200,envelope([{'id':'gh_one','name':'学校发布'}])
            response=envelope([], 'expired',capability='wechat_mp.accounts.articles.list');response['page']['cursor_expires_at']='2000-01-01T00:00:00Z'
            return 200,response
        r=discover(self.repo,self.client(send),[{'account_name':'学校发布'}],tabs=['articles'])
        self.assertFalse(r['api_enumeration_complete'])
        self.assertIn('cursor_expired',[w['status'] for w in r['accounts'][0]['walks']])

    def test_expired_idempotency_does_not_issue_new_request(self):
        from ccnu_wechat.datax_client import DataXClient,DataXError
        c=self.client(lambda *args:(_ for _ in ()).throw(TimeoutError()))
        with self.assertRaises(DataXError):c.call('wechat.accounts.search',{'query':'学校'})
        with self.store.db:self.store.db.execute('UPDATE wx_dx_calls SET created=0')
        with self.assertRaises(DataXError) as e:self.client(lambda *args:self.fail('不能自动重发')).call('wechat.accounts.search',{'query':'学校'})
        self.assertEqual(e.exception.code,'idempotency_expired')

    def test_explicit_original_id_disambiguates_exact_matches(self):
        from ccnu_wechat.datax import discover
        def send(url,headers,timeout):
            if '/search'in url:return 200,envelope([{'id':'gh_one','name':'学校发布'},{'id':'gh_two','name':'学校发布'}])
            self.assertEqual(parse_qs(urlsplit(url).query)['id'],['gh_two'])
            return 200,envelope([],capability='wechat_mp.accounts.articles.list')
        result=discover(self.repo,self.client(send),[{'account_name':'学校发布','original_id':'gh_two'}],tabs=['articles'])
        self.assertTrue(result['api_enumeration_complete'])
        self.assertEqual(result['accounts'][0]['original_id'],'gh_two')

class StopPolicyTests(unittest.TestCase):
    setUp=DiscoveryTests.setUp
    client=DiscoveryTests.client
    def test_rate_limit_stops_other_tabs_and_accounts(self):
        from ccnu_wechat.datax import discover
        count=[]
        def send(url,headers,timeout):
            count.append(url)
            if '/search'in url:return 200,envelope([{'id':'gh_one','name':'学校发布'}])
            return 429,{'code':'rate_limited','retry':'yes','retry_after_seconds':60}
        result=discover(self.repo,self.client(send),[{'account_name':'学校发布'},{'account_name':'学院发布'}])
        self.assertFalse(result['api_enumeration_complete'])
        self.assertEqual(len(count),2)

class AuditTests(unittest.TestCase):
    setUp=DiscoveryTests.setUp
    client=DiscoveryTests.client
    def test_budget_audit_tracks_retries_and_last_execution_limits(self):
        from ccnu_wechat.datax import discovery_status
        from ccnu_wechat.datax_client import DataXError
        def fail(*args):raise TimeoutError()
        c=self.client(fail,max_calls=2)
        for _ in range(2):
            with self.assertRaises(DataXError):c.call('wechat.accounts.search',{'query':'学校'})
        state=discovery_status(self.repo)
        self.assertEqual(state['billing']['requests_attempted'],2)
        self.assertEqual(state['billing']['last_execution']['calls_remaining'],0)

class ProviderHttpLinksTests(unittest.TestCase):
    setUp=DiscoveryTests.setUp
    client=DiscoveryTests.client
    def test_official_http_links_upgrade_and_keep_original(self):
        from ccnu_wechat.datax import discover
        original='http://mp.weixin.qq.com/s?__biz=ABC%3D&mid=100&idx=1&sn=xyz&scene=126#rd'
        def send(url,headers,timeout):
            if '/search'in url:return 200,envelope([{'id':'gh_one','name':'学校发布'}])
            return 200,envelope([{'id':'100','url':original,'author':{'id':'gh_one'}}],capability='wechat_mp.accounts.articles.list')
        r=discover(self.repo,self.client(send),[{'account_name':'学校发布'}],tabs=['articles'])
        self.assertTrue(r['api_enumeration_complete'])
        saved=self.store.rows('SELECT url,metadata FROM wx_dx_articles')[0]
        self.assertEqual(saved['url'],'https://mp.weixin.qq.com/s?__biz=ABC%3D&mid=100&idx=1&sn=xyz')
        self.assertEqual(json.loads(saved['metadata'])['provider_url'],original)

class ExactNameStopTests(unittest.TestCase):
    setUp=DiscoveryTests.setUp
    client=DiscoveryTests.client
    def test_exact_name_on_first_page_skips_remaining_search_pages(self):
        from ccnu_wechat.datax import discover
        calls=[]
        def send(url,headers,timeout):
            q=parse_qs(urlsplit(url).query);calls.append(q)
            if '/search' in url:
                self.assertNotIn('cursor',q,'找到精确名称后不得继续搜索分页')
                return 200,envelope([{'id':'other','name':'学校发布新闻'},{'id':'gh_one','name':'学校发布'}],'unneeded-search-cursor')
            return 200,envelope([],capability='wechat_mp.accounts.articles.list')
        r=discover(self.repo,self.client(send),[{'account_name':'学校发布'}],tabs=['articles'])
        self.assertTrue(r['api_enumeration_complete'])
        self.assertEqual(len(calls),2)
        search=next(w for w in r['accounts'][0]['walks'] if w['endpoint']=='wechat.accounts.search')
        self.assertEqual(search['status'],'matched')
        self.assertEqual(search['complete'],0,'精确匹配不能伪报搜索末页')

class ParallelPlanTests(unittest.TestCase):
    """并行抓取的公众号↔浏览器映射计划（不启动子进程）。"""
    def test_by_account_gives_each_account_one_browser_and_full_scope(self):
        from ccnu_wechat_datax import parallel_worker_plan
        plan=parallel_worker_plan(['WXA-a','WXA-b'],9,by_account=True)
        self.assertEqual(plan,[{'shard':(1,0),'accounts':['WXA-a']},{'shard':(1,0),'accounts':['WXA-b']}])

    def test_by_account_deduplicates_and_caps_at_eight(self):
        from ccnu_wechat_datax import parallel_worker_plan
        self.assertEqual([p['accounts'] for p in parallel_worker_plan(['A','A','B'],3,by_account=True)],[['A'],['B']])
        with self.assertRaises(ValueError):parallel_worker_plan([],3,by_account=True)
        with self.assertRaises(ValueError):parallel_worker_plan([f'A{i}' for i in range(9)],9,by_account=True)

    def test_rowid_shard_plan_covers_every_index_exactly_once(self):
        from ccnu_wechat_datax import parallel_worker_plan
        plan=parallel_worker_plan(['A','B'],4)
        self.assertEqual([p['shard'] for p in plan],[(4,0),(4,1),(4,2),(4,3)])
        self.assertTrue(all(p['accounts']==['A','B'] for p in plan))

class ParallelCliTests(unittest.TestCase):
    def config(self,root):
        names=root/'names.txt';names.write_text('学校发布\n',encoding='utf-8')
        config=root/'config.json'
        config.write_text(json.dumps({'db_path':str(root/'pilot.sqlite3'),'accounts_path':None,
            'registry_path':None,'output_dir':str(root/'out'),'names_path':str(names)}),encoding='utf-8')
        return config

    def test_workers_by_account_routes_to_per_account_plan(self):
        import ccnu_wechat_datax
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);seen={}
            def fake(cfg,args,names,workers,by_account=False):
                seen.update(workers=workers,by_account=by_account);return 0
            with patch.object(ccnu_wechat_datax,'_parallel_fetch',side_effect=fake):
                rc=ccnu_wechat_datax.main(['fetch','--config',str(self.config(root)),'--workers-by-account'])
            self.assertEqual(rc,0);self.assertTrue(seen['by_account'])

    def test_parallel_discover_is_rejected_before_calls(self):
        import ccnu_wechat_datax
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(ccnu_wechat_datax,'discover',side_effect=AssertionError('不得并行发现')):
                self.assertEqual(ccnu_wechat_datax.main(['discover','--config',str(self.config(root)),'--workers','2']),2)

class ShardStartupTests(unittest.TestCase):
    """并行子进程启动时只读账号，不再重写 wx_accounts（2026-12-04 database is locked 回归）。"""
    def test_shard_child_does_not_rewrite_accounts_on_startup(self):
        import os
        import types
        import ccnu_wechat_datax
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            cfg={'db_path':Path(tmp)/'pilot.sqlite3'}
            with patch.dict(os.environ,{'CCNU_ACCOUNT_IDS':'["WXA-a"]'}), \
                 patch('ccnu_wechat_datax.Repository.sync_accounts',side_effect=AssertionError('分片子进程不得重写账号')), \
                 patch('ccnu_wechat_datax.run_fetch',return_value={'status':'ok'}) as fetch:
                self.assertEqual(ccnu_wechat_datax._run_one(cfg,types.SimpleNamespace(command='fetch'),[],shard=(1,0)),0)
            self.assertEqual(fetch.call_args.args[3],['WXA-a'])

class MinGapConfigTests(unittest.TestCase):
    def test_min_gap_below_floor_is_rejected_before_any_work(self):
        import ccnu_wechat_datax
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);names=root/'names.txt';names.write_text('学校发布\n',encoding='utf-8')
            config=root/'config.json'
            config.write_text(json.dumps({'db_path':str(root/'pilot.sqlite3'),'accounts_path':None,
                'registry_path':None,'output_dir':str(root/'out'),'names_path':str(names),
                'min_gap_seconds':0.1}),encoding='utf-8')
            self.assertEqual(ccnu_wechat_datax.main(['fetch','--config',str(config),'--dry-run']),2)

class ProxyParseTests(unittest.TestCase):
    def test_proxy_formats_and_rejections(self):
        from ccnu_wechat_datax import parse_proxy
        self.assertEqual(parse_proxy('http://user:pass@1.2.3.4:8080'),
                         {'server':'http://1.2.3.4:8080','username':'user','password':'pass'})
        self.assertEqual(parse_proxy('http://1.2.3.4'), {'server':'http://1.2.3.4:80'})
        self.assertEqual(parse_proxy('socks5h://127.0.0.1:1080'), {'server':'socks5://127.0.0.1:1080'})
        self.assertEqual(parse_proxy('socks5://127.0.0.1'), {'server':'socks5://127.0.0.1:1080'})
        self.assertEqual(parse_proxy('socks5://u:p@h:1080'),
                         {'server':'socks5://h:1080','username':'u','password':'p'})
        with self.assertRaises(ValueError):
            parse_proxy('not-a-proxy')
        self.assertIsNone(parse_proxy(''))

class RotationPolicyTests(unittest.TestCase):
    def test_rotated_proxy_changes_only_on_second_round(self):
        from ccnu_wechat.browser_batch import rotated_proxy
        calls = []
        def provider():
            calls.append(1)
            return {'server': 'http://new:1'}
        current = {'server': 'http://old:1'}
        self.assertEqual(rotated_proxy(current, provider, 1), current)
        self.assertEqual(calls, [])
        self.assertEqual(rotated_proxy(current, provider, 2), {'server': 'http://new:1'})
        self.assertEqual(len(calls), 1)

    def test_juliang_provider_raises_when_quota_exhausted(self):
        from ccnu_wechat_datax import juliangip_provider
        from ccnu_wechat.browser_batch import ProxyQuotaExhausted
        quota = ('{"code":408,"msg":"\u5f53\u524d\u4e1a\u52a1\u65e0\u53ef\u7528'
                 '\u4f59\u91cf\uff0c\u53ef\u5347\u7ea7\u8ba2\u5355"}').encode()
        with self.assertRaises(ProxyQuotaExhausted):
            juliangip_provider('http://api', fetch=lambda url: quota)()
        def boom(url):
            raise RuntimeError('network')
        self.assertIsNone(juliangip_provider('http://api', fetch=boom)())

    def test_alternating_provider_switches_carrier_every_batch(self):
        from ccnu_wechat_datax import alternating_juliangip_provider
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'pilot.sqlite3'
            calls = []
            def fetch(url):
                calls.append('A' if 'isp=1' in url else 'B')
                return b'{"code":200,"data":{"proxy_list":["1.2.3.4:1"]}}'
            provider = alternating_juliangip_provider('http://x?isp=1', 'http://x?isp=3',
                                                      db_path=db, batch=15, fetch=fetch)
            for _ in range(31):
                provider()
            self.assertEqual(calls[:15], ['A'] * 15)
            self.assertEqual(calls[15:30], ['B'] * 15)
            self.assertEqual(calls[30], 'A')

    def test_alternating_provider_falls_back_to_other_carrier(self):
        from ccnu_wechat_datax import alternating_juliangip_provider
        from ccnu_wechat.browser_batch import ProxyQuotaExhausted
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'pilot.sqlite3'
            def fetch(url):
                if 'isp=1' in url:
                    return ('{"code":408,"msg":"\u5f53\u524d\u4e1a\u52a1\u65e0\u53ef\u7528'
                            '\u4f59\u91cf"}').encode()
                return b'{"code":200,"data":{"proxy_list":["5.6.7.8:1"]}}'
            provider = alternating_juliangip_provider('http://x?isp=1', 'http://x?isp=3',
                                                      db_path=db, batch=15, fetch=fetch)
            self.assertEqual(provider(), {'server': 'http://5.6.7.8:1'})
            def both(url):
                return ('{"code":408,"msg":"\u65e0\u53ef\u7528\u4f59\u91cf"}').encode()
            exhausted = alternating_juliangip_provider('http://x?isp=1', 'http://x?isp=3',
                                                       db_path=db, batch=15, fetch=both)
            with self.assertRaises(ProxyQuotaExhausted):
                exhausted()

    def test_kdl_provider_parses_ip_and_auth(self):
        from ccnu_wechat_datax import kdl_proxy_provider
        provider = kdl_proxy_provider('http://api', 'u', 'p',
            fetch=lambda url: b'{"code":0,"data":{"proxy_list":["1.2.3.4:88"]}}')
        self.assertEqual(provider(), {'server': 'http://1.2.3.4:88', 'username': 'u', 'password': 'p'})
        def boom(url):
            raise RuntimeError('network')
        self.assertIsNone(kdl_proxy_provider('http://api', 'u', 'p', fetch=boom)())
