"""语义加工与批次管理。由应用的 admin 子命令调用。"""

from __future__ import annotations

import argparse
import json
import random
from collections import defaultdict
from pathlib import Path

from ccnu_app.config import M2_POOLS, PipelineConfig, Settings
from ccnu_app.processing import bailian, enrichment_io
from ccnu_app.processing.semantic_stage import load_pool_docs, run_enrichment
from ccnu_app.storage.cache import SqlCache


def _add_model_args(parser: argparse.ArgumentParser, cfg: PipelineConfig) -> None:
    """实时和批处理共用一套百炼参数，确保同一批文档使用一致的抽样和正文长度。"""
    parser.add_argument("--m1-dir", type=Path, required=True, help="M1 数据层目录（含 documents.jsonl.gz）")
    parser.add_argument("--out", type=Path, required=True, help="M2 报告、批处理分片和导出目录，断点缓存写入 MySQL")
    parser.add_argument("--model", default=cfg.m2_model, help="本次使用的百炼语义模型")
    parser.add_argument("--pool", default=cfg.m2_pool, choices=M2_POOLS, help="目标数据池")
    parser.add_argument("--limit", type=int, default=0, help="抽样篇数（0 表示全量）")
    parser.add_argument("--seed", type=int, default=cfg.seed, help="分层抽样随机种子")
    parser.add_argument("--max-body-chars", type=int, default=cfg.m2_max_body_chars, help="输入正文最大摘录字数")
    parser.add_argument("--batch-max-lines", type=int, default=cfg.m2_batch_max_lines, help="每个批处理分片的最大行数")
    parser.add_argument("--export-enriched", action="store_true", help="合并已完成的缓存，导出增强版知识库")


