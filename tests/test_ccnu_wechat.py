"""微信采集的离线行为回归；网络在 HTTP 边界注入固定响应。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from ccnu_pilot.access import Response, StopHost
from ccnu_pilot.storage import Store
try:
    from ccnu_wechat import parser, repository, collector
except ImportError:
    parser = repository = collector = None

URL = "https://mp.weixin.qq.com/s/short-token"
LONG = "https://mp.weixin.qq.com/s?__biz=ABC%3D&mid=100&idx=1&sn=xyz"
ACCOUNT = {"wechat_account_id": "WXA-ONE", "display_name": "学校发布", "biz_id": "ABC=",
           "organization_ids": ["ORG-ONE"], "org_group": "functional_office", "authority_tier": 1,
           "review_status": "通过", "evidence_url": "https://www.ccnu.edu.cn/wechat.htm", "enabled": True}

def article(body=None, *, biz="ABC=", title="学生办理休学手续通知", date="2026-11-25"):
    body = body if body is not None else "<p>学生办理休学需提交书面申请，经所在学院审核后交本科生院审批，请准备诊断证明和家长知情同意书。</p>"
    return (f'<html><meta property="og:title" content="{title}"><h1 id="activity-name">{title}</h1>'
            f'<span id="js_name">学校发布</span><span id="publish_time">{date}</span>'
            f'<script>var biz = "{biz}"; var mid = "100"; var idx = "1";</script>'
            f'<div id="js_content">{body}</div><div>阅读原文 赞 分享</div></html>').encode()

class WechatTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(parser, "微信采集模块尚未实现")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "pilot.sqlite3")
        self.addCleanup(self.store.close)
        self.repo = repository.Repository(self.store)
        self.repo.sync_accounts([ACCOUNT])

    def test_parser_preserves_text_table_images_and_account(self):
        parsed = parser.parse_article(article('<p>第一段</p><img data-src="https://mmbiz.qpic.cn/a.png">'
            '<table><tr><th>材料</th><th>份数</th></tr><tr><td>证明</td><td>1</td></tr></table>'), URL)
        self.assertEqual(parsed["biz_id"], "ABC=")
        self.assertEqual(parsed["published"], "2026-11-25")
        self.assertIn("| 材料 | 份数 |", parsed["body"])
        self.assertEqual([b["kind"] for b in parsed["blocks"]], ["text", "image", "text"])
        self.assertNotIn("阅读原文", parsed["body"])

    def test_url_validation_and_tracking_aliases(self):
        self.assertEqual(parser.article_key(LONG), "ABC=|100|1")
        self.assertEqual(parser.normalize_url(URL + "?scene=1#wechat_redirect"), URL)
        for bad in ("https://mp.weixin.qq.com.evil/s/a", "https://user@mp.weixin.qq.com/s/a",
                    "https://mp.weixin.qq.com/mp/profile_ext", "http://127.0.0.1/s/a"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parser.normalize_url(bad)

    def test_alias_update_keeps_id_and_one_fts_row(self):
        self.repo.enqueue(URL, "官网", ACCOUNT["wechat_account_id"])
        did = self.repo.capture(URL, article())
        self.repo.enqueue(LONG, "人工")
        self.assertEqual(self.repo.capture(LONG, article()), did)
        self.assertEqual(len(self.store.rows("SELECT * FROM documents")), 1)
        self.assertEqual(len(self.store.rows("SELECT * FROM fulltext")), 1)
        self.assertEqual(len(self.store.rows("SELECT * FROM wx_versions")), 1)
        self.repo.enqueue(URL, "复查", force=True)
        self.repo.capture(URL, article('<p>休学材料变更，补交学院证明。</p>'))
        self.assertEqual(len(self.store.rows("SELECT * FROM wx_versions")), 2)
        self.assertEqual(self.store.rows("SELECT body FROM documents")[0]["body"], "休学材料变更，补交学院证明。")

    def test_unknown_and_mismatched_accounts_are_not_projected(self):
        self.repo.enqueue(URL, "官网", "WXA-ONE")
        self.repo.capture(URL, article(biz="OTHER"))
        self.assertEqual(self.store.rows("SELECT * FROM documents"), [])
        self.assertEqual(self.repo.report()["articles"][0]["content_status"], "unverified")

    def test_image_only_is_archived_until_explicit_cached_ocr(self):
        self.repo.enqueue(URL, "人工")
        did = self.repo.capture(URL, article('<img data-src="https://mmbiz.qpic.cn/a.png">'))
        self.assertEqual(self.store.rows("SELECT * FROM documents"), [])
        self.assertEqual(self.repo.report()["articles"][0]["content_status"], "pending_ocr")
        self.repo.save_asset(did, "https://mmbiz.qpic.cn/a.png", b"image", "image/png")
        calls = []
        def ocr(data):
            calls.append(data)
            return "办理手续需要提交学院审核证明。"
        collector.ocr_article(self.repo, did, ocr=ocr, model="fixture")
        collector.ocr_article(self.repo, did, ocr=ocr, model="fixture")
        self.assertEqual(len(calls), 1)
        self.assertIn("学院审核证明", self.store.rows("SELECT body FROM documents")[0]["body"])

    def test_restriction_pauses_all_accounts_and_preserves_content(self):
        self.repo.enqueue(URL, "人工")
        self.repo.capture(URL, article())
        self.repo.enqueue(URL, "复查", force=True)
        def send(url, **kwargs):
            if url.endswith("robots.txt"):
                return Response(200, "text/plain", b"User-agent: *\nAllow: /\n")
            return Response(200, "text/html", '<title>请输入验证码</title>'.encode())
        collector.fetch_pending(self.repo, send=send, interval=0)
        self.assertTrue(self.store.is_paused("mp.weixin.qq.com"))
        self.assertEqual(len(self.store.rows("SELECT * FROM documents")), 1)
        self.assertIn("paused", {r["status"] for r in self.store.rows("SELECT * FROM wx_jobs")})

    def test_deleted_article_removes_only_current_projection(self):
        self.repo.enqueue(URL, "人工")
        self.repo.capture(URL, article())
        self.repo.mark_deleted(URL, '<div>该内容已被发布者删除</div>'.encode())
        self.assertEqual(self.store.rows("SELECT * FROM documents"), [])
        self.assertEqual(self.store.rows("SELECT * FROM fulltext"), [])
        self.assertEqual(len(self.store.rows("SELECT * FROM wx_versions")), 2)

    def test_discovery_recovers_link_only_cached_pages_and_survives_restart(self):
        with self.store.db:
            self.store.db.execute("INSERT INTO jobs(url,source,kind,depth,position) VALUES(?,?,?,?,?)",
                                  ("https://www.ccnu.edu.cn/info/1.htm", "学校", "article", 0, 0))
            self.store.db.execute("INSERT INTO pages VALUES(?,?,?,?)", ("https://www.ccnu.edu.cn/info/1.htm", 0, "x",
                f'<a href="{LONG.replace("&", "&amp;")}">通知</a>'.encode()))
        collector.discover_cached(self.repo, ["www.ccnu.edu.cn"])
        self.assertEqual(len(self.store.rows("SELECT * FROM wx_jobs")), 1)
        second = repository.Repository(self.store)
        collector.discover_cached(second, ["www.ccnu.edu.cn"])
        self.assertEqual(len(self.store.rows("SELECT * FROM wx_jobs")), 1)

    def test_cross_host_redirect_is_not_requested(self):
        self.repo.enqueue(URL, "人工")
        visited = []
        def send(url, **kwargs):
            visited.append(url)
            if url.endswith("robots.txt"):
                return Response(404, "text/plain", b"")
            return Response(302, "text/html", b"", location="https://evil.example/a")
        collector.fetch_pending(self.repo, send=send, interval=0)
        self.assertFalse(any("evil.example" in u for u in visited))
        self.assertEqual(self.store.rows("SELECT * FROM documents"), [])

    def test_account_overlay_and_manual_import(self):
        base = self.root / "registry.json"
        overlay = self.root / "accounts.json"
        base.write_text(json.dumps({"wechat_accounts": [dict(ACCOUNT, display_name="旧名称")]}))
        overlay.write_text(json.dumps({"accounts": [ACCOUNT]}))
        self.assertEqual(repository.load_accounts(base, overlay)[0]["display_name"], "学校发布")
        links = self.root / "links.csv"
        links.write_text('url,wechat_account_id,evidence_url\n' + URL + ',WXA-ONE,https://www.ccnu.edu.cn/a\n')
        collector.import_links(self.repo, links)
        self.assertEqual(self.store.rows("SELECT expected_account FROM wx_jobs")[0]["expected_account"], "WXA-ONE")

    def test_snapshot_quality_m1_m2_preserve_frozen_account_source(self):
        import gzip
        from ccnu_topics import snapshot
        from ccnu_kb import builder, enrich_m2, chunker
        import ccnu_quality_filter
        self.repo.enqueue(URL, "人工")
        did = self.repo.capture(URL, article())
        snap = self.root / "snapshot"
        snapshot.freeze(self.root / "pilot.sqlite3", snap)
        self.assertTrue((snap / "wechat.json").exists())
        # 改动活动数据库不应改变已冻结文章的机构元数据。
        with self.store.db:
            self.store.db.execute("UPDATE wx_articles SET metadata='{}'")
        quality_dir = self.root / "quality"
        ccnu_quality_filter.run(snap, quality_dir, as_of="2026-11-30")
        out = self.root / "m1"
        builder.run_build(quality_dir, out, database=self.root / "pilot.sqlite3", as_of="2026-11-30")
        with gzip.open(out / "documents.jsonl.gz", "rt") as stream:
            docs = [json.loads(line) for line in stream]
        self.assertEqual(docs[0]["doc_id"], did)
        self.assertEqual(docs[0]["source_id"], "WXA-ONE")
        self.assertEqual(docs[0]["authority_tier"], 1)
        self.assertEqual(next(chunker.chunk_document(docs[0]))["source_id"], "WXA-ONE")
        delivered = self.root / "delivery"
        cache = self.root / "empty.jsonl"
        cache.touch()
        enrich_m2.export_enriched_corpus(out, cache, delivered, model="fixture")
        self.assertTrue((delivered / "kb_catalog/wechat_accounts_catalog.json").exists())
        cat = json.loads((delivered / "kb_catalog/wechat_accounts_catalog.json").read_text())
        self.assertEqual(cat["accounts"][0]["wechat_account_id"], "WXA-ONE")

    def test_snapshot_tampering_is_rejected(self):
        from ccnu_topics import snapshot
        self.repo.enqueue(URL, "人工")
        self.repo.capture(URL, article())
        folder = self.root / "snapshot"
        snapshot.freeze(self.root / "pilot.sqlite3", folder)
        (folder / "wechat.json").write_text("{}")
        with self.assertRaises(ValueError):
            snapshot.read_snapshot(folder)

    def test_version_series_does_not_merge_accounts(self):
        from ccnu_kb.classifier import assign_version_series
        docs = [{"host": "mp.weixin.qq.com", "source_id": aid, "source_kind": "wechat", "doc_type": "notice",
                 "title_clean": "本科生学籍变动申请办理通知", "published_date": date, "url": URL + aid,
                 "doc_id": aid} for aid, date in [("A", "2025-11-01"), ("B", "2026-11-01")]]
        assign_version_series(docs)
        self.assertTrue(all(not d["series_id"] for d in docs))

    def test_old_article_archived_without_current_projection(self):
        self.repo.enqueue(URL, "人工")
        def send(url):
            if url.endswith("robots.txt"):
                return Response(404, "text/plain", b"")
            return Response(200, "text/html", article(date="2020-01-01"))
        collector.fetch_pending(self.repo, send=send, interval=0, as_of="2026-11-30")
        self.assertEqual(self.store.rows("SELECT * FROM documents"), [])
        self.assertEqual(self.repo.report()["counts"], {"out_of_window": 1})

    def test_cli_local_html_import_and_dry_run_do_not_request_network(self):
        import subprocess
        config = self.root / "config.json"
        accounts = self.root / "accounts.json"
        accounts.write_text(json.dumps({"accounts": [ACCOUNT]}))
        config.write_text(json.dumps({"db_path": str(self.root / "local.sqlite3"),
            "accounts_path": str(accounts), "registry_path": "", "discovery_pages": [], "interval": 5}))
        source = self.root / "article.html"
        source.write_bytes(article())
        cli = str(Path(__file__).resolve().parents[1] / "tools/ccnu_wechat_pilot.py")
        result = subprocess.run([sys.executable, cli, "import-html", "--config", str(config),
            "--url", URL, "--file", str(source)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        dry = subprocess.run([sys.executable, cli, "run", "--config", str(config), "--dry-run"], capture_output=True, text=True)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertTrue(json.loads(dry.stdout)["dry_run"])

    def test_pipeline_can_enable_wechat_before_snapshot_and_propagates_database(self):
        from ccnu_kb import pipeline
        from unittest.mock import patch
        config = self.root / "kb.json"
        config.write_text(json.dumps({"run_wechat": True, "wechat_config_path": "configs/wechat.json"}))
        cfg = pipeline.PipelineConfig.from_json(config, repo_root=self.root)
        self.assertTrue(getattr(cfg, "run_wechat", False))
        self.assertEqual(cfg.wechat_config_path, self.root / "configs/wechat.json")
        cfg.db_path = self.root / "pilot.sqlite3"
        cfg.releases_root = self.root / "releases"
        cfg.latest_pointer = self.root / "LATEST.json"
        cfg.shared_cache_path = self.root / "cache.jsonl"
        cfg.seed_caches = []
        cfg.reports_mirror_dir = None
        cfg.registry_path = self.root / "missing.json"
        cfg.m2_backend = "skip"
        cfg.as_of = "2026-11-30"
        cfg.min_m2_coverage_pct = 0
        def run_collection(path, *, db_override):
            self.assertEqual(db_override, cfg.db_path)
            self.repo.enqueue(URL, "人工")
            self.repo.capture(URL, article())
            return {"paused": False}
        with patch("ccnu_wechat_pilot.run_collection", side_effect=run_collection):
            result = pipeline.run_pipeline(cfg, run_id="test-wechat")
        self.assertTrue(cfg.latest_pointer.exists())
        state = json.loads((cfg.releases_root / "test-wechat/pipeline_state.json").read_text())
        self.assertTrue(state["stages"]["wechat"]["done"])

    def test_account_metadata_corruption_blocks_delivery(self):
        import gzip
        from ccnu_topics import snapshot
        from ccnu_kb import builder, enrich_m2, eval_m3
        import ccnu_quality_filter
        self.repo.enqueue(URL, "人工")
        self.repo.capture(URL, article())
        snapshot.freeze(self.root / "pilot.sqlite3", self.root / "s")
        ccnu_quality_filter.run(self.root / "s", self.root / "q", as_of="2026-11-30")
        builder.run_build(self.root / "q", self.root / "m1", database=self.root / "pilot.sqlite3", as_of="2026-11-30")
        cache = self.root / "cache.jsonl"
        cache.touch()
        delivery = self.root / "delivery"
        enrich_m2.export_enriched_corpus(self.root / "m1", cache, delivery, model="fixture")
        docs_path = delivery / "documents.jsonl.gz"
        with gzip.open(docs_path, "rt") as stream:
            doc = json.loads(stream.readline())
        doc["source_id"] = "WXA-WRONG"
        with gzip.open(docs_path, "wt") as stream:
            stream.write(json.dumps(doc) + "\n")
        eval_m3.write_checksums(delivery)
        with self.assertRaises(ValueError):
            eval_m3.verify_delivery(delivery, min_m2_coverage_pct=0)

    def test_different_long_images_are_not_deduplicated_as_same_caption(self):
        from ccnu_selection.quality import assess_quality, DROP_EXACT_DUPLICATE
        text = "本周校园服务办理方式有调整，具体安排详见下图，请师生提前准备材料并按时到现场办理。"
        rows = [{"url": URL + str(i), "title": "办理通知", "source": "学校", "body": text, "published": "2026-11-25"} for i in (1, 2)]
        ctx = {r["url"]: {"wx_image_signature": [f"image-{i}"]} for i, r in enumerate(rows)}
        decisions = assess_quality(rows, ctx)
        self.assertFalse(any(d["decision"] == DROP_EXACT_DUPLICATE for d in decisions))

    def test_account_reapproval_updates_frozen_metadata_without_recrawl(self):
        self.repo.enqueue(URL, "人工")
        self.repo.capture(URL, article())
        self.repo.sync_accounts([dict(ACCOUNT, organization_ids=["ORG-NEW"], authority_tier=2)])
        meta = self.repo.report()["articles"][0]
        self.assertEqual(meta["organization_ids"], ["ORG-NEW"])
        self.assertEqual(meta["authority_tier"], 2)
        self.repo.sync_accounts([dict(ACCOUNT, enabled=False)])
        self.assertEqual(self.store.rows("SELECT * FROM documents"), [])
        self.repo.sync_accounts([ACCOUNT])
        self.assertEqual(len(self.store.rows("SELECT * FROM documents")), 1)

    def test_newly_verified_account_is_promoted_from_quarantine(self):
        self.repo.sync_accounts([])
        self.repo.enqueue(URL, "人工")
        self.repo.capture(URL, article())
        self.assertEqual(self.store.rows("SELECT * FROM documents"), [])
        self.repo.sync_accounts([ACCOUNT])
        self.assertEqual(len(self.store.rows("SELECT * FROM documents")), 1)

    def test_request_budget_interruption_leaves_job_resumable(self):
        self.repo.enqueue(URL, "人工")
        def transient(url):
            if url.endswith("robots.txt"):
                return Response(404, "text/plain", b"")
            return Response(503, "text/plain", b"")
        collector.fetch_pending(self.repo, send=transient, interval=0, limit=1, download_images=False)
        job = self.store.rows("SELECT * FROM wx_jobs")[0]
        self.assertEqual(job["status"], "pending")
        def good(url):
            return Response(404, "text/plain", b"") if url.endswith("robots.txt") else Response(200, "text/html", article())
        collector.fetch_pending(self.repo, send=good, interval=0, download_images=False)
        self.assertEqual(len(self.store.rows("SELECT * FROM documents")), 1)

    def test_platform_captcha_redirect_pauses_instead_of_failed_link(self):
        self.repo.enqueue(URL, "人工")
        def redirect(url):
            return (Response(404, "text/plain", b"") if url.endswith("robots.txt") else
                    Response(302, "text/html", b"", location="https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?x=1"))
        collector.fetch_pending(self.repo, send=redirect, interval=0)
        self.assertTrue(self.store.is_paused("mp.weixin.qq.com"))

    def test_new_wechat_catalog_is_in_delivery_checksums(self):
        from ccnu_kb import eval_m3
        folder = self.root / "delivery"
        (folder / "kb_catalog").mkdir(parents=True)
        (folder / "kb_catalog/wechat_accounts_catalog.json").write_text("{}")
        eval_m3.write_checksums(folder)
        self.assertIn("kb_catalog/wechat_accounts_catalog.json", (folder / "checksums.sha256").read_text())

    def test_initial_unverified_short_alias_can_later_merge_with_long_identity(self):
        self.repo.enqueue(URL, "人工")
        first = self.repo.capture(URL, article().replace(b'var mid = "100";', b'var mid = "";'))
        self.repo.enqueue(LONG, "人工")
        self.repo.capture(LONG, article())
        self.repo.enqueue(URL, "复查", force=True)
        self.assertEqual(self.repo.capture(URL, article()), first)
        self.assertEqual(len(self.store.rows("SELECT * FROM wx_articles")), 1)
        self.assertEqual(len(self.store.rows("SELECT * FROM documents")), 1)

    def test_numeric_js_fields_and_escaped_biz_are_parsed(self):
        raw = article().replace(b'var mid = "100";', b'var mid = 100;').replace(
            b'var idx = "1";', b'var idx = 1;').replace(b'"ABC="', b'"ABC\\x3d"')
        p = parser.parse_article(raw, URL)
        self.assertEqual(p["identity"], "ABC=|100|1")

    def test_short_caption_with_image_is_not_indexed_before_ocr(self):
        self.repo.enqueue(URL, "人工")
        self.repo.capture(URL, article('<p>具体见下图</p><img data-src="https://mmbiz.qpic.cn/a.png">'))
        self.assertEqual(self.repo.report()["counts"], {"pending_ocr": 1})
        self.assertEqual(self.store.rows("SELECT * FROM documents"), [])

    def test_image_request_failure_does_not_escape_host_pause_or_oversave(self):
        from ccnu_pilot.access import Access
        self.repo.enqueue(URL, "人工")
        did = self.repo.capture(URL, article('<img data-src="https://mmbiz.qpic.cn/a.png">'))
        def send(url):
            if url.endswith("robots.txt"):
                return Response(404, "text/plain", b"")
            return Response(200, "image/png", b'\x89PNG\r\n\x1a\n' + b'x' * 20)
        access = Access(self.store, send=send, interval=0, per_host=10, max_bytes=collector.FILE_LIMIT)
        collector.download_assets(self.repo, access, budget=10)
        self.assertIsNone(self.store.rows("SELECT data FROM wx_assets")[0]["data"])
        self.assertEqual(self.store.rows("SELECT status FROM wx_assets")[0]["status"], "over_budget")

    def test_school_attachment_links_from_wechat_enter_existing_attachment_queue(self):
        self.repo.enqueue(URL, "人工")
        self.repo.capture(URL, article('<p>请先阅读申请流程，下载材料填写后在截止日期前交到学校办公室。</p>'
            '<a href="https://jwc.ccnu.edu.cn/files/form.pdf">申请表</a>'))
        links = self.store.rows("SELECT parent_url,url FROM attachment_links")
        self.assertEqual(links, [{"parent_url": URL, "url": "https://jwc.ccnu.edu.cn/files/form.pdf"}])

    def test_asset_download_respects_total_budget_including_rejected_data(self):
        from ccnu_pilot.access import Access
        self.repo.enqueue(URL, "人工")
        self.repo.capture(URL, article('<img src="https://mmbiz.qpic.cn/1"><img src="https://mmbiz.qpic.cn/2">'))
        urls = []
        def send(url):
            urls.append(url)
            return Response(404, "text/plain", b"") if url.endswith("robots.txt") else Response(200, "text/html", b'x' * 11)
        collector.download_assets(self.repo, Access(self.store, send=send, interval=0, per_host=10), budget=10)
        self.assertEqual(len([u for u in urls if not u.endswith("robots.txt")]), 1)

    def test_html_import_rejects_challenge_and_preserves_last_good_body(self):
        self.repo.enqueue(URL, "人工")
        self.repo.capture(URL, article())
        with self.assertRaises(ValueError):
            self.repo.capture(URL, '<title>请输入验证码</title>'.encode())
        self.assertEqual(len(self.store.rows("SELECT * FROM documents")), 1)

    def test_ocr_does_not_index_new_content_from_unapproved_hint(self):
        self.repo.enqueue(URL, "人工", "WXA-WRONG")
        self.repo.capture(URL, article('<img src="https://mmbiz.qpic.cn/a.png">'))
        self.repo.sync_accounts([ACCOUNT])
        self.assertEqual(self.store.rows("SELECT * FROM documents"), [])

    def test_real_article_mentioning_captcha_in_platform_script_is_not_paused(self):
        self.repo.enqueue(URL, "人工")
        raw = article().replace(b'</html>', b'<script>var verification_url="/mp/wappoc_appmsgcaptcha";</script></html>')
        def send(url):
            return Response(404, "text/plain", b"") if url.endswith("robots.txt") else Response(200, "text/html", raw)
        collector.fetch_pending(self.repo, send=send, interval=0, download_images=False)
        self.assertFalse(self.store.is_paused("mp.weixin.qq.com"))
        self.assertEqual(len(self.store.rows("SELECT * FROM documents")), 1)

    def test_image_original_remains_archived_after_article_image_changes(self):
        self.repo.enqueue(URL, "人工")
        did = self.repo.capture(URL, article('<img src="https://mmbiz.qpic.cn/a">'))
        self.repo.save_asset(did, "https://mmbiz.qpic.cn/a", b"original-image", "image/png")
        self.repo.capture(URL, article('<img src="https://mmbiz.qpic.cn/b">'))
        self.assertTrue(self.store.rows("SELECT * FROM wx_asset_originals WHERE data=?", (b"original-image",)))

    def test_out_of_window_record_stays_out_after_account_sync(self):
        self.repo.enqueue(URL, "人工")
        def send(url):
            return Response(404, "text/plain", b"") if url.endswith("robots.txt") else Response(200, "text/html", article(date="2020-01-01"))
        collector.fetch_pending(self.repo, send=send, interval=0, as_of="2026-11-30", download_images=False)
        self.repo.sync_accounts([ACCOUNT])
        self.assertEqual(self.store.rows("SELECT * FROM documents"), [])

    def test_wechat_quality_replay_uses_frozen_context(self):
        from ccnu_topics import snapshot
        import ccnu_quality_filter
        self.repo.enqueue(URL, "人工")
        self.repo.capture(URL, article())
        snapshot.freeze(self.root / "pilot.sqlite3", self.root / "snap")
        ccnu_quality_filter.run(self.root / "snap", self.root / "q1", db_path=self.root / "pilot.sqlite3", as_of="2026-11-30")
        expected = json.loads((self.root / "q1/run.json").read_text())
        ccnu_quality_filter.run(self.root / "snap", self.root / "q2", context_path=self.root / "q1/db_context.jsonl.gz",
                               as_of="2026-11-30", expected=expected)

    def test_discovery_follows_school_pages_and_public_wechat_redirect_without_cross_domain(self):
        from unittest.mock import patch
        root = "https://www.ccnu.edu.cn/"
        detail = root + "info/1.htm"
        def send(url):
            if url.endswith("robots.txt"):
                return Response(404, "text/plain", b"")
            if url == root:
                return Response(200, "text/html", b'<a href="/info/1.htm">notice</a><a href="https://evil.example/a.htm">out</a>')
            self.assertEqual(url, detail)
            return Response(302, "text/html", b"", location=URL)
        with patch("ccnu_pilot.access.time.sleep"):
            collector.discover_web(self.repo, [root], send=send)
        jobs = self.store.rows("SELECT url FROM wx_jobs")
        self.assertEqual(jobs, [{"url": URL}])
        self.assertFalse(any("evil.example" in r["url"] for r in self.store.rows("SELECT url FROM requests")))

    def test_discovery_robots_deny_prevents_article_request(self):
        requested = []
        def send(url):
            requested.append(url)
            return Response(200, "text/plain", b'User-agent: *\nDisallow: /\n')
        self.repo.enqueue(URL, "人工")
        collector.fetch_pending(self.repo, send=send, interval=0, download_images=False)
        self.assertEqual(requested, ["https://mp.weixin.qq.com/robots.txt"])
        self.assertEqual(self.store.rows("SELECT * FROM documents"), [])

    def test_short_redirect_long_url_supplies_article_identity_and_alias(self):
        self.repo.enqueue(URL, "人工")
        raw = article().replace(b'var mid = "100";', b'var mid = "";').replace(b'var idx = "1";', b'var idx = "";')
        def send(url):
            if url.endswith("robots.txt"):
                return Response(404, "text/plain", b"")
            if url == URL:
                return Response(302, "text/html", b"", location=LONG)
            return Response(200, "text/html", raw)
        collector.fetch_pending(self.repo, send=send, interval=0, download_images=False)
        self.assertEqual(self.store.rows("SELECT identity FROM wx_articles")[0]["identity"], "ABC=|100|1")
        self.assertEqual(len(self.store.rows("SELECT * FROM wx_aliases")), 2)

    def test_browser_saved_html_over_network_limit_can_be_imported_locally(self):
        import subprocess
        config = self.root / "local-config.json"
        accounts = self.root / "accounts.json"
        accounts.write_text(json.dumps({"accounts": [ACCOUNT]}))
        config.write_text(json.dumps({"db_path": str(self.root / "saved.sqlite3"), "accounts_path": str(accounts), "registry_path": ""}))
        raw = article() + b'<!--' + b'x' * (5 * 1024 * 1024) + b'-->'
        source = self.root / "saved.html"
        source.write_bytes(raw)
        cli = str(Path(__file__).resolve().parents[1] / "tools/ccnu_wechat_pilot.py")
        result = subprocess.run([sys.executable, cli, "import-html", "--config", str(config), "--url", URL,
                                 "--file", str(source)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        # 网络入口继续遵守原来的 5 MiB 限制，不能用本地导入放宽它。
        with self.assertRaisesRegex(ValueError, "大小预算"):
            self.repo.capture(URL, raw)

    def test_empty_image_placeholders_are_not_counted_as_article_images(self):
        parsed = parser.parse_article(article('<p>正文</p><img><img data-src="https://mmbiz.qpic.cn/a">'), URL)
        self.assertEqual([b['url'] for b in parsed['blocks'] if b['kind'] == 'image'], ['https://mmbiz.qpic.cn/a'])

    def test_saved_images_imported_locally_without_following_outside_paths(self):
        from unittest.mock import patch
        assets = self.root / 'saved_files'
        assets.mkdir()
        png = b'\x89PNG\r\n\x1a\n' + b'x' * 20
        (assets / 'photo').write_bytes(png)
        outside = self.root.parent / (self.root.name + '-outside.png')
        outside.write_bytes(png)
        self.addCleanup(outside.unlink)
        raw = article('<p>图文内容</p><img src="./saved_files/photo" data-src="https://mmbiz.qpic.cn/a">'
                      f'<img src="../{outside.name}" data-src="https://mmbiz.qpic.cn/b">')
        source = self.root / 'saved.html'
        source.write_bytes(raw)
        self.repo.enqueue(URL, '人工')
        did = self.repo.capture(URL, raw)
        with patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('不得联网')):
            result = collector.import_saved_assets(self.repo, did, source)
        self.assertEqual(result['imported'], 1)
        rows = self.store.rows('SELECT url,data FROM wx_assets ORDER BY url')
        self.assertEqual(rows[0]['data'], png)
        self.assertIsNone(rows[1]['data'])

    def test_online_browser_result_is_archived_and_exported_without_local_html(self):
        try:
            from ccnu_wechat.browser import collect_url
        except ImportError:
            collect_url = None
        self.assertIsNotNone(collect_url, '尚无线上浏览器采集入口')
        result = collect_url(self.repo, URL, self.root / 'online', runner=lambda **kw: {
            'status': 'ok', 'url': URL, 'html': article().decode(), 'http_status': 200,
            'images': []}, allow_history=True)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(len(self.store.rows('SELECT * FROM documents')), 1)
        body = self.store.rows('SELECT body FROM documents')[0]['body']
        self.assertIn('学生办理休学', body)
        self.assertEqual(list((self.root / 'online').glob('*.html')), [])
        self.assertEqual(list((self.root / 'online').glob('*.txt')), [])
        self.assertEqual(self.store.rows('SELECT outcome FROM requests')[0]['outcome'], 'browser:ok')

    def test_online_browser_challenge_returns_required_action_and_preserves_old_text(self):
        try:
            from ccnu_wechat.browser import collect_url
        except ImportError:
            collect_url = None
        self.assertIsNotNone(collect_url, '尚无线上浏览器采集入口')
        self.repo.enqueue(URL, '人工')
        self.repo.capture(URL, article())
        result = collect_url(self.repo, URL, self.root / 'online', runner=lambda **kw: {
            'status': 'needs_verification', 'url': 'https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha',
            'http_status': 200, 'detail': '请在浏览器完成验证'}, allow_history=True)
        self.assertEqual(result['status'], 'needs_verification')
        self.assertEqual(len(self.store.rows('SELECT * FROM documents')), 1)
        self.assertEqual(self.store.rows('SELECT status FROM wx_jobs')[0]['status'], 'needs_verification')

    def test_online_browser_unverified_article_is_readable_but_not_published(self):
        try:
            from ccnu_wechat.browser import collect_url
        except ImportError:
            collect_url = None
        self.assertIsNotNone(collect_url, '尚无线上浏览器采集入口')
        self.repo.sync_accounts([])
        result = collect_url(self.repo, URL, self.root / 'online', runner=lambda **kw: {
            'status': 'ok', 'url': URL, 'html': article().decode(), 'http_status': 200, 'images': []},
            allow_history=True)
        self.assertEqual(result['content_status'], 'unverified')
        metadata = json.loads(self.store.rows('SELECT metadata FROM wx_articles')[0]['metadata'])
        self.assertIn('学生办理休学', metadata['body'])
        self.assertEqual(list((self.root / 'online').glob('*.html')), [])
        self.assertEqual(self.store.rows('SELECT * FROM documents'), [])

    def test_online_browser_image_fragment_does_not_prevent_archiving(self):
        from ccnu_wechat.browser import collect_url
        import base64
        png = b'\x89PNG\r\n\x1a\n' + b'x' * 20
        result = collect_url(self.repo, URL, self.root / 'online', runner=lambda **kw: {
            'status': 'ok', 'url': URL, 'html': article('<p>文章正文图文说明</p><img data-src="https://mmbiz.qpic.cn/a#imgIndex=1">').decode(),
            'http_status': 200, 'images': [{'url':'https://mmbiz.qpic.cn/a','mime':'image/png','data':base64.b64encode(png).decode()}]},
            allow_history=True)
        self.assertEqual(result['images_saved'], 1)

    def test_browser_cli_unsuccessful_result_has_nonzero_exit(self):
        from unittest.mock import patch
        import contextlib, io
        import ccnu_wechat_pilot
        config = self.root / 'browser-config.json'
        config.write_text(json.dumps({'db_path':str(self.root/'cli.sqlite3'),'registry_path':'','accounts_path':''}))
        args = ['ccnu_wechat_pilot.py','browser-fetch','--config',str(config),'--url',URL]
        with patch.object(sys,'argv',args), patch('ccnu_wechat.browser.collect_url',return_value={'status':'needs_verification'}), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as stopped:
                ccnu_wechat_pilot.main()
        self.assertEqual(stopped.exception.code, 2)

if __name__ == "__main__":
    unittest.main()
