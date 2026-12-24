"""批量请求与交付语料的文件边界。所有结果先通过校验，再按原有键写入共享缓存。"""

from __future__ import annotations

import gzip
import json
from collections import Counter, defaultdict
from pathlib import Path

from ccnu_app.config import PipelineConfig
from ccnu_app.storage.cache import SqlCache

from . import chunker
from .bailian import _parse_json_object, chat_payload
from .semantic_rules import build_messages, clone_from_hash_match, enrichment_record


def export_enriched_corpus(
    m1_dir: Path,
    m2_cache: SqlCache,
    out_dir: Path,
    *,
    model: str,
    chunk_settings: dict | None = None,
) -> dict:
    """将缓存中已完成的 M2 精加工字段合并回 M1 全库，导出升级版 documents/chunks 与 topics_catalog。"""
    # 已构建的 M1 是切块参数的依据。续跑时若调低上限，应由验收拒绝过长的切块，避免混用两种切法。
    run_file = m1_dir / "run.json"
    if run_file.is_file():
        chunk_settings = json.loads(run_file.read_text("utf-8")).get("chunk_settings", chunk_settings)
    out_dir.mkdir(parents=True, exist_ok=True)
    docs_out = out_dir / "documents.jsonl.gz"
    chunks_out = out_dir / "chunks.jsonl.gz"

    enriched_docs = 0
    total_docs = 0
    total_chunks = 0
    topic_counter: Counter = Counter()
    audience_counter: Counter = Counter()
    doc_type_refined_counter: Counter = Counter()
    pool_review_counter: Counter = Counter()
    topic_samples: dict[str, list[dict]] = defaultdict(list)

    all_docs: list[dict] = []
    reference_parents = 0
    with gzip.open(m1_dir / "documents.jsonl.gz", "rt", encoding="utf-8") as handle:
        for doc, rec in m2_cache.match_documents(map(json.loads, handle)):
            if not doc.get("retrieval_enabled", True):
                # 保留父页规则摘要和双向关系，模型覆盖率按可检索文档计算。
                reference_parents += 1
                doc.update(doc_type_refined=doc["semantic_type"], audience=[], topic_tags=[], key_facts=[])
                all_docs.append(doc)
                continue
            total_docs += 1
            if rec:
                enriched_docs += 1
                model_used = str(rec.get("model") or model)
                # 旧版离线模型缓存使用带冒号的模型标签，重新导出时保留原有来源标记。
                source_prefix = "ollama" if ":" in model_used else "llm"
                doc["title_normalized"] = rec["title_normalized"]
                doc["summary"] = rec["summary"]
                doc["summary_source"] = f"{source_prefix}:{model_used}"
                doc["doc_type_refined"] = rec["doc_type_refined"]
                doc["audience"] = rec["audience"]
                doc["topic_tags"] = rec["topic_tags"]
                doc["key_facts"] = rec["key_facts"]
                doc["pool_review_suggestion"] = rec.get("pool_review_suggestion", "")
                doc["m2_guardrail_flags"] = rec.get("guardrail_flags", [])
                doc_type_refined_counter[rec["doc_type_refined"]] += 1
                if doc["pool_review_suggestion"]:
                    pool_review_counter[doc["pool_review_suggestion"]] += 1
                for tg in rec["topic_tags"]:
                    topic_counter[tg] += 1
                    if len(topic_samples[tg]) < 5:
                        topic_samples[tg].append({
                            "doc_id": doc["doc_id"],
                            "title": doc["title_normalized"],
                            "source": doc["source"],
                            "published_date": doc["published_date"],
                        })
                for aud in rec["audience"]:
                    audience_counter[aud] += 1
            else:
                doc.setdefault("doc_type_refined", doc["semantic_type"])
                doc.setdefault("audience", [])
                doc.setdefault("topic_tags", [])
                doc.setdefault("key_facts", [])
                doc.setdefault("pool_review_suggestion", "")
                doc.setdefault("m2_guardrail_flags", [])
                doc_type_refined_counter[doc["doc_type_refined"]] += 1
            all_docs.append(doc)

    with docs_out.open("wb") as raw_f, gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0, compresslevel=6) as gz:
        for doc in all_docs:
            gz.write((json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"))

    with chunks_out.open("wb") as raw_f, gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0, compresslevel=6) as gz:
        for doc in all_docs:
            tags_suffix = (" | 主题：" + "、".join(doc["topic_tags"])) if doc.get("topic_tags") else ""
            for ch in chunker.chunk_document(doc, **(chunk_settings or {})):
                if tags_suffix:
                    header, _, body = ch["embed_text"].partition("\n")
                    if header.endswith("]"):
                        ch["embed_text"] = header[:-1] + tags_suffix + "]\n" + body
                ch["topic_tags"] = doc.get("topic_tags", [])
                ch["audience"] = doc.get("audience", [])
                gz.write((json.dumps(ch, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"))
                total_chunks += 1

    cat_dir = out_dir / "kb_catalog"
    cat_dir.mkdir(parents=True, exist_ok=True)
    m1_cat_dir = m1_dir / "kb_catalog"
    for static_name in ("sources_catalog.json", "coverage_gaps.json", "wechat_accounts_catalog.json"):
        src_file = m1_cat_dir / static_name
        if src_file.exists():
            (cat_dir / static_name).write_bytes(src_file.read_bytes())

    topics_catalog = {
        "schema_version": 1,
        "stage": "M2",
        "model": model,
        "enriched_docs": enriched_docs,
        "total_docs": total_docs,
        "reference_parents": reference_parents,
        "audience_counts": dict(audience_counter.most_common()),
        "top_topics": [
            {"topic": tg, "count": cnt, "samples": topic_samples[tg]}
            for tg, cnt in topic_counter.most_common(120)
        ],
    }
    (cat_dir / "topics_catalog.json").write_text(
        json.dumps(topics_catalog, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    m1_manifest_path = m1_cat_dir / "kb_manifest.json"
    if m1_manifest_path.exists():
        manifest = json.loads(m1_manifest_path.read_text(encoding="utf-8"))
        manifest["stage"] = "M2"
        manifest["description"] = (
            "华中师范大学 Agentic 知识库数据层（M2：全库语义规范化标题/简介/受众/主题词/关键事实 + 四池分层 + 附件双向关联 + 版本链 + 上下文切块）。"
        )
        manifest["m2_enrichment"] = {
            "model": model,
            "enriched_docs": enriched_docs,
            "total_docs": total_docs,
            "reference_parents": reference_parents,
            "coverage_pct": round(100.0 * enriched_docs / total_docs, 3) if total_docs else 0.0,
            "unique_topics": len(topic_counter),
            "audience_counts": dict(audience_counter.most_common()),
            "doc_type_refined_counts": dict(doc_type_refined_counter.most_common()),
            "pool_review_suggestions": dict(pool_review_counter.most_common()),
        }
        for tool_spec in manifest.get("recommended_agent_tools", []):
            if tool_spec.get("tool") == "get_kb_map":
                sfiles = list(tool_spec.get("source_files", []))
                if "kb_catalog/topics_catalog.json" not in sfiles:
                    sfiles.append("kb_catalog/topics_catalog.json")
                tool_spec["source_files"] = sfiles
        (cat_dir / "kb_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    return {
        "total_docs": total_docs + reference_parents,
        "reference_parents": reference_parents,
        "enriched_docs": enriched_docs,
        "total_chunks": total_chunks,
        "unique_topics": len(topic_counter),
    }


def export_batch_jsonl(
    docs: list[dict],
    m2_cache: SqlCache,
    batch_dir: Path,
    *,
    model: str = PipelineConfig.m2_model,
    max_body_chars: int = PipelineConfig.m2_max_body_chars,
    max_lines_per_file: int = PipelineConfig.m2_batch_max_lines,
    max_tokens: int = PipelineConfig.m2_max_tokens,
) -> dict:
    """导出兼容阿里云百炼 Batch API（5折离线推理）的分片 JSONL 文件，自动跳过缓存并按 content_hash 去重。"""
    cache_by_key, cache_by_hash = m2_cache.indexes()
    batch_dir.mkdir(parents=True, exist_ok=True)

    seen_doc_ids: set[str] = set()
    seen_hashes: set[str] = set()
    to_export: list[dict] = []
    skipped_cached = 0
    skipped_dup_hash = 0

    for doc in docs:
        # 独立 Batch 入口也可能收到全部 M1 文档，在提交前统一跳过溯源父页。
        if not doc.get("retrieval_enabled", True):
            continue
        did = doc["doc_id"]
        chash = doc["content_hash"]
        if did in seen_doc_ids:
            continue
        seen_doc_ids.add(did)
        if (did, chash) in cache_by_key or chash in cache_by_hash:
            skipped_cached += 1
            continue
        if chash in seen_hashes:
            skipped_dup_hash += 1
            continue
        seen_hashes.add(chash)
        to_export.append(doc)

    files_written: list[str] = []
    shard_size = max(1, int(max_lines_per_file))
    for part_idx, start in enumerate(range(0, len(to_export), shard_size), 1):
        chunk = to_export[start : start + shard_size]
        part_path = batch_dir / f"batch_part_{part_idx:03d}.jsonl"
        with part_path.open("w", encoding="utf-8", newline="\n") as out_f:
            for doc in chunk:
                messages = build_messages(doc, max_body_chars=max_body_chars)
                row = {
                    "custom_id": f"{doc['doc_id']}|{doc['content_hash']}",
                    "method": "POST",
                    "url": "/v1/chat/completions",
                    "body": chat_payload(model, messages, max_tokens),
                }
                out_f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        files_written.append(part_path.name)

    manifest = {
        "model": model,
        "max_body_chars": max_body_chars,
        "max_lines_per_file": shard_size,
        "input_docs": len(seen_doc_ids),
        "skipped_already_cached": skipped_cached,
        "skipped_duplicate_content_hash": skipped_dup_hash,
        "exported_unique_requests": len(to_export),
        "files": files_written,
    }
    (batch_dir / "batch_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return manifest


def import_batch_results(
    docs: list[dict],
    m2_cache: SqlCache,
    result_files: list[Path],
    *,
    default_model: str = PipelineConfig.m2_model,
) -> dict:
    """导入阿里云百炼 Batch 返回的结果 JSONL，过防幻觉护栏并自动克隆到同 content_hash 副本。"""
    cache_by_key, _ = m2_cache.indexes()

    docs_by_id: dict[str, dict] = {}
    docs_by_hash: dict[str, list[dict]] = defaultdict(list)
    for d in docs:
        if d["doc_id"] not in docs_by_id:
            docs_by_id[d["doc_id"]] = d
            docs_by_hash[d["content_hash"]].append(d)

    imported_fresh = 0
    cloned_dups = 0
    skipped_cached = 0
    errors = 0
    guardrail_counts: Counter = Counter()
    total_prompt_tokens = 0
    total_completion_tokens = 0

    with m2_cache.writer() as writer:
        for rf in result_files:
            with rf.open(encoding="utf-8") as handle:
                for line in handle:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        item = json.loads(s)
                        cid = str(item.get("custom_id") or "")
                        did, _, chash = cid.partition("|")
                        doc = docs_by_id.get(did)
                        if doc is None or (chash and doc["content_hash"] != chash):
                            errors += 1
                            continue
                        if (did, doc["content_hash"]) in cache_by_key:
                            skipped_cached += 1
                            continue
                        if item.get("error"):
                            errors += 1
                            continue
                        body = (item.get("response") or {}).get("body") or {}
                        content = body["choices"][0]["message"]["content"]
                        raw_out = _parse_json_object(content)
                        usage = body.get("usage") or {}
                        p_tok = int(usage.get("prompt_tokens") or 0)
                        c_tok = int(usage.get("completion_tokens") or 0)
                        total_prompt_tokens += p_tok
                        total_completion_tokens += c_tok
                        model_used = body.get("model") or default_model
                        metrics = {"elapsed_s": 0.0, "prompt_eval_count": p_tok, "eval_count": c_tok}
                        rec = enrichment_record(doc, raw_out, model_used, metrics)
                        writer.write(rec)
                        cache_by_key.add((doc["doc_id"], doc["content_hash"]))
                        imported_fresh += 1
                        guardrail_counts.update(rec["guardrail_flags"])

                        # 自动回填所有同 content_hash 副本
                        for dup_doc in docs_by_hash.get(doc["content_hash"], []):
                            if (dup_doc["doc_id"], dup_doc["content_hash"]) in cache_by_key:
                                continue
                            cloned = clone_from_hash_match(dup_doc, rec)
                            writer.write(cloned)
                            cache_by_key.add((dup_doc["doc_id"], dup_doc["content_hash"]))
                            cloned_dups += 1
                    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                        # 单条响应格式异常可跳过。数据库故障必须向上抛出，不能将未提交的批次报为成功。
                        errors += 1
        writer.flush()

    return {
        "result_files": [str(p) for p in result_files],
        "imported_fresh": imported_fresh,
        "cloned_dups": cloned_dups,
        "skipped_cached": skipped_cached,
        "errors": errors,
        "total_prompt_tokens": total_prompt_tokens,
        "total_completion_tokens": total_completion_tokens,
        "guardrail_counts": dict(guardrail_counts.most_common()),
    }