def enrich(argv: list[str] | None = None, *, settings=None) -> int:
    settings = settings or Settings.load()
    cfg = settings.pipeline
    parser = argparse.ArgumentParser(prog="python -m ccnu_app admin m2", description="百炼实时语义加工（可能产生费用），或离线导入、导出批处理分片")
    _add_model_args(parser, cfg)
    parser.add_argument("--workers", type=int, default=cfg.m2_realtime_workers, help="百炼实时请求并发数")
    parser.add_argument("--export-batch-dir", type=Path, default=None, help="仅导出百炼 Batch API（5折离线推理）分片 JSONL 到该目录，不发实时请求")
    parser.add_argument("--import-batch-results", type=Path, nargs="+", default=None, help="离线导入百炼 Batch 结果 JSONL")
    args = parser.parse_args(argv)

    selected, total_core = _select_documents(args)

    args.out.mkdir(parents=True, exist_ok=True)
    m2_cache = SqlCache(cfg.engine, "m2", settings.batch_size)

    # 模式 1：离线导出百炼 Batch API 分片 JSONL（5 折）
    if args.export_batch_dir is not None:
        batch_manifest = enrichment_io.export_batch_jsonl(
            selected,
            m2_cache,
            args.export_batch_dir,
            model=args.model,
            max_body_chars=args.max_body_chars,
            max_lines_per_file=args.batch_max_lines, max_tokens=cfg.m2_max_tokens,
        )
        print(json.dumps(batch_manifest, ensure_ascii=False))
        return 0

    # 模式 2：导入百炼 Batch API 结果 JSONL 并可选合并导出
    if args.import_batch_results:
        import_stats = enrichment_io.import_batch_results(
            selected, m2_cache, args.import_batch_results, default_model=args.model
        )
        export_stats = None
        if args.export_enriched:
            export_stats = enrichment_io.export_enriched_corpus(args.m1_dir, m2_cache, args.out / "enriched_kb", model=args.model,
                                                      chunk_settings=cfg.knowledge.chunks(cfg.max_chunk_chars))
        print(json.dumps({"import_stats": import_stats, "export_stats": export_stats}, ensure_ascii=False))
        return 0

    # 导入与生成分片只访问 MySQL 和本地文件，实时调用百炼才需要模型密钥。
    if cfg.m2_backend == "skip":
        parser.error("当前配置已跳过语义加工。如需实时调用百炼，请调整 pipeline.m2_backend")
    client = bailian.BailianChatClient(cfg, model=args.model)
    results, stats = run_enrichment(
        selected, m2_cache, client, workers=args.workers, max_body_chars=args.max_body_chars,
        progress_every=25 if len(selected) >= 200 else 10,
    )

    report_path = args.out / "m2_pilot_report.md"
    report_path.write_text(
        render_pilot_report(results, stats, total_core_docs=total_core),
        encoding="utf-8",
        newline="\n",
    )

    export_stats = None
    if args.export_enriched:
        export_stats = enrichment_io.export_enriched_corpus(args.m1_dir, m2_cache, args.out / "enriched_kb", model=args.model,
                                                      chunk_settings=cfg.knowledge.chunks(cfg.max_chunk_chars))

    summary = {
        "m1_dir": str(args.m1_dir.resolve()),
        "provider": "dashscope",
        "model": args.model,
        "pool": args.pool,
        "limit": args.limit,
        "seed": args.seed,
        "total_core_docs": total_core,
        "stats": stats,
        "export_stats": export_stats,
    }
    (args.out / "run.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def _select_documents(args: argparse.Namespace) -> tuple[list[dict], int]:
    """实时任务和批任务共用文档过滤与分层抽样，报告中的核心文档数始终取抽样前的值。"""
    docs_gz = args.m1_dir / "documents.jsonl.gz"
    if not docs_gz.exists():
        raise SystemExit(f"找不到 M1 文档文件：{docs_gz}")
    target, total_core = load_pool_docs(args.m1_dir, args.pool)
    if args.limit > 0:
        target = select_stratified_sample(target, args.limit, seed=args.seed)
    return target, total_core


def batch(argv: list[str] | None = None, *, settings=None) -> int:
    settings = settings or Settings.load()
    cfg = settings.pipeline
    parser = argparse.ArgumentParser(prog="python -m ccnu_app admin batch", description="阿里云百炼 Batch API（5折）全自动导出、上传、查询与回填合并工具")
    parser.add_argument("action", choices=["prepare", "submit", "status", "collect", "run-all"], help="执行步骤：prepare导出 / submit上传建单 / status查进度 / collect下载回填 / run-all全自动")
    _add_model_args(parser, cfg)
    parser.add_argument("--batch-dir", type=Path, default=None, help="Batch 分片与任务状态目录（默认 <out>/bailian_batch）")
    parser.add_argument("--poll-seconds", type=int, default=cfg.m2_batch_poll_seconds, help="轮询间隔秒数")
    parser.add_argument("--wait", action="store_true", help="collect 模式下持续等待直至全部 Batch 分片结束后自动下载回填")
    args = parser.parse_args(argv)

    batch_dir = args.batch_dir or (args.out / "bailian_batch")
    # 单独提交或查询已有云端任务只依赖分片目录，不访问加工缓存。
    if args.action in ("prepare", "collect", "run-all"):
        m2_cache = SqlCache(cfg.engine, "m2", settings.batch_size)

    docs = None
    if args.action in ("prepare", "run-all"):
        docs, _ = _select_documents(args)
        manifest = enrichment_io.export_batch_jsonl(
            docs,
            m2_cache,
            batch_dir,
            model=args.model,
            max_body_chars=args.max_body_chars,
            max_lines_per_file=args.batch_max_lines, max_tokens=cfg.m2_max_tokens,
        )
        print(json.dumps({"prepare": manifest}, ensure_ascii=False))
        if args.action == "prepare":
            return 0
        if manifest["exported_unique_requests"] == 0:
            print("[百炼 Batch] 目标池已全部命中 MySQL 缓存，无需再提交云端任务。")
            return 0

    client = bailian.BailianBatchClient(cfg)

    if args.action in ("submit", "run-all"):
        state = bailian.submit_batch_directory(client, batch_dir, description_prefix=f"ccnu-{args.pool}-{args.model}")
        if args.action == "submit":
            print(json.dumps(state, ensure_ascii=False))
            return 0

    if args.action == "status":
        state = bailian.refresh_batch_status(client, batch_dir)
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0

    if args.action in ("collect", "run-all"):
        downloaded = bailian.wait_and_download_results(
            client,
            batch_dir,
            poll_interval_s=args.poll_seconds, timeout_seconds=cfg.m2_batch_timeout_seconds,
            wait=(args.action == "run-all" or args.wait),
        )
        if not downloaded:
            print("[百炼 Batch] 尚无已完成的结果文件可下载，可稍后再运行 status / collect。")
            return 0
        # run-all 的请求与回填必须引用同一批文档。独立 collect 才需要从磁盘恢复抽样。
        if docs is None:
            docs, _ = _select_documents(args)
        imp = enrichment_io.import_batch_results(docs, m2_cache, downloaded, default_model=args.model)
        exp = None
        if args.export_enriched:
            exp = enrichment_io.export_enriched_corpus(args.m1_dir, m2_cache, args.out / "enriched_kb", model=args.model,
                                                      chunk_settings=cfg.knowledge.chunks(cfg.max_chunk_chars))
        print(json.dumps({"import": imp, "export": exp}, ensure_ascii=False))
        return 0

    return 0


# 分层抽样及试跑报告仅由手工命令使用。常驻服务按实际待处理文章运行，不截取样本。
def select_stratified_sample(docs: list[dict], limit: int, *, seed: int = 20261125) -> list[dict]:
    """按文档类型与权威层级分层抽样（优先纳入泛化标题/典型服务页），供 M2 试跑全面验收。"""
    docs = [doc for doc in docs if doc.get("retrieval_enabled", True)]
    if limit <= 0 or limit >= len(docs):
        return list(docs)

    rng = random.Random(seed)
    chosen: list[dict] = []
    seen: set[str] = set()

    def add_doc(d: dict) -> None:
        if d["doc_id"] not in seen and len(chosen) < limit:
            seen.add(d["doc_id"])
            chosen.append(d)

    # 1. 优先纳入待补全标题文档（最多 5 条）
    needs_title = [d for d in docs if d.get("needs_llm_title")]
    rng.shuffle(needs_title)
    for d in needs_title[: min(5, limit // 10 or 1)]:
        add_doc(d)

    # 2. 按 (doc_type, tier) 分层配额抽取，覆盖政策、指南、联系、通知与附件
    quotas = [
        ("policy", 0.22),
        ("guide", 0.16),
        ("contact", 0.10),
        ("notice", 0.28),
        ("attachment", 0.24),
    ]
    by_type: dict[str, list[dict]] = defaultdict(list)
    for d in docs:
        by_type[d["doc_type"]].append(d)
    for items in by_type.values():
        rng.shuffle(items)

    for dt, frac in quotas:
        target = max(1, int(round(limit * frac)))
        pool = [d for d in by_type.get(dt, []) if d["doc_id"] not in seen]
        # 组内兼顾 Tier 1 和 Tier 2
        t1 = [d for d in pool if d["authority_tier"] == 1]
        t2 = [d for d in pool if d["authority_tier"] != 1]
        half = (target + 1) // 2
        for d in t1[:half] + t2[: target - min(half, len(t1))]:
            add_doc(d)
        # 不足则从同类型补足
        for d in pool:
            if len([x for x in chosen if x["doc_type"] == dt]) >= target:
                break
            add_doc(d)

    # 3. 补足剩余名额
    remaining = [d for d in docs if d["doc_id"] not in seen]
    rng.shuffle(remaining)
    for d in remaining:
        if len(chosen) >= limit:
            break
        add_doc(d)

    return chosen


def render_pilot_report(results: list[dict], stats: dict, *, total_core_docs: int) -> str:
    """生成便于人工逐条抽检的 M2 试跑质量对照报告。"""
    ok_items = [r for r in results if not r.get("error")]
    eff_s = stats.get("effective_s_per_doc") or stats["avg_latency_s"]
    eta_hours = (eff_s * total_core_docs) / 3600.0 if eff_s > 0 else 0.0

    lines = [
        "# 华师知识库 M2 百炼语义精加工试跑报告",
        "",
        f"- **百炼模型**：`{stats['model']}`（并发 workers={stats.get('workers', 1)}）",
        f"- **处理规模**：请求 {stats['requested']:,} 篇（成功 {stats['succeeded']:,} / 唯一推理 {stats['fresh_runs']:,} / 同内容去重复用 {stats.get('dedup_reused', 0):,} / 断点续传缓存 {stats['cached_hits']:,} / 失败 {stats['errors']:,}）",
        f"- **推理吞吐**：吞吐均耗 **{eff_s:.2f} 秒/篇**（单请求均值 {stats['avg_latency_s']:.2f} 秒 / 中位 {stats['p50_latency_s']:.2f} 秒，总生成 {stats['total_eval_tokens']:,} tokens）",
        f"- **全量 `core` 池（{total_core_docs:,} 篇）预计耗时**：约 **{eta_hours:.1f} 小时**（支持随时中断、按 `doc_id + content_hash` 断点续跑）",
        "",
        "## 一、护栏拦截与分池复核统计",
        "",
        f"- **防幻觉/格式护栏触发**：`{json.dumps(stats['guardrail_counts'], ensure_ascii=False) if stats['guardrail_counts'] else '无（全部一次通过）'}`",
        f"- **模型建议调整分池的疑似误入页**：`{json.dumps(stats['pool_review_suggestions'], ensure_ascii=False) if stats['pool_review_suggestions'] else '无'}`",
        "",
        f"## 二、结果抽样对照（展示前 {min(len(ok_items), 100)} 条，M1 规则基线 vs M2 百炼模型）",
        "",
    ]

    for i, r in enumerate(ok_items[:100], 1):
        changed = "✏️ 已优化" if r["title_normalized"] != r["title_clean"] else "✓ 保持原意"
        reclass = f" · ⚠️ `{r['pool_review_suggestion']}`" if r.get("pool_review_suggestion") else ""
        gflag = f" · 护栏 `{','.join(r['guardrail_flags'])}`" if r.get("guardrail_flags") else ""
        lines.extend([
            f"### {i}. [{r['doc_type_m1']} → {r['doc_type_refined']}] {r['source']}（{r['published_date'] or '未知日期'}）{reclass}{gflag}",
            f"- **链接**：<{r['url']}>",
            f"- **M1 标题**：{r['title_clean']}",
            f"- **M2 标题（{changed}）**：**{r['title_normalized']}**",
            f"- **M1 规则简介**：{r['summary_m1']}",
            f"- **M2 模型简介**：{r['summary']}",
            f"- **受众 / 主题词**：{'、'.join(r['audience'])} ｜ {' / '.join(r['topic_tags'])}",
        ])
        if r.get("key_facts"):
            lines.append(f"- **关键事实**：{'；'.join(r['key_facts'])}")
        lines.append("")

    return "\n".join(lines) + "\n"
