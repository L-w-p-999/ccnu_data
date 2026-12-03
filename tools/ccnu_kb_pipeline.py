"""华师 Agentic 知识库全流程自动化统一命令行入口（Snapshot -> Quality -> M1 -> 增量 M2 -> M3 验收与原子发布）。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ccnu_kb import eval_m3, pipeline


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="华师 Agentic 知识库端到端全自动构建、增量精加工、M3 验收与交付发布工具"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. run: 一键执行全流程（或断点续跑）
    p_run = sub.add_parser("run", help="执行全流程自动化构建与发布（支持断点续跑与增量 M2 缓存复用）")
    p_run.add_argument("--config", type=Path, default=Path("configs/kb_pipeline.json"), help="声明式流水线配置文件路径")
    p_run.add_argument("--run-id", default="", help="自定义发布版本号（默认 kb-YYYYMMDD-HHMMSS）")
    p_run.add_argument("--resume", type=Path, default=None, help="断点续跑已有发布目录（含 pipeline_state.json）")
    p_run.add_argument("--reuse-snapshot", type=Path, default=None, help="复用已有冻结快照目录，跳过 SQLite 网页快照步骤")
    p_run.add_argument("--as-of", default="", help="时间基准日 YYYY-MM-DD（默认当天）")
    p_run.add_argument("--run-crawl", action="store_true", help="先运行上游采集入库再执行知识库构建")
    p_run.add_argument("--wait-for-crawl", action="store_true", help="若后台采集进程仍在运行，自动等待其结束后再构建")
    p_run.add_argument(
        "--m2-backend",
        choices=["auto", "bailian-batch", "dashscope", "deepseek", "openai", "ollama", "skip"],
        default="",
        help="覆写 M2 推理后端（默认按配置文件 auto：0 增量跳过 / <=2500 实时 / >2500 百炼 5 折 Batch）",
    )
    p_run.add_argument("--m2-model", default="", help="覆写 M2 模型名（默认 qwen-flash）")
    p_run.add_argument("--m2-workers", type=int, default=0, help="覆写 M2 实时并发线程数")
    p_run.add_argument("--dry-run", action="store_true", help="仅打印解析后的执行计划与当前后台采集状态，不执行写入")

    # 2. verify: 对任意交付目录执行 M3 严格验收
    p_ver = sub.add_parser("verify", help="校验交付包的 SHA-256、文档/切块计数、长度边界、权限字段与 M2 覆盖率")
    p_ver.add_argument("--delivery", type=Path, required=True, help="交付包目录（如 data/ccnu_kb/releases/<id>/05_delivery）")
    p_ver.add_argument("--min-coverage", type=float, default=95.0, help="M2 覆盖率告警阈值（%%）")

    # 3. eval-score: 对队友召回结果跑 M3 黄金基准集离线打分
    p_eval = sub.add_parser("eval-score", help="基于 golden_benchmark.jsonl 对存储/检索层 Top-K 召回结果打分")
    p_eval.add_argument("--benchmark", type=Path, required=True, help="eval/golden_benchmark.jsonl 路径")
    p_eval.add_argument("--predictions", type=Path, required=True, help="召回预测 JSONL 路径")
    p_eval.add_argument("-k", type=int, default=5, help="Top-K 截断值（默认 5）")

    # 4. status: 查看当前最新发布版本与后台采集状态
    p_stat = sub.add_parser("status", help="查看 LATEST.json 当前发布版本与后台采集进程状态")
    p_stat.add_argument("--latest", type=Path, default=Path("data/ccnu_kb/LATEST.json"), help="LATEST.json 路径")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]

    if args.command == "run":
        cfg_path = args.config if args.config.is_absolute() else (repo_root / args.config)
        cfg = pipeline.PipelineConfig.from_json(cfg_path, repo_root=repo_root) if cfg_path.exists() else pipeline.PipelineConfig()
        if args.as_of:
            cfg.as_of = args.as_of
        if args.run_crawl:
            cfg.run_crawl = True
        if args.wait_for_crawl:
            cfg.wait_for_crawl = True
        if args.m2_backend:
            cfg.m2_backend = args.m2_backend
        if args.m2_model:
            cfg.m2_model = args.m2_model
        if args.m2_workers > 0:
            cfg.m2_realtime_workers = args.m2_workers

        result = pipeline.run_pipeline(
            cfg,
            run_id=args.run_id or None,
            resume_dir=args.resume,
            reuse_snapshot=args.reuse_snapshot,
            dry_run=args.dry_run,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "verify":
        rep = eval_m3.verify_delivery(args.delivery, min_m2_coverage_pct=args.min_coverage, strict=False)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep["ok"] else 2

    if args.command == "eval-score":
        score = eval_m3.evaluate_predictions(args.benchmark, args.predictions, k=args.k)
        print(json.dumps(score, ensure_ascii=False, indent=2))
        return 0

    if args.command == "status":
        latest_path = args.latest if args.latest.is_absolute() else (repo_root / args.latest)
        info = {
            "active_crawler_pids": pipeline.find_active_crawler_pids(),
            "latest_release": json.loads(latest_path.read_text(encoding="utf-8")) if latest_path.exists() else None,
        }
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
