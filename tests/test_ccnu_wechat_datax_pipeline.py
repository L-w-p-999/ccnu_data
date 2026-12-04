"""用户选源身份、真实SQLite投影和发布门槛。"""
import gzip,json,sys,tempfile,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from ccnu_pilot.storage import Store
from ccnu_wechat.repository import Repository
from test_ccnu_wechat import article,URL
from test_ccnu_wechat_datax import envelope

class DataXPipelineTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  self.root=Path(self.tmp.name);self.store=Store(self.root/'pilot.sqlite3');self.addCleanup(self.store.close);self.repo=Repository(self.store)
 def discover(self):
  from ccnu_wechat.datax import discover
  from ccnu_wechat.datax_client import DataXClient
  def send(url,headers,timeout):
   if '/search' in url:return 200,envelope([{'id':'gh_one','name':'学校发布'}])
   return 200,envelope([{'id':'one','url':URL,'title':'通知','author':{'id':'gh_one'}}],capability='wechat_mp.accounts.articles.list')
  return discover(self.repo,DataXClient(self.store.db,'fixture',send=send,interval=0,max_spend='1'),[{'account_name':'学校发布'}],tabs=['articles'])
 def raw(self,original='gh_one'):
  return article(date='2020-01-01').replace(b'var biz',f'var user_name="{original}";var biz'.encode())
 def test_user_selected_identity_without_school_org_is_projected_and_delivered(self):
  self.discover();did=self.repo.capture(URL,self.raw())
  self.assertEqual(len(self.store.rows('SELECT * FROM documents')),1)
  metadata=json.loads(self.store.rows('SELECT metadata FROM wx_articles')[0]['metadata'])
  self.assertEqual(metadata['organization_ids'],[])
  self.assertEqual(metadata['source_selection'],'user_selected')
  self.assertFalse(metadata['subject_verified'])
  from ccnu_topics import snapshot
  from ccnu_kb import builder,enrich_m2,eval_m3
  import ccnu_quality_filter
  snapshot.freeze(self.root/'pilot.sqlite3',self.root/'snapshot')
  ccnu_quality_filter.run(self.root/'snapshot',self.root/'quality',as_of='2026-12-02')
  builder.run_build(self.root/'quality',self.root/'m1',database=self.root/'pilot.sqlite3',as_of='2026-12-02')
  cache=self.root/'cache.jsonl';cache.touch()
  enrich_m2.export_enriched_corpus(self.root/'m1',cache,self.root/'delivery',model='fixture')
  with gzip.open(self.root/'delivery/documents.jsonl.gz','rt') as f:docs=[json.loads(x) for x in f]
  self.assertEqual(len(docs),1);self.assertEqual(docs[0]['doc_id'],did)
  self.assertEqual(docs[0]['source_selection'],'user_selected')
  self.assertEqual(docs[0]['published_date'],'2020-01-01')
  cat=json.loads((self.root/'delivery/kb_catalog/wechat_accounts_catalog.json').read_text())
  self.assertTrue(cat['datax_discovery']['api_enumeration_complete'])
  eval_m3.generate_golden_benchmark(self.root/'delivery',target_count=5)
  eval_m3.write_checksums(self.root/'delivery')
  report=eval_m3.verify_delivery(self.root/'delivery',min_m2_coverage_pct=0,strict=False)
  self.assertTrue(report['ok'],report['errors'])
 def test_wrong_original_id_cannot_publish_even_when_display_name_matches(self):
  self.discover();self.repo.capture(URL,self.raw('gh_other'))
  self.assertEqual(self.store.rows('SELECT * FROM documents'),[])
 def test_revoked_existing_account_cannot_be_auto_selected_again(self):
  a={'wechat_account_id':'WXA-revoked','display_name':'学校发布','wechat_id':'gh_one','enabled':False,'review_status':'撤回','organization_ids':[]}
  self.repo.sync_accounts([a]);self.discover();self.repo.capture(URL,self.raw())
  self.assertEqual(self.store.rows('SELECT * FROM documents'),[])
 def test_incomplete_discovery_blocks_publish_and_skip_model_is_rejected(self):
  from ccnu_wechat_datax import publish
  from ccnu_kb.pipeline import PipelineConfig
  cfg=PipelineConfig(db_path=self.root/'pilot.sqlite3',m2_backend='skip')
  with self.assertRaises(ValueError):publish(self.repo,cfg,{'api_enumeration_complete':True},output=self.root/'out')
  cfg.m2_backend='auto'
  with self.assertRaises(ValueError):publish(self.repo,cfg,{'api_enumeration_complete':False},output=self.root/'out')
  self.assertFalse((self.root/'out').exists())

