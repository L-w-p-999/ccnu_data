"""M2 阶段。根据缓存缺口调度实时或批量加工，并复用已提交的批次。"""

from __future__ import annotations

import gzip
import json
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from ccnu_app.config import PipelineConfig
from ccnu_app.storage.cache import SqlCache

from . import bailian, enrichment_io
from .semantic_rules import build_messages, clone_from_hash_match, enrichment_record


def load_pool_docs(m1_dir: Path, pool: str) -> tuple[list[dict], int]:
    """提取指定知识池的可检索文档，同时统计核心池总数，供抽样报告和批量构建共用。"""
    target, total_core = [], 0
    with gzip.open(m1_dir / "documents.jsonl.gz", "rt", encoding="utf-8") as handle:
        for line in handle:
            doc = json.loads(line)
            # 关联父页仍随主表导出，但不进入抽样、语义加工或模型计费的分母。
            if not doc.get("retrieval_enabled", True):
                continue
            kind = doc["knowledge_pool"]
            total_core += int(kind == "core")
            if pool == "all" or (pool == "non_publicity" and kind != "publicity") or kind == pool:
                target.append(doc)
    return target, total_core


def _count_pending_unique(docs: list[dict], m2_cache: SqlCache) -> tuple[int, int, int]:
    """返回 (精确缓存命中数, 同 content_hash 可直接复用数, 真正待推理唯一正文数)。"""
    by_key, by_hash = m2_cache.indexes()
    exact_hits = 0
    hash_hits = 0
    pending_hashes: set[str] = set()
    seen_ids: set[str] = set()
    for d in docs:
        did = d["doc_id"]
        if did in seen_ids:
            continue
        seen_ids.add(did)
        ch = d["content_hash"]
        if (did, ch) in by_key:
            exact_hits += 1
        elif ch in by_hash:
            hash_hits += 1
        else:
            pending_hashes.add(ch)
    return exact_hits, hash_hits, len(pending_hashes)


def _materialize_hash_clones(docs: list[dict], m2_cache: SqlCache) -> int:
    """仅为已有正文、尚无当前文档记录的条目补写结果，避免重新调用模型。"""
    by_key, by_hash = m2_cache.indexes()
    missing = (doc for doc in docs if doc["content_hash"] in by_hash
               and (doc["doc_id"], doc["content_hash"]) not in by_key)
    cloned = 0
    with m2_cache.writer() as writer:
        for doc, source in m2_cache.match_documents(missing, allow_hash=True):
            key = doc["doc_id"], doc["content_hash"]
            if key in by_key or source is None or source["doc_id"] == doc["doc_id"]:
                continue
            writer.write(clone_from_hash_match(doc, source))
            by_key.add(key)
            cloned += 1
    return cloned


