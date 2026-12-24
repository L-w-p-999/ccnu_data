"""验证 M2 语义精加工模块：长文摘录、防幻觉护栏、分层抽样、断点续跑与回写导出。"""

import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mysql_case import PASSWORD, URL, mysql

from ccnu_app.commands import run_command
from ccnu_app.config import Settings
from ccnu_app.processing import bailian, enrichment_io, semantic_rules, semantic_stage
from ccnu_app.storage.cache import SqlCache


class _HistoricalModel:
    """模拟历史模型缓存，确保旧来源标记可继续导出和验收。"""
    model = "qwen2.5:7b-fake"

    def __init__(self, responses: dict[str, dict]):
        self.responses = responses
        self.calls = 0

    def chat_json(self, messages, *, retries=2):
        self.calls += 1
        user_txt = messages[1]["content"]
        for key, val in self.responses.items():
            if key in user_txt:
                return val, {"elapsed_s": 0.5, "prompt_eval_count": 100, "eval_count": 80}
        return {
            "title_normalized": "默认规范标题测试",
            "summary": "这是测试模型返回的一段规范简介，覆盖主体对象与主要规定内容，供检索使用。",
            "doc_type_refined": "notice",
            "audience": ["全校通用"],
            "topic_tags": ["测试主题", "校园服务"],
            "key_facts": [],
        }, {"elapsed_s": 0.5, "prompt_eval_count": 100, "eval_count": 80}


def _sample_doc(doc_id, title, body, *, doc_type="policy", pool="core", published="2025-09-01", source="党委学生工作部", tier=1):
    return {
        "doc_id": doc_id,
        "url": f"https://xgb.ccnu.edu.cn/info/1000/{doc_id}.htm",
        "host": "xgb.ccnu.edu.cn",
        "source": source,
        "org_group": "functional_office",
        "authority_tier": tier,
        "title_raw": title,
        "title_clean": title,
        "title_normalized": title,
        "published_date": published,
        "doc_type": doc_type,
        "semantic_type": doc_type,
        "temporal_type": "evergreen" if doc_type == "policy" else "annual",
        "knowledge_pool": pool,
        "is_latest_in_series": True,
        "visibility": "public",
        "body_clean": body,
        "summary": f"[{source}] 规则基线摘要",
        "summary_source": "rule",
        "parent_doc_id": "",
        "parent_title": "",
        "attachments": [],
        "content_hash": f"hash-{doc_id}",
    }


