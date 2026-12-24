"""M1 构建与流水线回放。由应用的 admin 子命令调用。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from dataclasses import replace
from datetime import date
from ccnu_app.config import M2_MODES, Settings
from ccnu_app.config_io import validate_pipeline
from ccnu_app.storage.cache import SqlCache
from ccnu_app.evaluation import benchmark, scoring, verification
from ccnu_app.processing import builder
from ccnu_app.services import pipeline


def build_m1(argv: list[str] | None = None, *, settings=None) -> int:
    settings = settings or Settings.load()
    cfg = settings.pipeline
    parser = argparse.ArgumentParser(prog="python -m ccnu_app admin m1", description="构建华师知识库 M1 数据层（清洗修复、四池分层、附件挂接、上下文切块与全局目录）")
    parser.add_argument("--quality-dir", type=Path, help="上游质量初筛目录（含 decisions.jsonl 与 kept_snapshot/）")
    parser.add_argument("--with-source", action="store_true", help="从 MySQL 读取原始网页与附件")
    parser.add_argument("--out", type=Path, required=True, help="新建输出目录")
    parser.add_argument("--as-of", default=cfg.as_of or date.today().isoformat(), help="时间基准日 YYYY-MM-DD")
    parser.add_argument("--replay", type=Path, default=None, help="按已有 M1 运行目录复跑并核验全部输出 SHA-256")
    args = parser.parse_args(argv)

    if args.replay is not None:
        expected = json.loads((args.replay / "run.json").read_text(encoding="utf-8"))
        q_dir = Path(expected["quality_dir"])
        extract_path = args.replay / "source_extract.json.gz"
        manifest = builder.run_build(
            q_dir,
            args.out,
            database=None,
            source_extract_path=extract_path if extract_path.exists() else None,
            as_of=expected["as_of"],
            expected=expected,
        )
    else:
        if args.quality_dir is None:
            raise SystemExit("必须提供 --quality-dir 或 --replay。")
        manifest = builder.run_build(
            args.quality_dir,
            args.out,
            database=cfg.engine if args.with_source else None,
            # 读取官网原件时同时叠加已识别的附件正文，纯快照回放不连接数据库。
            ocr_cache=SqlCache(cfg.engine, "ocr", settings.batch_size) if args.with_source else None,
            web_sources=cfg.web_sources,
            as_of=date.fromisoformat(args.as_of).isoformat(), knowledge=cfg.knowledge,
            max_chunk_chars=cfg.max_chunk_chars,
        )

    print(
        json.dumps(
            {
                "totals": manifest["totals"],
                "pool_counts": manifest["pool_counts"],
                "repair_summary": manifest["repair_summary"],
            },
            ensure_ascii=False,
        )
    )
    return 0


def _build_parser(cfg) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m ccnu_app admin pipeline",
        description="华师 Agentic 知识库端到端全自动构建、增量精加工、M3 验收与离线导出工具"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. run: 一键执行全流程（或断点续跑）
    p_run = sub.add_parser("run", help="执行全流程加工与导出（支持断点续跑与增量 M2 缓存复用）")
    p_run.add_argument("--run-id", default="", help="指定导出任务目录名（默认 kb-YYYYMMDD-HHMMSS）")
    p_run.add_argument("--resume", type=Path, default=None, help="断点续跑已有任务目录（含 pipeline_state.json）")
    p_run.add_argument("--reuse-snapshot", type=Path, default=None, help="复用已有冻结快照目录，跳过 MySQL 网页快照步骤")
    p_run.add_argument("--as-of", default="", help="时间基准日 YYYY-MM-DD（默认当天）")
    p_run.add_argument("--run-crawl", action="store_true", help="先运行上游采集入库再执行知识库构建")
    p_run.add_argument("--wait-for-crawl", action="store_true", help="若后台采集进程仍在运行，自动等待其结束后再构建")
    p_run.add_argument(
        "--m2-backend",
        choices=M2_MODES,
        default="",
        help="指定百炼语义加工方式（自动模式按配置的增量阈值选择实时或批量）",
    )
    p_run.add_argument("--m2-model", default="", help="覆写 M2 模型名（默认 qwen-flash）")
    p_run.add_argument("--m2-workers", type=int, help="覆写 M2 实时并发线程数")
    p_run.add_argument("--dry-run", action="store_true", help="仅打印解析后的执行计划与当前后台采集状态，不执行写入")

    # 2. verify: 对任意交付目录执行 M3 严格验收
    p_ver = sub.add_parser("verify", help="校验交付包的 SHA-256、文档/切块计数、长度边界、权限字段与 M2 覆盖率")
    p_ver.add_argument("--delivery", type=Path, required=True, help="交付包目录（如 outputs/exports/<任务名>/05_delivery）")
    p_ver.add_argument("--min-coverage", type=float, default=cfg.min_m2_coverage_pct, help="M2 最低验收覆盖率（%）")

    # 从指定导出目录离线重建题集，单独存放结果，保留原文件及其校验值。
    p_build = sub.add_parser("eval-build", help="为已有交付包单独生成评测题集")
    p_build.add_argument("--delivery", type=Path, required=True, help="已解压的 05_delivery 目录")
    p_build.add_argument("--out-dir", type=Path, required=True, help="交付目录以外的题集输出目录")
    p_build.add_argument("--count", type=int, default=cfg.eval_target_cases, help="目标题数")
    p_build.add_argument("--seed", type=int, default=cfg.seed, help="可复现的抽样种子")

    # 3. eval-score: 对队友召回结果跑 M3 黄金基准集离线打分
    p_eval = sub.add_parser("eval-score", help="基于 golden_benchmark.jsonl 对存储/检索层 Top-K 召回结果打分")
    p_eval.add_argument("--benchmark", type=Path, required=True, help="eval/golden_benchmark.jsonl 路径")
    p_eval.add_argument("--predictions", type=Path, required=True, help="召回预测 JSONL 路径")
    p_eval.add_argument("-k", type=int, default=5, help="Top-K 截断值（默认 5）")

    sub.add_parser("status", help="查看离线导出目录和官网采集锁状态")

    return parser


def main(argv: list[str] | None = None, *, settings=None) -> int:
    settings = settings or Settings.load()
    cfg = settings.pipeline
    args = _build_parser(cfg).parse_args(argv)

    if args.command == "run":
        # 命令行参数仅用于本次构建，避免改变后续任务的默认配置。
        cfg = replace(cfg)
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
        if args.m2_workers is not None:
            cfg.m2_realtime_workers = args.m2_workers

        validate_pipeline(cfg)
        result = pipeline.run_pipeline(
            cfg,
            run_id=args.run_id or None,
            resume_dir=args.resume,
            reuse_snapshot=args.reuse_snapshot,
            dry_run=args.dry_run,
            batch_size=settings.batch_size,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "verify":
        rep = verification.verify_delivery(args.delivery, min_m2_coverage_pct=args.min_coverage,
                                      max_chunk_chars=cfg.max_chunk_chars, strict=False)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep["ok"] else 2

    if args.command == "eval-build":
        if args.out_dir.resolve().is_relative_to(args.delivery.resolve()):
            raise SystemExit("请将题集写入交付包以外的目录，避免改变原校验值")
        summary = benchmark.generate_golden_benchmark(
            args.delivery, args.out_dir, seed=args.seed, target_count=args.count
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.command == "eval-score":
        score = scoring.evaluate_predictions(args.benchmark, args.predictions, k=args.k)
        print(json.dumps(score, ensure_ascii=False, indent=2))
        return 0

    if args.command == "status":
        info = {
            "database": "mysql",
            "export_root": str(cfg.export_root),
            "crawl_in_progress": pipeline.crawl_in_progress(cfg.web_work_dir),
        }
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    return 1
