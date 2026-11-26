"""阿里云百炼（DashScope）Batch API 5折批量推理一键全流程命令行入口。"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ccnu_kb import bailian_batch, enrich_m2, pipeline


def _load_pool_docs(m1_dir: Path, pool: str, limit: int, seed: int) -> list[dict]:
    docs_gz = m1_dir / "documents.jsonl.gz"
    if not docs_gz.exists():
        raise SystemExit(f"找不到 M1 文档文件：{docs_gz}")
    target: list[dict] = []
    with gzip.open(docs_gz, "rt", encoding="utf-8") as handle:
        for line in handle:
            d = json.loads(line)
            if pool == "all" or (pool == "non_publicity" and d["knowledge_pool"] != "publicity") or d["knowledge_pool"] == pool:
                target.append(d)
    if limit > 0:
        return enrich_m2.select_stratified_sample(target, limit, seed=seed)
    return target


def main(argv: list[str] | None = None) -> int:
    pipeline.load_dotenv_if_present(Path(__file__).resolve().parents[1] / ".env")
    parser = argparse.ArgumentParser(description="阿里云百炼 Batch API（5折）全自动导出、上传、查询与回填合并工具")
    parser.add_argument("action", choices=["prepare", "submit", "status", "collect", "run-all"], help="执行步骤：prepare导出 / submit上传建单 / status查进度 / collect下载回填 / run-all全自动")
    parser.add_argument("--m1-dir", type=Path, required=True, help="M1 数据层目录")
    parser.add_argument("--out", type=Path, required=True, help="M2 断点缓存与最终导出目录（含 enrichments.jsonl）")
    parser.add_argument("--batch-dir", type=Path, default=None, help="Batch 分片与任务状态目录（默认 <out>/bailian_batch）")
    parser.add_argument("--pool", default="non_publicity", choices=["core", "academic", "news_archive", "publicity", "non_publicity", "all"], help="目标数据池（默认 non_publicity，跳过名单公示池）")
    parser.add_argument("--model", default="qwen-turbo", help="百炼模型名（推荐 qwen-turbo / qwen-flash / qwen-plus）")
    parser.add_argument("--limit", type=int, default=0, help="抽样测试篇数（0 表示全量）")
    parser.add_argument("--seed", type=int, default=20261125, help="抽样随机种子")
    parser.add_argument("--max-body-chars", type=int, default=1500, help="输入正文摘录上限（全库批量推荐 1200–1500，核心池 2100）")
    parser.add_argument("--batch-max-lines", type=int, default=40000, help="单个 JSONL 分片最大行数（百炼上限 50000）")
    parser.add_argument("--api-key-env", default="DASHSCOPE_API_KEY", help="读取百炼 API Key 的环境变量名")
    parser.add_argument("--base-url", default=bailian_batch.DEFAULT_BAILIAN_BASE, help="百炼 OpenAI 兼容端点（北京默认 dashscope.aliyuncs.com）")
    parser.add_argument("--poll-seconds", type=int, default=30, help="轮询间隔秒数")
    parser.add_argument("--wait", action="store_true", help="collect 模式下持续等待直至全部 Batch 分片结束后自动下载回填")
    parser.add_argument("--export-enriched", action="store_true", help="collect / run-all 完成后自动合并输出完整 enriched_kb/")
    args = parser.parse_args(argv)

    batch_dir = args.batch_dir or (args.out / "bailian_batch")
    cache_path = args.out / "enrichments.jsonl"

    if args.action in ("prepare", "run-all"):
        docs = _load_pool_docs(args.m1_dir, args.pool, args.limit, args.seed)
        manifest = enrich_m2.export_batch_jsonl(
            docs,
            cache_path,
            batch_dir,
            model=args.model,
            max_body_chars=args.max_body_chars,
            max_lines_per_file=args.batch_max_lines,
        )
        print(json.dumps({"prepare": manifest}, ensure_ascii=False))
        if args.action == "prepare":
            return 0
        if manifest["exported_unique_requests"] == 0:
            print("[百炼 Batch] 目标池已全部命中本地缓存，无需再提交云端任务。")
            return 0

    api_key = os.environ.get(args.api_key_env, "").strip()
    if not api_key:
        raise SystemExit(f"请先在终端设置环境变量 $env:{args.api_key_env}='你的百炼APIKey'（不要写入代码）。")
    client = bailian_batch.BailianBatchClient(api_key=api_key, base_url=args.base_url)

    if args.action in ("submit", "run-all"):
        state = bailian_batch.submit_batch_directory(client, batch_dir, description_prefix=f"ccnu-{args.pool}-{args.model}")
        if args.action == "submit":
            print(json.dumps(state, ensure_ascii=False))
            return 0

    if args.action == "status":
        state = bailian_batch.refresh_batch_status(client, batch_dir)
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0

    if args.action in ("collect", "run-all"):
        downloaded = bailian_batch.wait_and_download_results(
            client,
            batch_dir,
            poll_interval_s=args.poll_seconds,
            wait=(args.action == "run-all" or args.wait),
        )
        if not downloaded:
            print("[百炼 Batch] 尚无已完成的结果文件可下载，可稍后再运行 status / collect。")
            return 0
        docs = _load_pool_docs(args.m1_dir, args.pool, args.limit, args.seed)
        imp = enrich_m2.import_batch_results(docs, cache_path, downloaded, default_model=args.model)
        exp = None
        if args.export_enriched:
            exp = enrich_m2.export_enriched_corpus(args.m1_dir, cache_path, args.out / "enriched_kb", model=args.model)
        print(json.dumps({"import": imp, "export": exp}, ensure_ascii=False))
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