class M2EnrichmentTests(unittest.TestCase):
    def test_guardrails_block_hallucinated_year_phone_and_strip_robotic_prefix(self):
        doc = _sample_doc(
            "DOC-1",
            "华中师范大学本科学生学籍管理细则",
            "第一章 总则 第一条 学生因病可申请休学。咨询电话：027-67861111。",
            published="2022-06-16",
        )
        raw_out = {
            "title_normalized": "华中师范大学2026年本科学生学籍管理细则",  # 2026 为幻觉年份
            "summary": "本文主要介绍了华中师范大学本科生学籍管理细则，明确学生因病可以申请休学并保留学籍，具体咨询请致电027-67861111。",
            "doc_type_refined": "policy",
            "audience": ["本科生", "非法受众"],
            "topic_tags": ["学籍管理", "休学复学", "学籍管理"],
            "key_facts": ["咨询电话：027-67861111", "虚假热线：027-67869999"],
        }
        cleaned, flags = semantic_rules.validate_enrichment(doc, raw_out)
        # 幻觉年份被拦截并回退到 title_clean
        self.assertEqual("华中师范大学本科学生学籍管理细则", cleaned["title_normalized"])
        self.assertIn("TITLE_FALLBACK_HALLUCINATED_YEAR", flags)
        # 套话前缀被剥离
        self.assertFalse(cleaned["summary"].startswith("本文主要介绍了"))
        # 合法受众保留，非法过滤；虚假电话事实被剔除
        self.assertEqual(["本科生"], cleaned["audience"])
        self.assertEqual(["学籍管理", "休学复学"], cleaned["topic_tags"])
        self.assertEqual(["咨询电话：027-67861111"], cleaned["key_facts"])
        self.assertIn("DROPPED_HALLUCINATED_PHONE_FACT", flags)

    def test_long_doc_excerpt_includes_toc_and_tail(self):
        long_body = (
            "第一章 总则\n" + ("这是总则部分的内容说明。" * 80) + "\n"
            "第四章 休学与复学\n" + ("这是休学部分的内容说明。" * 80) + "\n"
            "联系人：张老师 电话：027-67865555"
        )
        doc = _sample_doc("DOC-LONG", "学籍细则", long_body)
        excerpt = semantic_rules.build_doc_excerpt(doc, max_body_chars=1800)
        self.assertIn("第四章 休学与复学", excerpt)
        self.assertIn("027-67865555", excerpt)

    def test_resumable_cache_and_export_enriched_corpus(self):
        doc_a = _sample_doc("DOC-A", "校园网使用指南", "校园网使用统一身份认证登录，故障联系027-67865326。", doc_type="guide")
        # 模拟另一条不同 doc_id 但 content_hash 完全相同的重复附件副本（应复用推理结果，不重复调用模型）
        doc_a_dup = dict(doc_a)
        doc_a_dup["doc_id"] = "DOC-A-DUP"
        doc_a_dup["url"] = "https://xgb.ccnu.edu.cn/info/1000/DOC-A-DUP.htm"
        docs = [
            doc_a,
            doc_a_dup,
            _sample_doc("DOC-B", "某院召开交流会通知", "近日某学院召开交流总结会，圆满结束。", doc_type="notice"),
        ]
        client = _HistoricalModel({
            "校园网使用指南": {
                "title_normalized": "华中师范大学校园网统一身份认证使用与故障报修指南",
                "summary": "说明校园网登录方式与报修渠道，师生使用统一身份认证账号即可登录校园网，遇到网络故障可拨打信息办服务电话027-67865326报修。",
                "doc_type_refined": "guide",
                "audience": ["全校通用"],
                "topic_tags": ["校园网", "统一身份认证", "网络报修"],
                "key_facts": ["网络故障报修电话：027-67865326"],
            },
            "某院召开交流会通知": {
                "title_normalized": "某学院交流总结会报道",
                "summary": "报道某学院近期召开交流总结会并圆满结束的活动新闻动态，无具体办事或申报规则要求。",
                "doc_type_refined": "news",
                "audience": ["院系单位"],
                "topic_tags": ["学院动态", "会议新闻"],
                "key_facts": [],
            },
        })
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m1_dir = root / "m1"
            (m1_dir / "kb_catalog").mkdir(parents=True)
            (m1_dir / "kb_catalog/kb_manifest.json").write_text(
                json.dumps({"stage": "M1", "recommended_agent_tools": [{"tool": "get_kb_map", "source_files": ["kb_catalog/kb_manifest.json"]}]}),
                encoding="utf-8",
            )
            (m1_dir / "kb_catalog/sources_catalog.json").write_text('{"sources": []}\n', encoding="utf-8")
            (m1_dir / "kb_catalog/coverage_gaps.json").write_text('{"gaps": []}\n', encoding="utf-8")
            with gzip.open(m1_dir / "documents.jsonl.gz", "wt", encoding="utf-8") as f:
                for d in docs:
                    f.write(json.dumps(d, ensure_ascii=False) + "\n")

            m2_cache = SqlCache(mysql(self), "m2", 2)
            res1, st1 = semantic_stage.run_enrichment(docs, m2_cache, client, workers=2, progress_every=0)
            # 3 篇文档中 2 篇 content_hash 相同，模型只被调用 2 次！
            self.assertEqual(2, client.calls)
            self.assertEqual(2, st1["fresh_runs"])
            self.assertEqual(1, st1["dedup_reused"])
            self.assertEqual(2, st1["workers"])
            self.assertEqual("DOC-A", res1[1]["reused_from_doc_id"])
            self.assertEqual(res1[0]["summary"], res1[1]["summary"])
            self.assertEqual("suggest_move_to_news_archive", res1[2]["pool_review_suggestion"])

            # 二次运行完全命中断点续跑缓存（不再调用模型）
            res2, st2 = semantic_stage.run_enrichment(docs, m2_cache, client, progress_every=0)
            self.assertEqual(2, client.calls)
            self.assertEqual(3, st2["cached_hits"])
            self.assertEqual(res1[0]["summary"], res2[0]["summary"])

            # 合并导出升级版 documents/chunks 与完整 kb_catalog
            exp_dir = root / "m2" / "enriched_kb"
            exp_stats = enrichment_io.export_enriched_corpus(m1_dir, m2_cache, exp_dir, model=client.model)
            self.assertEqual(3, exp_stats["enriched_docs"])
            with gzip.open(exp_dir / "documents.jsonl.gz", "rt", encoding="utf-8") as f:
                exported_docs = [json.loads(line) for line in f]
            self.assertEqual("ollama:qwen2.5:7b-fake", exported_docs[0]["summary_source"])
            with gzip.open(exp_dir / "chunks.jsonl.gz", "rt", encoding="utf-8") as f:
                chunks = [json.loads(line) for line in f]
            self.assertTrue(any("主题：校园网、统一身份认证、网络报修" in c["embed_text"] for c in chunks))
            tcat = json.loads((exp_dir / "kb_catalog/topics_catalog.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(tcat["top_topics"]), 2)
            m2_manifest = json.loads((exp_dir / "kb_catalog/kb_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("M2", m2_manifest["stage"])
            self.assertEqual(100.0, m2_manifest["m2_enrichment"]["coverage_pct"])
            self.assertIn("kb_catalog/topics_catalog.json", m2_manifest["recommended_agent_tools"][0]["source_files"])
            self.assertTrue((exp_dir / "kb_catalog/sources_catalog.json").exists())
            self.assertTrue((exp_dir / "kb_catalog/coverage_gaps.json").exists())

    def test_admin_m2_and_batch_share_database_across_output_directories(self):
        # 两次命令各自建立连接，在不同目录执行。第二次必须直接命中，不能再生成付费请求。
        engine = mysql(self)
        settings = Settings(database=URL, mysql_password=PASSWORD)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = _sample_doc("D1", "开学安排", "学生在开学前到校办理报到手续。")
            with gzip.open(root / "documents.jsonl.gz", "wt", encoding="utf-8") as out:
                out.write(json.dumps(doc) + "\n")
            args = ["--m1-dir", str(root), "--pool", "all", "--out"]
            client = _HistoricalModel({})
            with patch("ccnu_app.processing.bailian.BailianChatClient", return_value=client):
                self.assertEqual(0, run_command("m2", [*args, str(root / "pilot")], settings))
            self.assertEqual(1, client.calls)
            self.assertEqual(1, SqlCache(engine, "m2", 10).count())
            self.assertEqual(0, run_command("batch", ["prepare", *args, str(root / "batch")], settings))
            manifest = json.loads((root / "batch/bailian_batch/batch_manifest.json").read_text("utf-8"))
            self.assertEqual(1, manifest["skipped_already_cached"])
            self.assertEqual(0, manifest["exported_unique_requests"])
            self.assertFalse(list(root.rglob("enrichments.jsonl")))

    def test_bailian_batch_export_sharding_dedup_and_import_cloning(self):
        doc1 = _sample_doc("DOC-1", "校园网使用指南", "校园网使用统一身份认证登录，电话027-67865326。", doc_type="guide")
        doc1_dup = dict(doc1)
        doc1_dup["doc_id"] = "DOC-1-DUP"
        doc1_dup["url"] = "https://xgb.ccnu.edu.cn/info/1000/DOC-1-DUP.htm"
        doc2 = _sample_doc("DOC-2", "宿舍报修流程", "学生宿舍报修可通过后勤微平台在线提交。", doc_type="guide")
        docs = [doc1, doc1_dup, doc2]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m2_cache = SqlCache(mysql(self), "m2", 2)
            batch_dir = root / "batch_in"
            # 每分片限 1 行，验证自动分片与同 content_hash 去重（3 篇应只导出 2 条唯一请求、2 个分片）
            manifest = enrichment_io.export_batch_jsonl(
                docs, m2_cache, batch_dir, model="qwen-turbo", max_lines_per_file=1
            )
            self.assertEqual(2, manifest["exported_unique_requests"])
            self.assertEqual(1, manifest["skipped_duplicate_content_hash"])
            self.assertEqual(["batch_part_001.jsonl", "batch_part_002.jsonl"], manifest["files"])

            # 模拟百炼 Batch 返回结果文件（带 Markdown 代码块围栏，验证容错解析 + 自动克隆到 DOC-1-DUP）
            res_file = root / "batch_out.jsonl"
            out_lines = [
                {
                    "custom_id": f"DOC-1|{doc1['content_hash']}",
                    "response": {
                        "status_code": 200,
                        "body": {
                            "model": "qwen-turbo",
                            "usage": {"prompt_tokens": 500, "completion_tokens": 100},
                            "choices": [{
                                "message": {
                                    "content": '```json\n{"title_normalized":"华中师范大学校园网使用指南","summary":"说明校园网统一身份认证登录与报修方式，故障可致电027-67865326咨询。","doc_type_refined":"guide","audience":["全校通用"],"topic_tags":["校园网","报修"],"key_facts":["报修电话：027-67865326"]}\n```'
                                }
                            }],
                        },
                    },
                },
                {
                    "custom_id": f"DOC-2|{doc2['content_hash']}",
                    "response": {
                        "status_code": 200,
                        "body": {
                            "model": "qwen-turbo",
                            "usage": {"prompt_tokens": 450, "completion_tokens": 90},
                            "choices": [{
                                "message": {
                                    "content": '{"title_normalized":"华中师范大学学生宿舍报修流程","summary":"说明学生宿舍水电及设施报修流程，可通过后勤微平台在线提交申请。","doc_type_refined":"guide","audience":["本科生","研究生"],"topic_tags":["宿舍报修","后勤服务"],"key_facts":["通过后勤微平台在线提交"]}'
                                }
                            }],
                        },
                    },
                },
            ]
            res_file.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in out_lines) + "\n", encoding="utf-8")

            imp = enrichment_io.import_batch_results(docs, m2_cache, [res_file], default_model="qwen-turbo")
            self.assertEqual(2, imp["imported_fresh"])
            self.assertEqual(1, imp["cloned_dups"])
            self.assertEqual(0, imp["errors"])
            by_key, _ = m2_cache.indexes()
            self.assertEqual(3, len(by_key))
            _, cloned = next(m2_cache.match_documents([doc1_dup]))
            self.assertEqual("DOC-1", cloned["reused_from_doc_id"])

            # 验证百炼 Batch JSONL 中自动附带 enable_thinking=False 且包含 multipart 构造
            first_row = json.loads((batch_dir / "batch_part_001.jsonl").read_text(encoding="utf-8").splitlines()[0])
            self.assertFalse(first_row["body"]["enable_thinking"])
            mp_bytes, ctype = bailian._build_multipart_file_upload(batch_dir / "batch_part_001.jsonl")
            self.assertIn("multipart/form-data; boundary=", ctype)
            self.assertIn(b'name="purpose"', mp_bytes)
            self.assertIn(b"batch_part_001.jsonl", mp_bytes)


if __name__ == "__main__":
    unittest.main()
