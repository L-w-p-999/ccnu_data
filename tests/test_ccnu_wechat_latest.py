import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from ccnu_wechat.latest import collect_latest

class LatestTests(unittest.TestCase):
    def test_rate_limit_is_persistent_and_restarting_does_not_request_again(self):
        with tempfile.TemporaryDirectory() as folder:
            calls=[]
            def run(**kw):
                calls.append(kw)
                return {'status':'rate_limited','latest_verified':False,'articles':[],'code':200013}
            kw=dict(account='学校体育',biz_id='ABC=',output=Path(folder)/'out',profile=Path(folder)/'profile',runner=run)
            self.assertEqual(collect_latest(**kw)['status'],'rate_limited')
            self.assertEqual(collect_latest(**kw)['status'],'paused')
            self.assertEqual(len(calls),1)
            collect_latest(**kw,resume=True)
            self.assertEqual(len(calls),2)

    def test_exports_csv_consumable_by_existing_import_links(self):
        from ccnu_wechat.collector import import_links
        from ccnu_wechat.repository import Repository
        from ccnu_pilot.storage import Store
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            def run(**kw):
                return {'status':'ok','latest_verified':True,'articles':[{'title':'通知,体育','url':'https://mp.weixin.qq.com/s/a','published':'2026-11-30T00:00:00Z','biz_id':'ABC='}]}
            result=collect_latest(account='体育',output=root/'out',profile=root/'profile',runner=run,limit=1)
            with open(result['csv_path'],newline='',encoding='utf-8-sig') as f:
                self.assertEqual(list(csv.DictReader(f))[0]['title'],'通知,体育')
            store=Store(root/'pilot.sqlite3')
            try:
                self.assertEqual(import_links(Repository(store),Path(result['csv_path'])),1)
            finally:
                store.close()
            saved=json.loads(Path(result['json_path']).read_text())
            self.assertTrue(saved['latest_verified'])
            def failure(**kw):return {'status':'needs_login','latest_verified':False,'articles':[]}
            collect_latest(account='体育',output=root/'out',profile=root/'profile',runner=failure)
            with open(result['csv_path'],newline='',encoding='utf-8-sig') as f:
                self.assertEqual(list(csv.DictReader(f)),[])

    def test_invalid_wait_or_limit_does_not_launch_browser(self):
        for values in ({'limit':0},{'verify_wait_seconds':301}):
            with self.assertRaises(ValueError):
                collect_latest(account='体育',output=Path('/unused'),profile=Path('/unused'),**values)

    def test_failed_resume_does_not_remove_persistent_pause(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            kw=dict(account='体育',output=root/'out',profile=root/'profile')
            collect_latest(**kw,runner=lambda **_: {'status':'rate_limited','articles':[],'code':200013})
            def failed_launch(**_):
                raise RuntimeError('browser could not launch')
            with self.assertRaises(RuntimeError):
                collect_latest(**kw,resume=True,runner=failed_launch)
            def must_not_run(**_):
                self.fail('failed resume must preserve pause')
            self.assertEqual(collect_latest(**kw,runner=must_not_run)['status'],'paused')

if __name__=='__main__':unittest.main()