if __name__=='__main__':unittest.main()

class SourceRefreshTests(unittest.TestCase):
 setUp=DataXPipelineTests.setUp
 discover=DataXPipelineTests.discover
 raw=DataXPipelineTests.raw
 def test_sync_does_not_publish_article_without_list_mapping(self):
  self.discover();self.repo.capture(URL,self.raw())
  with self.repo.db:self.repo.db.execute('DELETE FROM wx_dx_articles')
  accounts=[json.loads(r['metadata']) for r in self.store.rows('SELECT metadata FROM wx_accounts')]
  self.repo.sync_accounts(accounts)
  self.assertEqual(self.store.rows('SELECT * FROM documents'),[])
 def test_verified_biz_alone_does_not_override_conflicting_original_id(self):
  self.discover()
  a=json.loads(self.store.rows('SELECT metadata FROM wx_accounts')[0]['metadata']);a['biz_id']='ABC='
  self.repo.sync_accounts([a]);self.repo.capture(URL,self.raw('gh_other'))
  self.assertEqual(self.store.rows('SELECT * FROM documents'),[])

class UrlImportEvidenceTests(unittest.TestCase):
 setUp=DataXPipelineTests.setUp
 discover=DataXPipelineTests.discover
 raw=DataXPipelineTests.raw
 def account_id(self):
  return self.store.rows('SELECT account_id FROM wx_accounts')[0]['account_id']
 def import_table(self,url,account_id):
  with self.repo.db:
   self.repo.db.execute("CREATE TABLE IF NOT EXISTS wx_url_import_articles(import_id TEXT NOT NULL,url TEXT NOT NULL,account_id TEXT NOT NULL,metadata TEXT NOT NULL,PRIMARY KEY(import_id,url))")
   self.repo.db.execute("INSERT OR REPLACE INTO wx_url_import_articles VALUES('imp',?,?,'{}')",(url,account_id))
 def test_url_import_list_evidence_projects_without_datax_mapping(self):
  self.discover()
  with self.repo.db:self.repo.db.execute('DELETE FROM wx_dx_articles')
  self.import_table(URL,self.account_id())
  did=self.repo.capture(URL,self.raw())
  self.assertEqual(len(self.store.rows('SELECT * FROM documents')),1)
  self.assertEqual(self.store.rows('SELECT doc_id FROM wx_articles')[0]['doc_id'],did)
 def test_capture_stores_body_once_without_html_copies(self):
  self.discover()
  with self.repo.db:self.repo.db.execute('DELETE FROM wx_dx_articles')
  self.import_table(URL,self.account_id())
  did=self.repo.capture(URL,self.raw())
  version=self.store.rows('SELECT LENGTH(html) h,raw_hash FROM wx_versions WHERE doc_id=?',(did,))[0]
  self.assertEqual(version['h'],0)
  self.assertTrue(version['raw_hash'])
  self.assertEqual(self.store.db.execute('SELECT LENGTH(html) FROM pages WHERE url=?',(URL,)).fetchone()[0],0)
  self.assertTrue(self.store.db.execute('SELECT body FROM documents WHERE url=?',(URL,)).fetchone()[0].strip())
 def test_url_import_row_for_other_account_is_not_evidence(self):
  self.discover()
  with self.repo.db:self.repo.db.execute('DELETE FROM wx_dx_articles')
  self.import_table(URL,'WXA-OTHER')
  self.repo.capture(URL,self.raw())
  self.assertEqual(self.store.rows('SELECT * FROM documents'),[])
 def test_sync_restores_projection_from_url_import_evidence(self):
  self.discover();self.repo.capture(URL,self.raw())
  with self.repo.db:self.repo.db.execute('DELETE FROM wx_dx_articles')
  accounts=[json.loads(r['metadata']) for r in self.store.rows('SELECT metadata FROM wx_accounts')]
  self.repo.sync_accounts(accounts)
  self.assertEqual(self.store.rows('SELECT * FROM documents'),[])
  self.import_table(URL,self.account_id())
  self.repo.sync_accounts(accounts)
  self.assertEqual(len(self.store.rows('SELECT * FROM documents')),1)

