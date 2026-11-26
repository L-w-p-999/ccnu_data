"""华师知识库 M2 本地 Ollama 语义精加工入口（支持分层试跑、断点续跑与全量合并导出）。"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ccnu_kb import enrich_m2, pipeline

_PROVIDER_PRESETS = {
    "dashscope": ("https://dashscope.aliyuncs.com/compatible-mode/v1", "DASHSCOPE_API_KEY", "qwen-turbo"),
    "deepseek": ("https://api.deepseek.com/v1", "DEEPSEEK_API_KEY", "deepseek-flash"),
}


def main(argv: list[str] | None = None) -> int:
    pipeline.load_dotenv_if_present(Path(__file__).resolve().parents[1] / ".env")
    parser = argparse.ArgumentParser(description="使用本地 Ollama 或云端 OpenAI 兼容 API（百炼/DeepSeek）对 M1 文档池执行 M2 语义精加工")
    parser.add_argument("--m1-dir", type=Path, required=True, help="M1 数据层目录（含 documents.jsonl.gz）")
    parser.add_argument("--out", type=Path, required=True, help="M2 输出与断点续跑缓存目录")
    parser.add_argument("--provider", default="ollama", choices=["ollama", "openai", "dashscope", "deepseek"], help="推理后端（默认 ollama；云端可选 dashscope / deepseek / openai）")
    parser.add_argument("--model", default="", help="模型名（ollama 默认 qwen2.5:7b；dashscope 默认 qwen-turbo；deepseek 默认 deepseek-flash）")
    parser.add_argument("--base-url", default="http://127.0.0.1:11434", help="Ollama 服务地址或自定义 OpenAI 兼容 API Base URL")
    parser.add_argument("--api-key-env", default="", help="读取云端 API Key 的环境变量名（如 DASHSCOPE_API_KEY / DEEPSEEK_API_KEY）")
    parser.add_argument("--pool", default="core", choices=["core", "academic", "news_archive", "publicity", "all"], help="目标数据池（默认 core）")
    parser.add_argument("--limit", type=int, default=0, help="试跑抽样篇数（0 表示全量处理目标池）")
    parser.add_argument("--seed", type=int, default=20261125, help="分层抽样随机种子")
    parser.add_argument("--workers", type=int, default=4, help="并发线程数（本地 Ollama 推荐 4；云端百炼/DeepSeek 推荐 15-30）")
    parser.add_argument("--num-ctx", type=int, default=3072, help="Ollama 单槽上下文窗口（默认 3072）")
    parser.add_argument("--max-body-chars", type=int, default=2100, help="输入正文最大摘录字数（归档新闻池可设为 1200 进一步降本）")
    parser.add_argument("--spawn-parallel-ollama", action="store_true", help="在独立端口自动启动并行 Ollama 服务并在结束后自动关闭")
    parser.add_argument("--parallel-port", type=int, default=11435, help="配合 --spawn-parallel-ollama 使用的本地端口（默认 11435）")
    parser.add_argument("--export-batch-dir", type=Path, default=None, help="仅导出百炼 Batch API（5折离线推理）分片 JSONL 到该目录，不发实时请求")
    parser.add_argument("--batch-max-lines", type=int, default=40000, help="Batch JSONL 单个分片最大行数（百炼上限 50000，默认 40000）")
    parser.add_argument("--import-batch-results", type=Path, nargs="+", default=None, help="导入百炼/OpenAI Batch 结果 JSONL 文件到当前缓存目录")
    parser.add_argument("--export-enriched", action="store_true", help="将已完成缓存回写导出升级版 documents/chunks 与 topics_catalog.json")
    args = parser.parse_args(argv)

    docs_gz = args.m1_dir / "documents.jsonl.gz"
    if not docs_gz.exists():
        raise SystemExit(f"找不到 M1 文档文件：{docs_gz}")

    target_docs: list[dict] = []
    total_core = 0
    with gzip.open(docs_gz, "rt", encoding="utf-8") as handle:
        for line in handle:
            d = json.loads(line)
            if d["knowledge_pool"] == "core":
                total_core += 1
            if args.pool == "all" or d["knowledge_pool"] == args.pool:
                target_docs.append(d)

    selected = enrich_m2.select_stratified_sample(target_docs, args.limit, seed=args.seed) if args.limit > 0 else target_docs

    args.out.mkdir(parents=True, exist_ok=True)
    cache_path = args.out / "enrichments.jsonl"

    # 解析默认模型名
    preset = _PROVIDER_PRESETS.get(args.provider)
    model_name = args.model or (preset[2] if preset else "qwen2.5:7b")

    # 模式 1：离线导出百炼 Batch API 分片 JSONL（5 折）
    if args.export_batch_dir is not None:
        batch_manifest = enrich_m2.export_batch_jsonl(
            selected,
            cache_path,
            args.export_batch_dir,
            model=model_name,
            max_body_chars=args.max_body_chars,
            max_lines_per_file=args.batch_max_lines,
        )
        print(json.dumps(batch_manifest, ensure_ascii=False))
        return 0

    # 模式 2：导入百炼 Batch API 结果 JSONL 并可选合并导出
    if args.import_batch_results:
        import_stats = enrich_m2.import_batch_results(
            selected, cache_path, args.import_batch_results, default_model=model_name
        )
        export_stats = None
        if args.export_enriched:
            export_stats = enrich_m2.export_enriched_corpus(args.m1_dir, cache_path, args.out / "enriched_kb", model=model_name)
        print(json.dumps({"import_stats": import_stats, "export_stats": export_stats}, ensure_ascii=False))
        return 0

    # 模式 3：实时推理（本地 Ollama 或云端 OpenAI 兼容接口）
    progress_step = 25 if len(selected) >= 200 else 10
    if args.provider == "ollama":
        if args.spawn_parallel_ollama:
            print(
                f"[M2] 启动独立并行 Ollama（127.0.0.1:{args.parallel_port}，NUM_PARALLEL={args.workers}，FlashAttention=1，KV=q8_0）...",
                flush=True,
            )
            with enrich_m2.managed_parallel_ollama(
                model=model_name,
                num_parallel=args.workers,
                port=args.parallel_port,
                default_base_url=args.base_url,
            ) as parallel_url:
                client = enrich_m2.OllamaClient(model=model_name, base_url=parallel_url, num_ctx=args.num_ctx)
                client.check_ready()
                results, stats = enrich_m2.run_enrichment(
                    selected, cache_path, client, workers=args.workers, max_body_chars=args.max_body_chars, progress_every=progress_step
                )
        else:
            client = enrich_m2.OllamaClient(model=model_name, base_url=args.base_url, num_ctx=args.num_ctx)
            client.check_ready()
            results, stats = enrich_m2.run_enrichment(
                selected, cache_path, client, workers=args.workers, max_body_chars=args.max_body_chars, progress_every=progress_step
            )
    else:
        api_base = args.base_url
        if preset and api_base == "http://127.0.0.1:11434":
            api_base = preset[0]
        key_env = args.api_key_env or (preset[1] if preset else "OPENAI_API_KEY")
        api_key = os.environ.get(key_env, "").strip()
        if not api_key:
            raise SystemExit(f"请先设置环境变量 {key_env}（例如 PowerShell：$env:{key_env}='你的Key'），禁止把 Key 写入代码。")
        client = enrich_m2.OpenAICompatClient(model=model_name, api_base=api_base, api_key=api_key)
        client.check_ready()
        results, stats = enrich_m2.run_enrichment(
            selected, cache_path, client, workers=args.workers, max_body_chars=args.max_body_chars, progress_every=progress_step
        )

    report_path = args.out / "m2_pilot_report.md"
    report_path.write_text(
        enrich_m2.render_pilot_report(results, stats, total_core_docs=total_core),
        encoding="utf-8",
        newline="\n",
    )

    export_stats = None
    if args.export_enriched:
        export_stats = enrich_m2.export_enriched_corpus(args.m1_dir, cache_path, args.out / "enriched_kb", model=model_name)

    summary = {
        "m1_dir": str(args.m1_dir.resolve()),
        "provider": args.provider,
        "model": model_name,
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


if __name__ == "__main__":
    raise SystemExit(main())
