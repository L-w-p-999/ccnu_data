"""所有用例都在临时目录读取模拟密钥。不依赖本机私有 YAML，也不发起实际模型或数据库网络请求。"""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml

from ccnu_app import cli
from ccnu_app.collectors.website.disk_budget import GIB, DiskBudget
from ccnu_app.config import Settings, TEMPLATE
from ccnu_app.processing import classifier, chunker
from ccnu_app.processing import bailian, ocr


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "config.yaml"
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def load(self, **data):
        self.path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        return Settings.load(self.path, root=self.root)

    def invoke(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(0, cli.main(["--config", str(self.path), *args]), errors.getvalue())
        return json.loads(output.getvalue())

    def test_template_bootstrap_never_overwrites_local_secrets(self):
        # 首次启动只复制空模板。替换应用对象后，可以在不创建真实数据库的情况下测试重复初始化。
        with patch.object(cli, "DEFAULT_CONFIG", self.path), patch.object(cli, "Application"):
            self.assertEqual(0, cli.main(["init"]))
            self.assertEqual(TEMPLATE.read_bytes(), self.path.read_bytes())
            self.assertFalse(any(Settings.load(self.path).preview()["secrets_configured"].values()))
            self.load(secrets={"MYSQL_PASSWORD": "local-only"})
            self.assertEqual(0, cli.main(["init"]))
            self.assertEqual("local-only", Settings.load(self.path).database_password())

    def test_credentials_are_scoped_and_hidden(self):
        private = "fake # value: local"
        (self.root / ".env").write_text("DASHSCOPE_API_KEY=obsolete", encoding="utf-8")
        self.assertEqual("", self.load(application={"batch_size": 10}).pipeline.dashscope_key())
        settings = self.load(secrets={"MYSQL_PASSWORD": private, "DASHSCOPE_API_KEY": private})
        cfg = settings.pipeline
        self.assertEqual(private, cfg.dashscope_key())
        self.assertNotIn("DASHSCOPE_API_KEY", os.environ)
        self.assertNotIn(private, repr(settings))
        with patch.object(cli, "Application", side_effect=AssertionError("预览不能打开数据库")):
            preview = self.invoke("config")
            plan = self.invoke("admin", "pipeline", "run", "--dry-run")
        self.assertTrue(preview["secrets_configured"]["MYSQL_PASSWORD"])
        self.assertTrue(plan["ocr_key_configured"])
        self.assertNotIn(private, str((preview, plan)))
        self.assertEqual({"DASHSCOPE_API_KEY", "MYSQL_PASSWORD", "DATAXAPI_API_KEY"}, set(preview["secrets_configured"]))

    def test_bailian_clients_share_the_config_and_respect_overrides(self):
        # 仅构造客户端，不联网。工作区的真实令牌不能影响测试。
        base = "https://dashscope.aliyuncs.com/compatible-mode/v1"
        app = self.load(pipeline={"web_work_dir": "web", "m2_model": "from-file", "dashscope_url": base},
                        secrets={"DASHSCOPE_API_KEY": "local", "MYSQL_PASSWORD": "db-only"})
        self.assertEqual(self.root / "web", app.pipeline.web_work_dir)
        chat = bailian.BailianChatClient(app.pipeline)
        batch = bailian.BailianBatchClient(app.pipeline)
        self.assertEqual((base, base), (chat.api_base, batch.base_url))
        self.assertEqual(("local", "local"), (chat._api_key, batch._api_key))
        self.assertEqual("from-file", chat.model)
        os.environ["CCNU_M2_MODEL"] = "from-env"
        run = ("admin", "pipeline", "run", "--dry-run")
        self.assertEqual("from-env", self.invoke(*run)["m2_model"])
        for mode in ("auto", "dashscope", "bailian-batch", "skip"):
            plan = self.invoke(*run, "--m2-backend", mode, "--m2-model", "from-cli")
            self.assertEqual((mode, "from-cli"), (plan["m2_backend"], plan["m2_model"]))

    def test_all_bailian_requests_use_one_endpoint_and_auth_header(self):
        # 截获标准库请求并返回内存中的模拟响应，实际验证地址、请求头和模型选择，不访问外网。
        base = "https://dashscope.aliyuncs.com/compatible-mode/v1"
        cfg = self.load(pipeline={"dashscope_url": base + "/", "m2_max_tokens": 321},
                        secrets={"DASHSCOPE_API_KEY": "mock-service-key"}).pipeline
        response = json.dumps({"choices": [{"message": {"content": "{}"}}]}).encode()
        with patch("urllib.request.urlopen", side_effect=lambda *a, **kw: io.BytesIO(response)) as send:
            bailian.BailianChatClient(cfg).chat_json([], retries=0)
            bailian.BailianBatchClient(cfg).get_batch("test-id")
            ocr.DashScopeOCRClient(api_key=cfg.dashscope_key(), api_base=cfg.dashscope_url,
                                   model=cfg.ocr_model).ocr_jpeg(b"sample", retries=0)
        chat, batch, vision = (call.args[0] for call in send.call_args_list)
        self.assertEqual(base + "/chat/completions", chat.full_url)
        self.assertEqual(chat.full_url, vision.full_url)
        self.assertEqual(base + "/batches/test-id", batch.full_url)
        self.assertEqual(cfg.m2_model, json.loads(chat.data)["model"])
        self.assertEqual(321, json.loads(chat.data)["max_tokens"])
        self.assertEqual(cfg.ocr_model, json.loads(vision.data)["model"])
        for request in (chat, batch, vision):
            self.assertEqual("Bearer mock-service-key", request.get_header("Authorization"))
            self.assertNotIn(b"mock-service-key", request.data or b"")

    def test_database_password_cannot_authorize_model_calls(self):
        cfg = self.load(secrets={"MYSQL_PASSWORD": "db-only"}).pipeline
        self.assertFalse(self.invoke("admin", "pipeline", "run", "--dry-run")["ocr_key_configured"])
        for client in (bailian.BailianChatClient, bailian.BailianBatchClient):
            with self.subTest(client=client.__name__), self.assertRaisesRegex(RuntimeError, "DASHSCOPE_API_KEY"):
                client(cfg)

    def test_only_bailian_is_configurable(self):
        # 旧供应商和重复的 OCR 配置应明确报错，防止升级时静默地改用其他服务。
        for field in ("ollama_url", "deepseek_url", "openai_url", "ocr_base_url", "m2_api_key_env"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "未知字段"):
                self.load(pipeline={field: "old-setting"})
        for name in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "OCR_API_KEY"):
            with self.subTest(credential=name), self.assertRaisesRegex(ValueError, "secrets"):
                self.load(secrets={name: "retired"})
        with self.assertRaisesRegex(ValueError, "m2_backend"):
            self.load(pipeline={"m2_backend": "ollama"})

    def test_one_storage_budget_and_mysql_only(self):
        with self.assertRaises(ValueError):
            self.load(application={"database": "app.db"})
        limits = {"disk_limit_gib": 12, "disk_reserve_gib": 3}
        settings = self.load(application=limits)
        self.assertIs(settings.limits, settings.pipeline.limits)
        preview = settings.preview()
        for name, value in limits.items():
            self.assertEqual(value, preview["application"][name])
            self.assertNotIn(name, preview["pipeline"])
        disk = DiskBudget.from_config(self.root, settings.pipeline.limits)
        self.assertEqual((12 * GIB, 3 * GIB), (disk.limit, disk.reserve))

    def test_mysql_password_overrides_never_enter_public_config(self):
        # 配置可预览，驱动连接前才取密码。特殊字符和首尾空格不得被 URL 解析或裁剪。
        settings = self.load(secrets={"MYSQL_PASSWORD": " yaml:/#@ "})
        self.assertEqual(" yaml:/#@ ", settings.database_password())
        self.assertNotIn(" yaml:/#@ ", vars(settings.pipeline).values())
        self.assertTrue(settings.database.startswith("mysql://"))
        os.environ["MYSQL_PASSWORD"] = "env-secret"
        self.assertEqual("env-secret", settings.database_password())
        self.assertEqual("*** ***", settings.redact(" yaml:/#@  env-secret"))
        for private in ("yaml:/#@", "env-secret"):
            self.assertNotIn(private, repr(settings))
            self.assertNotIn(private, str(self.invoke("config")))

    def test_missing_password_rejects_database_connection(self):
        settings = self.load(application={"database": "mysql://app@127.0.0.1:13306/demo"})
        with self.assertRaisesRegex(ValueError, "MYSQL_PASSWORD"):
            cli.Application(settings)
        self.assertFalse((self.root / "data").exists())

    def test_weekly_account_config_and_unique_business_ids(self):
        cfg = Settings.load(TEMPLATE, root=self.root)
        self.assertEqual({"web": 3600, "wechat": 7 * 86400},
                         {s.task.value: s.interval_seconds for s in cfg.schedules})
        with self.assertRaisesRegex(ValueError, "biz_id"):
            self.load(sources={"wechat": [{"name": "同名", "original_id": oid, "biz_id": "重复"}
                                          for oid in ("gh_a", "gh_b")]})

    def test_wechat_tabs_are_explicit_and_unique(self):
        self.assertEqual(["articles"], self.load(pipeline={}).pipeline.wechat_tabs)
        tabs = ["articles", "videos", "images"]
        self.assertEqual(tabs, self.load(pipeline={"wechat_tabs": tabs}).pipeline.wechat_tabs)
        for invalid in ([], ["articles", "articles"], ["invalid"], ["articles", {}], "articles"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "wechat_tabs"):
                self.load(pipeline={"wechat_tabs": invalid})

    def test_bad_config_fails_before_work_and_does_not_echo_inputs(self):
        with self.assertRaises(FileNotFoundError):
            Settings.load(self.path)
        for text in (
            "application: {mysql_password: private-value}", "pipeline: {dashscope_api_key: private-value}",
            "application: {database: 'mysql://app:private-value@localhost/db'}",
            "application: {database: 'mysql://app@localhost:99999/db'}",
            "application: {database: 'mysql://app@localhost/db?password=private-value'}",
            "application: {database: 'mysqll://app@localhost/db'}",
            "application: {database: 'mysql://app@localhost:0/db'}",
            "application: {unknown_setting: 0}",
            "pipeline: {attachment_batch_size: 181}", "pipeline: {attachment_workers: 7}", "pipeline: {crawl_workers: 13}",
            "application: []", "pipeline: {m2_modle: typo}", "pipeline: {run_crawl: 'false'}",
            "pipeline: {m2_pool: other}", "pipeline: {m2_pool: core, m2_pool: all}",
            "pipeline: {dashscope_url: 'https://user:private-value@example.com/'}",
            "pipeline: {dashscope_url: 'http://dashscope.aliyuncs.com/compatible-mode/v1'}",
            "pipeline: {dashscope_url: 'https://example.org/compatible-mode/v1'}",
            "knowledge: {chunk_overlap_chars: 750}", "registry: {directories: []}",
            "secrets: {DASHSCOPE_API_KEY: [private-value}", "secrets: {DASHSCOPE_API_KEY: 123}",
        ):
            with self.subTest(text=text):
                self.path.write_text(text, encoding="utf-8")
                with self.assertRaises(ValueError) as error:
                    Settings.load(self.path)
                self.assertNotIn("private-value", str(error.exception))

    def test_minimal_sources_preserve_identity_and_ownership(self):
        web = [{"url": "https://x.ccnu.edu.cn/", "owner": "学院"},
               {"url": "https://x.ccnu.edu.cn/news/", "name": "学院新闻"}]
        account = {"original_id": "gh_example", "owner": "学院"}
        app = self.load(sources={"web": web, "wechat": [account]})
        self.assertEqual({"web": 2, "wechat": 1}, app.preview()["sources"])
        self.assertNotIn("gh_example", str(app.preview()))
        self.assertEqual("学院", app.pipeline.wechat_sources[0]["name"])
        hosts = classifier.source_host_map(app.pipeline.web_sources, app.pipeline.knowledge)
        self.assertEqual("学院", hosts["x.ccnu.edu.cn"]["official_name"])
        # 改名不触发新账号分配，已有历史编号的账号仍能保留原有文章归属。
        renamed = self.load(sources={"wechat": [dict(account, name="新名")]})
        self.assertEqual(app.pipeline.wechat_sources[0]["account_id"], renamed.pipeline.wechat_sources[0]["account_id"])
        aid = "WXA-0123456789abcdef"
        kept = self.load(sources={"wechat": [dict(account, account_id=aid)]})
        self.assertEqual(aid, kept.pipeline.wechat_sources[0]["account_id"])
        self.assertEqual({"web": 0, "wechat": 0}, self.load(sources={}).preview()["sources"])

    def test_sources_reject_duplicates_missing_ids_and_switches(self):
        web = {"url": "https://x.ccnu.edu.cn/", "owner": "学院"}
        acct = {"original_id": "gh_example", "name": "学院"}
        for sources in (
            {"web": [web, dict(web, url="https://X.ccnu.edu.cn")]}, {"web": [{"name": "官网"}]},
            {"wechat": [{"name": "无编号"}]}, {"wechat": [dict(acct, original_id="wrong")]},
            {"wechat": [acct, dict(acct, name="更名")]}, {"wechat": [dict(acct, enabled=True)]},
            {"wechat": [{"original_id": "gh_x"}]}, {"web": [dict(web, enabled=False)]},
            {"web": None}, {"wechat": {}},
        ):
            with self.subTest(sources=sources), self.assertRaisesRegex(ValueError, "sources"):
                self.load(sources=sources)

    def test_grouped_domains_keep_classification_and_preview(self):
        # 运行时仍按域名直接查表。配置预览应保持按组展示，供维护者与 YAML 逐项核对。
        groups = {"college": ["a.example.org", "b.example.org"], "functional_office": ["office.example.org"]}
        app = self.load(knowledge={"tier_by_group": {"college": 2, "functional_office": 1}, "host_groups": groups})
        self.assertEqual(groups, app.preview()["knowledge"]["host_groups"])
        for group, hosts in groups.items():
            for host in hosts:
                info = classifier.resolve_host_info(host.upper(), "", {}, app.pipeline.knowledge)
                self.assertEqual(group, info["org_group"])
                self.assertEqual(2 if group == "college" else 1, info["authority_tier"])

    def test_invalid_or_duplicate_domains_are_rejected(self):
        for groups, reason in (
            ({"college": ["a.edu", "a.edu"]}, "重复"),
            ({"college": ["a.edu"], "office": ["A.EDU"]}, "重复"),
            ({"college": "a.edu"}, "域名列表"),
            ({"college": ["https://a.edu/"]}, "纯域名"),
            ({"unknown": ["a.edu"]}, "未在 tier_by_group 中定义"),
        ):
            with self.subTest(groups=groups), self.assertRaisesRegex(ValueError, reason):
                self.load(knowledge={"tier_by_group": {"college": 2, "office": 1}, "host_groups": groups})

    def test_pool_boundary_and_chunk_limit(self):
        # 分池按自然年边界，调低验收上限时，长单行、表格和尾段也都必须受限。
        cfg = self.load(knowledge={"tier1_years": 1, "chunk_overlap_chars": 5}, pipeline={"max_chunk_chars": 40}).pipeline
        self.assertEqual(20, self.load(pipeline={"max_chunk_chars": 40}).pipeline.knowledge.chunks(40)["overlap_chars"])
        doc = dict(doc_id="example", url="", host="", source="", title_clean="测试", doc_type="notice",
                   visibility="public", org_group="functional_office", authority_tier=1, published_date="2024-12-31",
                   series_size=1, temporal_type="annual", is_latest_in_series=True)
        classifier.assign_knowledge_pools([doc], "2026-01-01", cfg.knowledge)
        self.assertEqual("news_archive", doc["knowledge_pool"])
        doc["published_date"] = "2025-01-01"
        classifier.assign_knowledge_pools([doc], "2026-01-01", cfg.knowledge)
        self.assertEqual("core", doc["knowledge_pool"])
        for text in ("甲" * 201 + "尾", "|表头|\n|---|\n|" + "甲" * 201 + "|\n|尾|"):
            doc["body_clean"] = text
            chunks = list(chunker.chunk_document(doc, **cfg.knowledge.chunks(cfg.max_chunk_chars)))
            self.assertTrue(all(0 < len(c["text"]) <= 40 for c in chunks))
            self.assertIn("尾", chunks[-1]["text"])
            if text.startswith("|"):
                self.assertIn("表头", chunks[0]["text"])