def run_m2_stage(
    cfg: PipelineConfig, m1_dir: Path, m2_work_dir: Path, delivery_dir: Path, m2_cache: SqlCache,
) -> dict:
    """执行增量 M2 精加工：查询已有缓存 -> 智能路由(跳过/实时/百炼Batch) -> 超时单条自动补跑 -> 导出自包含交付包。"""
    m2_work_dir.mkdir(parents=True, exist_ok=True)
    docs, _ = load_pool_docs(m1_dir, cfg.m2_pool)

    # 先把同正文的新增文档关联到已完成的加工结果，避免重复调用模型。
    pre_cloned = _materialize_hash_clones(docs, m2_cache)
    exact_hits, _, pending_unique = _count_pending_unique(docs, m2_cache)
    print(
        f"[Pipeline:M2] 目标池 `{cfg.m2_pool}` 共 {len(docs):,} 篇 | 缓存命中 {exact_hits:,} | "
        f"预克隆同正文 {pre_cloned:,} | 待推理唯一正文 {pending_unique:,}",
        flush=True,
    )

    backend = cfg.m2_backend
    effective_backend = backend
    # 回填中断后，待处理数可能已降到实时阈值以下，仍应优先消费已付费的批任务。
    batch_dir = m2_work_dir / "bailian_batch"
    if backend == "auto" and pending_unique and (batch_dir / "batch_jobs.json").exists():
        effective_backend = "bailian-batch"
    elif backend == "auto":
        if pending_unique == 0:
            effective_backend = "cached"
        elif pending_unique <= cfg.m2_batch_threshold:
            effective_backend = "dashscope"
        else:
            effective_backend = "bailian-batch"

    m2_detail: dict = {
        "requested_backend": backend,
        "effective_backend": effective_backend,
        "model": cfg.m2_model,
        "pre_cloned": pre_cloned,
        "pending_unique_initial": pending_unique,
    }

    if pending_unique > 0 and effective_backend != "skip":
        rt_client = None
        if effective_backend == "bailian-batch":
            client = bailian.BailianBatchClient(cfg)
            # 续跑时沿用原清单及分片，避免因部分缓存命中而重新编号、错用旧结果。
            if not (batch_dir / "batch_manifest.json").exists():
                if (batch_dir / "batch_jobs.json").exists():
                    raise RuntimeError("已提交的 Batch 缺少原分片清单，不能安全恢复")
                prep = enrichment_io.export_batch_jsonl(
                    docs,
                    m2_cache,
                    batch_dir,
                    model=cfg.m2_model,
                    max_body_chars=cfg.m2_max_body_chars,
                    max_lines_per_file=cfg.m2_batch_max_lines,
                    max_tokens=cfg.m2_max_tokens,
                )
                m2_detail["batch_prepare"] = prep
            # 任务表每成功一片就落盘。逐片检查 batch_id，补交上次中断后遗漏的分片。
            m2_detail["batch_submit"] = bailian.submit_batch_directory(
                client, batch_dir, description_prefix=f"ccnu-{cfg.m2_pool}-{cfg.m2_model}"
            )
            downloaded = bailian.wait_and_download_results(
                client,
                batch_dir,
                poll_interval_s=cfg.m2_batch_poll_seconds,
                timeout_seconds=cfg.m2_batch_timeout_seconds,
                wait=True,
            )
            imp = enrichment_io.import_batch_results(docs, m2_cache, downloaded, default_model=cfg.m2_model)
            m2_detail["batch_import"] = imp

        elif effective_backend == "dashscope":
            rt_client = bailian.BailianChatClient(cfg)
            _, m2_detail["realtime_stats"] = run_enrichment(
                docs, m2_cache, rt_client, workers=cfg.m2_realtime_workers, max_body_chars=cfg.m2_max_body_chars,
            )
        else:
            raise ValueError(f"不支持的 m2_backend：{effective_backend}")

        # 两种模式共用一次低并发补跑。保留原有实时请求上限，批量回填后按配置决定是否启用补跑。
        batch = effective_backend == "bailian-batch"
        retry_limit = cfg.m2_auto_retry_limit if batch else min(50, cfg.m2_auto_retry_limit)
        _, _, remaining = _count_pending_unique(docs, m2_cache)
        if 0 < remaining <= retry_limit:
            retry_workers = cfg.m2_auto_retry_workers if batch else min(3, cfg.m2_auto_retry_workers)
            print(f"[Pipeline:M2] 低并发补跑剩余 {remaining} 条，使用 {retry_workers} 个线程。", flush=True)
            if rt_client is None:
                rt_client = bailian.BailianChatClient(cfg)
            _, m2_detail["auto_retry_stats"] = run_enrichment(
                docs, m2_cache, rt_client, workers=retry_workers, max_body_chars=cfg.m2_max_body_chars,
                progress_every=10,
            )
            _, _, remaining = _count_pending_unique(docs, m2_cache)

        # 批量任务已结算，保留本次返回数据。续跑时只给没有加工结果的正文重新生成分片。
        if batch and remaining:
            batch_dir.rename(m2_work_dir / f"batch_incomplete_{time.time_ns()}")
            raise RuntimeError(f"Batch 尚有 {remaining} 篇未完成，已保留结果，使用 --resume 补跑")

    print(f"[Pipeline:M2] 正在导出自包含交付包至 {delivery_dir} ...", flush=True)
    export_stats = enrichment_io.export_enriched_corpus(m1_dir, m2_cache, delivery_dir, model=cfg.m2_model,
                                                   chunk_settings=cfg.knowledge.chunks(cfg.max_chunk_chars))
    m2_detail["export_stats"] = export_stats
    return m2_detail


