"""官网与公众号共用快照、初筛、清洗、切块与语义加工。手动导出可续跑并生成评测报告。"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from ccnu_app.collectors.website.service import crawl_in_progress
from ccnu_app.processing import attachment_rescue, builder
from ccnu_app.processing.semantic_stage import load_pool_docs, run_m2_stage
from ccnu_app.evaluation import benchmark, verification
from ccnu_app.topics import snapshot as snapshots

from ccnu_app.config import PipelineConfig, Settings
from ccnu_app.storage.cache import SqlCache
from ccnu_app.storage.web import WebSubset
from ccnu_app.selection import filter as quality_filter


def wait_for_active_crawler(*, work_dir: Path, poll_seconds: int = 20, timeout_seconds: int = 3600) -> None:
    """等待本机指定工作目录的采集锁释放，常驻采集与专项命令共用此锁。"""
    deadline = time.monotonic() + timeout_seconds
    while crawl_in_progress(work_dir):
        print(f"[Pipeline] 等待官网采集结束，{poll_seconds}s 后复查", flush=True)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("等待采集结束超时，已保留构建目录")
        time.sleep(min(remaining, max(5, poll_seconds)))


def _load_state(state_path: Path, run_id: str) -> dict:
    if state_path.exists():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {
        "schema_version": 1,
        "run_id": run_id,
        "created_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stages": {},
    }


def _save_state(state_path: Path, state: dict) -> None:
    state["updated_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(state_path)


def run_pipeline(
    cfg: PipelineConfig,
    *,
    run_id: str | None = None,
    resume_dir: Path | None = None,
    reuse_snapshot: Path | None = None,
    channel: str = "web", history=(),
    dry_run: bool = False,
    batch_urls: tuple[str, ...] | None = None,
    batch_size: int = Settings.batch_size,
    on_stage: Callable[[str], None] | None = None,
) -> dict:
    """执行一批增量加工，或在指定工作目录内完成独立的离线导出。"""

    as_of = cfg.as_of or datetime.now().strftime("%Y-%m-%d")
    if resume_dir is not None:
        work_dir = resume_dir.resolve()
        # --resume 必须明确指向曾经保存的任务。路径拼错时不能意外开一轮采集或模型调用。
        if not (work_dir / "pipeline_state.json").is_file():
            raise ValueError("续跑目录缺少 pipeline_state.json，请指定已有任务目录")
        rid = work_dir.name
    else:
        rid = run_id or datetime.now().strftime("kb-%Y%m%d-%H%M%S")
        # 任务名仅作为本次离线工作的子目录名，禁止将它当成任意输出路径。
        if Path(rid).name != rid or rid in (".", ".."):
            raise ValueError("任务名必须是单个目录名")
        work_dir = (cfg.export_root / rid).resolve()

    if dry_run:
        ds_key = cfg.dashscope_key()
        return {
            "dry_run": True,
            "run_id": rid,
            "work_dir": str(work_dir),
            "as_of": as_of,
            "database": "mysql",
            "web_sources": len(cfg.web_sources),
            "cache_table": "processing_cache",
            "m2_backend": cfg.m2_backend,
            "m2_model": cfg.m2_model,
            "chunk_settings": cfg.knowledge.chunks(cfg.max_chunk_chars),
            "ocr_key_configured": bool(ds_key),
            "m2_pool": cfg.m2_pool,
            "dashscope_key_configured": bool(ds_key),
            "dashscope_key_source": cfg.dashscope_key_source,
            "run_crawl": cfg.run_crawl,
            "crawl_in_progress": crawl_in_progress(cfg.web_work_dir),
        }

    # 常驻增量和手动导出均从同一个应用库复用结果，任务目录只负责中间文件和导出产物。
    # 预演在这里之前返回，查看计划不需要数据库连接。
    m2_cache = SqlCache(cfg.engine, "m2", batch_size)
    ocr_cache = SqlCache(cfg.engine, "ocr", batch_size)
    incremental = batch_urls is not None
    work_dir.mkdir(parents=True, exist_ok=True)
    state_path = work_dir / "pipeline_state.json"
    state = _load_state(state_path, rid)
    # 断点续跑即使跨过元旦，也继续使用首次运行保存的分池日期。
    as_of = state.setdefault("as_of", as_of)
    if state.setdefault("channel", channel) != channel or channel not in ("web", "wechat"):
        raise ValueError("续跑任务的采集渠道与快照不符")
    stages = state["stages"]
    # 只有官网文档存在原库附件、HTML 元数据和域名归属信息。
    website = channel == "web"
    source_db = cfg.engine if website else None
    if website and incremental:
        source_db = WebSubset(cfg.engine, batch_urls)

    def checkpoint(stage: str) -> None:
        # 先持久化可恢复的阶段文件，再将进度通知常驻应用。专项命令可以省略回调。
        _save_state(state_path, state)
        if on_stage:
            on_stage(stage)

    # Stage -1: 可选等待或执行上游采集
    if website and cfg.wait_for_crawl:
        wait_for_active_crawler(work_dir=cfg.web_work_dir, poll_seconds=cfg.crawl_poll_seconds,
                                timeout_seconds=cfg.crawl_wait_timeout_seconds)

    if website and cfg.run_crawl and not stages.get("crawl", {}).get("done"):
        # 复用应用内的官网用例，保持原库、来源清单和独占锁一致。此处不再启动脚本子进程。
        from ccnu_app.collectors.website.service import initial_crawl

        initial_crawl(cfg.engine,
                      attachments_only=cfg.crawl_attachments_only, config=cfg)
        stages["crawl"] = {"done": True, "completed_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        checkpoint("crawl")

    # Stage 0a: 冻结网页快照
    snap_dir = reuse_snapshot.resolve() if reuse_snapshot else (work_dir / "01_snapshot")
    if not stages.get("snapshot", {}).get("done"):
        if reuse_snapshot:
            snap_manifest, _ = snapshots.read_snapshot(snap_dir)
            print(f"[Pipeline:Snapshot] 复用已有冻结快照 {snap_dir}（{snap_manifest['document_count']:,} 篇）", flush=True)
        else:
            if snap_dir.exists():
                snap_manifest, _ = snapshots.read_snapshot(snap_dir)
            else:
                print("[Pipeline:Snapshot] 正在从 MySQL 冻结网页快照...", flush=True)
                snap_manifest = snapshots.freeze(cfg.engine, snap_dir, include_archived_articles=True)
        stages["snapshot"] = {
            "done": True,
            "dir": str(snap_dir),
            "document_count": snap_manifest["document_count"],
            "documents_sha256": snap_manifest["documents_sha256"],
        }
        checkpoint("snapshot")
    else:
        snap_dir = Path(stages["snapshot"]["dir"])

    # Stage 0b: 初期质量初筛闸门
    quality_dir = work_dir / "02_quality"
    if not stages.get("quality", {}).get("done"):
        if (quality_dir / "run.json").exists():
            q_summary = json.loads((quality_dir / "run.json").read_text(encoding="utf-8"))["summary"]
        else:
            print(f"[Pipeline:Quality] 执行网页数据质量初筛闸门（as_of={as_of}）...", flush=True)
            q_summary = quality_filter.run(
                snap_dir,
                quality_dir,
                database=source_db,
                as_of=as_of,
                seed=cfg.seed,
            )
        stages["quality"] = {"done": True, "dir": str(quality_dir), "summary": q_summary}
        checkpoint("quality")

    # Stage 0.5: 附件补救（ZIP/RAR/PPT 解压提取 + 扫描 PDF/图片云端 OCR，按 sha256 增量缓存）
    if cfg.enable_attachment_rescue and source_db and not stages.get("attachment_rescue", {}).get("done"):
        # 附件 OCR 与语义加工共用百炼。没有密钥时仍可执行本地文件提取。
        api_key = cfg.dashscope_key()
        if api_key:
            print(f"[Pipeline:Rescue] 启动本地附件补救与视觉 OCR（缓存：{ocr_cache}）...", flush=True)
        else:
            print(
                f"[Pipeline:Rescue] 警告：未配置 OCR 密钥，"
                f"本次仅执行压缩包/PPT 本地提取并跳过云端 OCR（缓存：{ocr_cache}）...",
                flush=True,
            )
        rescue_stats = attachment_rescue.run_attachment_rescue(
            cfg.engine,
            ocr_cache,
            api_key=api_key,
            ocr_model=cfg.ocr_model,
            ocr_base_url=cfg.dashscope_url,
            enable_ocr=bool(api_key),
            file_workers=cfg.ocr_file_workers,
            page_workers=cfg.ocr_page_workers,
            max_pdf_pages=cfg.ocr_max_pdf_pages,
        )
        stages["attachment_rescue"] = {"done": True, "stats": rescue_stats}
        checkpoint("attachment_rescue")

    # Stage 1 (M1): 全库清洗修复、附件双向关联、版本链、四池分层、上下文切块与全局地图
    m1_dir = work_dir / "03_m1"
    if not stages.get("m1", {}).get("done"):
        if (m1_dir / "run.json").exists():
            m1_manifest = json.loads((m1_dir / "run.json").read_text(encoding="utf-8"))
        else:
            print("[Pipeline:M1] 正在构建 M1 数据层（合并网页与全部最新可读附件）...", flush=True)
            m1_manifest = builder.run_build(
                quality_dir,
                m1_dir,
                database=source_db, channel=channel, history=history,
                ocr_cache=ocr_cache,
                web_sources=cfg.web_sources if website else (),
                as_of=as_of, knowledge=cfg.knowledge, max_chunk_chars=cfg.max_chunk_chars,
            )
        stages["m1"] = {
            "done": True,
            "dir": str(m1_dir),
            "totals": m1_manifest["totals"],
            "pool_counts": m1_manifest["pool_counts"],
        }
        checkpoint("m1")

    # 本批若全部被质量规则过滤，标记为已检查，保留上一次可用正文。
    if incremental and not stages["m1"]["totals"]["documents"]:
        return state

    # Stage 2 (M2): 增量语义精加工与自包含导出
    m2_work_dir = work_dir / "04_m2"
    delivery_dir = work_dir / "05_delivery"
    if not stages.get("m2", {}).get("done"):
        if incremental:
            # 只查本批摘要，避免每次有一篇新文章就反复装入数十万条缓存索引。
            docs, _ = load_pool_docs(m1_dir, "all")
            m2_cache = m2_cache.scoped(d["content_hash"] for d in docs)
        m2_detail = run_m2_stage(cfg, m1_dir, m2_work_dir, delivery_dir, m2_cache)
        # 在记录 M2 完成之前检查覆盖率。失败时保留共享缓存，续跑可以补齐未成功的请求。
        exported = m2_detail["export_stats"]
        searchable = exported["total_docs"] - exported.get("reference_parents", 0)
        if cfg.min_m2_coverage_pct * searchable > 100 * exported["enriched_docs"]:
            hint = "保留待处理标记，稍后重试" if incremental else "可使用 --resume 续跑"
            raise ValueError(f"M2 精加工覆盖率低于 {cfg.min_m2_coverage_pct}%，{hint}")
        stages["m2"] = {"done": True, "work_dir": str(m2_work_dir), "delivery_dir": str(delivery_dir), "detail": m2_detail}
        checkpoint("m2")

    if incremental:
        # 常驻任务在临时目录内校验内容，验收后交给仓储事务写入。
        verification.write_checksums(delivery_dir)
        verification.verify_delivery(delivery_dir, max_chunk_chars=cfg.max_chunk_chars,
                                     min_m2_coverage_pct=cfg.min_m2_coverage_pct, incremental=True)
        checkpoint("verified")
        return state

    # 离线导出才需要全量题集和报告，结果和进度均保存在本次任务目录。
    if not stages.get("m3", {}).get("done"):
        print(f"[Pipeline:M3] 生成 {cfg.eval_target_cases} 题黄金评测基准集并刷新全量 SHA-256...", flush=True)
        bench_summary = benchmark.generate_golden_benchmark(
            delivery_dir,
            seed=cfg.seed,
            target_count=cfg.eval_target_cases,
        )
        file_hashes = verification.write_checksums(delivery_dir)
        verify_report = verification.verify_delivery(
            delivery_dir,
            max_chunk_chars=cfg.max_chunk_chars,
            min_m2_coverage_pct=cfg.min_m2_coverage_pct,
            strict=True,
        )
        manifest = json.loads((delivery_dir / "kb_catalog/kb_manifest.json").read_text(encoding="utf-8"))

        audit_md = benchmark.render_pipeline_audit_report(
            delivery_dir,
            m2_cache,
            verify_report,
            bench_summary,
            run_id=rid,
            model=cfg.m2_model,
            file_hashes=file_hashes,
        )
        handoff_md = benchmark.render_handoff_contract(manifest, verify_report, bench_summary)

        (delivery_dir / "pipeline_audit_report.md").write_text(audit_md, encoding="utf-8", newline="\n")
        (delivery_dir / "DATA_LAYER_HANDOFF.md").write_text(handoff_md, encoding="utf-8", newline="\n")
        (delivery_dir / "verify_report.json").write_text(
            json.dumps(verify_report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        if cfg.reports_mirror_dir is not None:
            cfg.reports_mirror_dir.mkdir(parents=True, exist_ok=True)
            (cfg.reports_mirror_dir / f"ccnu-kb-export-{rid}.md").write_text(audit_md, encoding="utf-8", newline="\n")

        if on_stage:
            on_stage("verified")
        stages["m3"] = {
            "done": True,
            "verify_report": verify_report,
            "benchmark_summary": bench_summary,
            "delivery_dir": str(delivery_dir),
        }
        checkpoint("m3")

    return state