class ModelPublishTests(unittest.TestCase):
 setUp=DataXPipelineTests.setUp
 discover=DataXPipelineTests.discover
 raw=DataXPipelineTests.raw
 def test_full_pipeline_calls_model_and_publishes_verified_gzip(self):
  from unittest.mock import patch
  from ccnu_kb import pipeline
  from ccnu_wechat_datax import publish
  from test_ccnu_kb_pipeline import _FakeCloudClient
  discovery=self.discover();self.repo.capture(URL,self.raw())
  cfg=pipeline.PipelineConfig(db_path=self.root/'pilot.sqlite3',registry_path=self.root/'no-registry.json',
      releases_root=self.root/'releases',latest_pointer=self.root/'LATEST.json',
      shared_cache_path=self.root/'enrichment.jsonl',seed_caches=[],reports_mirror_dir=None,
      m2_backend='dashscope',eval_target_cases=5,enable_attachment_rescue=False,min_m2_coverage_pct=95)
  client=_FakeCloudClient()
  with patch('ccnu_kb.pipeline._resolve_cloud_client',return_value=client):
   result=publish(self.repo,cfg,discovery,output=self.root/'out',run_id='datax-test')
  self.assertGreater(client.calls,0)
  latest=json.loads((self.root/'LATEST.json').read_text());self.assertTrue(latest['verified_ok'])
  delivery=Path(latest['delivery_dir'])
  with gzip.open(delivery/'documents.jsonl.gz','rt') as f:docs=[json.loads(x) for x in f]
  self.assertEqual(len(docs),1);self.assertEqual(docs[0]['summary_source'],'llm:qwen-flash')
  self.assertEqual(docs[0]['source_kind'],'wechat')
  cat=json.loads((delivery/'kb_catalog/wechat_accounts_catalog.json').read_text())
  self.assertTrue(cat['datax_publication']['collection_complete'])
  from ccnu_kb import eval_m3
  self.assertTrue(eval_m3.verify_delivery(delivery,strict=False)['ok'])

class PublishResumeTests(unittest.TestCase):
 setUp=DataXPipelineTests.setUp
 discover=DataXPipelineTests.discover
 raw=DataXPipelineTests.raw
 def test_resume_release_from_different_database_is_rejected(self):
  from ccnu_wechat_datax import publish
  from ccnu_kb.pipeline import PipelineConfig
  from unittest.mock import patch
  discovery=self.discover();self.repo.capture(URL,self.raw())
  resume=self.root/'old-release';resume.mkdir()
  (resume/'pipeline_state.json').write_text(json.dumps({'config':{'db_path':'/another/pilot.sqlite3'},'stages':{'snapshot':{'done':True}}}))
  cfg=PipelineConfig(db_path=self.root/'pilot.sqlite3',m2_backend='auto')
  with patch('ccnu_wechat_datax.run_pipeline',side_effect=AssertionError('不得发布其他数据库快照')):
   with self.assertRaises(ValueError):publish(self.repo,cfg,discovery,output=self.root/'out',resume_dir=resume)