def run_enrichment(
    docs: list[dict],
    m2_cache: SqlCache,
    client,
    *,
    workers: int = 1,
    max_body_chars: int = 2100,
    progress_every: int = 25,
) -> tuple[list[dict], dict]:
    """执行百炼语义加工（支持多线程并发、断点续传、同正文复用与实时写入 MySQL）。"""
    worker_count = max(1, int(workers))

    results_by_idx: dict[int, dict] = {}
    pending_by_hash: dict[str, list[tuple[int, dict]]] = defaultdict(list)
    cached_hits = 0
    dedup_reused = 0
    fresh_runs = 0
    errors = 0
    guardrail_counts: Counter = Counter()
    reclass_counts: Counter = Counter()
    latencies: list[float] = []
    total_eval_tokens = 0
    seen_input_doc_ids: set[str] = set()
    unique_docs: list[dict] = []

    # 入口按 doc_id 去重；仅供溯源的父页保留规则数据，无需调用模型。
    for doc in docs:
        if not doc.get("retrieval_enabled", True) or doc["doc_id"] in seen_input_doc_ids:
            continue
        seen_input_doc_ids.add(doc["doc_id"])
        unique_docs.append(doc)

    # 优先匹配文档编号和正文摘要，只有正文相同时才复制结果并按新文档编号写入 MySQL。
    reused_from_prior_hash: list[tuple[int, dict, dict]] = []
    for idx, (doc, rec) in enumerate(m2_cache.match_documents(unique_docs, allow_hash=True)):
        if rec is not None and rec["doc_id"] == doc["doc_id"]:
            results_by_idx[idx] = rec
            cached_hits += 1
        elif rec is not None:
            reused_from_prior_hash.append((idx, doc, rec))
        else:
            pending_by_hash[doc["content_hash"]].append((idx, doc))

    pending_groups: list[list[tuple[int, dict]]] = list(pending_by_hash.values())
    wall_start = time.perf_counter()
    done_total = cached_hits

    def process_one(doc: dict) -> dict:
        try:
            raw_out, metrics = client.chat_json(build_messages(doc, max_body_chars=max_body_chars))
            return enrichment_record(doc, raw_out, client.model, metrics)
        except Exception as exc:
            return {
                "doc_id": doc["doc_id"],
                "url": doc["url"],
                "content_hash": doc["content_hash"],
                "model": client.model,
                "error": str(exc),
            }

    total_target = len(unique_docs)
    total_unique_infer = len(pending_groups)

    with m2_cache.writer() as writer:
        for idx, doc, src_rec in reused_from_prior_hash:
            cloned = clone_from_hash_match(doc, src_rec)
            results_by_idx[idx] = cloned
            dedup_reused += 1
            done_total += 1
            writer.write(cloned)
        if reused_from_prior_hash:
            writer.flush()

        def record_group_done(group: list[tuple[int, dict]], rep_rec: dict) -> None:
            nonlocal fresh_runs, dedup_reused, errors, total_eval_tokens, done_total
            # 子线程只执行模型调用，收集结果、统计与写库在当前线程内串行完成。
            done_total += len(group)
            if rep_rec.get("error"):
                for idx, doc in group:
                    results_by_idx[idx] = {**rep_rec, "doc_id": doc["doc_id"], "url": doc["url"]}
                errors += len(group)
            else:
                fresh_runs += 1
                latencies.append(rep_rec["metrics"]["elapsed_s"])
                total_eval_tokens += rep_rec["metrics"]["eval_count"]
                # 同一个正文只推理一次。每篇副本单独恢复自己的来源信息，并保持原始输入顺序。
                for position, (idx, doc) in enumerate(group):
                    record = clone_from_hash_match(doc, rep_rec) if position else rep_rec
                    results_by_idx[idx] = record
                    writer.write(record)
                dedup_reused += len(group) - 1
                writer.flush()

            if progress_every and (fresh_runs % progress_every == 0 or fresh_runs == total_unique_infer):
                eff_s = (time.perf_counter() - wall_start) / max(fresh_runs, 1)
                rem_s = eff_s * max(total_unique_infer - fresh_runs, 0)
                print(
                    f"[M2] 进度 {done_total}/{total_target}（唯一推理 {fresh_runs}/{total_unique_infer} | "
                    f"去重复用 {dedup_reused} | 断点缓存 {cached_hits} | 失败 {errors} | "
                    f"吞吐 {eff_s:.2f}s/篇 | 预计剩余 {rem_s/60:.1f} 分钟）",
                    flush=True,
                )

        if worker_count == 1 or len(pending_groups) <= 1:
            for group in pending_groups:
                record_group_done(group, process_one(group[0][1]))
        else:
            # 百炼由服务端管理模型实例，待处理的唯一正文按配置并发提交。
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                fut_map = {pool.submit(process_one, grp[0][1]): grp for grp in pending_groups}
                for fut in as_completed(fut_map):
                    record_group_done(fut_map[fut], fut.result())

    wall_total = round(time.perf_counter() - wall_start, 3)
    results = [results_by_idx[i] for i in range(total_target)]
    # 从最终有序结果统一统计，缓存命中、同文副本和新推理使用同一口径。
    for record in results:
        guardrail_counts.update(record.get("guardrail_flags", ()))
        if record.get("pool_review_suggestion"):
            reclass_counts[record["pool_review_suggestion"]] += 1
    avg_latency = round(sum(latencies) / len(latencies), 3) if latencies else 0.0
    p50_latency = round(sorted(latencies)[len(latencies) // 2], 3) if latencies else 0.0
    effective_s_per_doc = round(wall_total / fresh_runs, 3) if fresh_runs else 0.0
    stats = {
        "requested": total_target,
        "succeeded": total_target - errors,
        "fresh_runs": fresh_runs,
        "dedup_reused": dedup_reused,
        "cached_hits": cached_hits,
        "errors": errors,
        "model": client.model,
        "workers": worker_count,
        "wall_seconds": wall_total,
        "effective_s_per_doc": effective_s_per_doc,
        "avg_latency_s": avg_latency,
        "p50_latency_s": p50_latency,
        "total_eval_tokens": total_eval_tokens,
        "guardrail_counts": dict(guardrail_counts.most_common()),
        "pool_review_suggestions": dict(reclass_counts.most_common()),
    }
    return results, stats