class CompletionSafetyTests(unittest.TestCase):
 setUp=DataXPipelineTests.setUp
 discover=DataXPipelineTests.discover
 raw=DataXPipelineTests.raw
 def test_revoked_source_is_not_collection_complete(self):
  from ccnu_wechat_datax import collection_status
  d=self.discover();self.repo.capture(URL,self.raw())
  accounts=[dict(json.loads(r['metadata']),enabled=False) for r in self.store.rows('SELECT metadata FROM wx_accounts')]
  self.repo.sync_accounts(accounts)
  self.assertFalse(collection_status(self.repo,d)['collection_complete'])
 def test_long_url_conflicting_page_identity_cannot_project(self):
  from ccnu_wechat.datax import discover
  from ccnu_wechat.datax_client import DataXClient
  url='https://mp.weixin.qq.com/s?__biz=ABC%3D&mid=999&idx=1&sn=x'
  def send(address,headers,timeout):
   if '/search'in address:return 200,envelope([{'id':'gh_one','name':'学校发布'}])
   return 200,envelope([{'id':'wrong','url':url,'author':{'id':'gh_one'}}],capability='wechat_mp.accounts.articles.list')
  discover(self.repo,DataXClient(self.repo.db,'fixture',send=send,interval=0),[{'account_name':'学校发布'}],tabs=['articles'])
  with self.assertRaises(ValueError):self.repo.capture(url,self.raw())
  self.assertEqual(self.store.rows('SELECT * FROM documents'),[])
 def test_wrong_account_refresh_preserves_prior_valid_body(self):
  self.discover();self.repo.capture(URL,self.raw())
  with self.assertRaises(ValueError):self.repo.capture(URL,self.raw('gh_other'))
  self.assertEqual(len(self.store.rows('SELECT * FROM documents')),1)
  self.assertEqual(self.store.rows('SELECT content_status FROM wx_articles')[0]['content_status'],'readable')

class ModelCoverageGateTests(unittest.TestCase):
 setUp=DataXPipelineTests.setUp
 discover=DataXPipelineTests.discover
 raw=DataXPipelineTests.raw
 def test_model_failures_cannot_update_formal_pointer(self):
  from ccnu_wechat_datax import publish
  from ccnu_kb import pipeline
  from unittest.mock import patch
  d=self.discover();self.repo.capture(URL,self.raw())
  class FailedModel:
   model='fixture'
   def chat_json(self,*a,**k):raise RuntimeError('model unavailable')
  cfg=pipeline.PipelineConfig(db_path=self.root/'pilot.sqlite3',registry_path=self.root/'missing.json',
      releases_root=self.root/'releases',latest_pointer=self.root/'LATEST.json',shared_cache_path=self.root/'cache.jsonl',
      seed_caches=[],reports_mirror_dir=None,m2_backend='dashscope',m2_auto_retry_limit=0,eval_target_cases=5)
  with patch('ccnu_kb.pipeline._resolve_cloud_client',return_value=FailedModel()):
   with self.assertRaises(ValueError):publish(self.repo,cfg,d,output=self.root/'out',run_id='failed-model')
  self.assertFalse(cfg.latest_pointer.exists())

class CliIntegrationTests(unittest.TestCase):
 def test_fetch_cli_wires_real_batch_with_no_pending_jobs(self):
  import ccnu_wechat_datax
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp);names=root/'names.txt';names.write_text('学校发布\n')
   config=root/'config.json';config.write_text(json.dumps({'db_path':str(root/'pilot.sqlite3'),
       'accounts_path':None,'registry_path':None,'output_dir':str(root/'out'),'names_path':str(names)}))
   self.assertEqual(ccnu_wechat_datax.main(['fetch','--config',str(config)]),2)
   self.assertFalse(json.loads((root/'out/collection_status.json').read_text())['collection_complete'])
