"""华师知识库端到端全流程自动化编排引擎（采集等待/触发 -> 快照 -> 初筛 -> M1 -> 增量 M2 -> M3 验收与原子发布）。"""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ccnu_kb import attachment_rescue, bailian_batch, builder, enrich_m2, eval_m3
from ccnu_topics import snapshot as snapshots

# 导入位于 tools/ 下的入口模块（保持向后兼容）
_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import ccnu_quality_filter as quality_filter  # noqa: E402


@dataclass
class PipelineConfig:
    """全流程声明式配置（可由 configs/kb_pipeline.json 加载并支持 CLI 覆写）。"""

    db_path: Path = Path("data/ccnu_web_pilot/pilot.sqlite3")
    registry_path: Path = Path("data/ccnu_websites/registry.json")
    releases_root: Path = Path("data/ccnu_kb/releases")
    latest_pointer: Path = Path("data/ccnu_kb/LATEST.json")
    shared_cache_path: Path = Path("data/ccnu_kb/cache/enrichments.jsonl")
    rescued_cache_path: Path = Path("data/ccnu_kb/cache/rescued_attachments.jsonl")
    seed_caches: list[Path] = field(default_factory=lambda: [
        Path("data/ccnu_kb/m2-bailian-flash-2026-11-26/enrichments.jsonl"),
    ])
    reports_mirror_dir: Path | None = Path("reports")
    as_of: str = ""
    seed: int = 20261126
    # 采集与附件补救（压缩包解压 + 云端 OCR）控制
    run_crawl: bool = False
    crawl_attachments_only: bool = True
    wait_for_crawl: bool = False
    crawl_poll_seconds: int = 20
    run_wechat: bool = False
    wechat_config_path: Path = Path("configs/wechat.json")
    enable_attachment_rescue: bool = False
    ocr_model: str = "qwen-vl-ocr"
    ocr_file_workers: int = 4
    ocr_page_workers: int = 4
    ocr_max_pdf_pages: int = 120
    # M2 增量语义精加工控制
    m2_backend: str = "auto"  # auto | bailian-batch | dashscope | deepseek | openai | ollama | skip
    m2_model: str = "qwen-flash"
    m2_pool: str = "all"
    # 百炼密钥优先从环境变量 / 项目根目录 .env 的 DASHSCOPE_API_KEY 读取（严禁把真实密钥提交到跟踪配置）。
    dashscope_api_key: str = field(default="", repr=False)
    m2_api_key_env: str = "DASHSCOPE_API_KEY"
    m2_base_url: str = ""
    m2_max_body_chars: int = 1800
    m2_max_tokens: int = 640
    m2_batch_threshold: int = 2500
    m2_batch_max_lines: int = 30000
    m2_batch_poll_seconds: int = 30
    m2_realtime_workers: int = 12
    m2_auto_retry_limit: int = 200
    m2_auto_retry_workers: int = 4
    # M3 验收与评测
    eval_target_cases: int = 60
    min_m2_coverage_pct: float = 95.0
    max_chunk_chars: int = 1200

    @classmethod
    def from_json(cls, config_path: Path, *, repo_root: Path | None = None) -> "PipelineConfig":
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        root = repo_root or config_path.resolve().parents[1]

        def _resolve(val: str | None) -> Path | None:
            if not val:
                return None
            p = Path(val)
            return p if p.is_absolute() else (root / p)

        cfg = cls()
        for k in (
            "db_path", "registry_path", "releases_root", "latest_pointer",
            "shared_cache_path", "rescued_cache_path", "reports_mirror_dir", "wechat_config_path",
        ):
            if k in raw:
                setattr(cfg, k, _resolve(raw[k]))
        if "seed_caches" in raw:
            cfg.seed_caches = [p for p in (_resolve(x) for x in raw["seed_caches"]) if p is not None]
        for k in (
            "as_of", "seed", "run_crawl", "crawl_attachments_only", "wait_for_crawl", "crawl_poll_seconds", "run_wechat",
            "enable_attachment_rescue", "ocr_model", "ocr_file_workers", "ocr_page_workers", "ocr_max_pdf_pages",
            "m2_backend", "m2_model", "m2_pool", "dashscope_api_key", "m2_api_key_env", "m2_base_url", "m2_max_body_chars",
            "m2_max_tokens", "m2_batch_threshold", "m2_batch_max_lines", "m2_batch_poll_seconds",
            "m2_realtime_workers", "m2_auto_retry_limit", "m2_auto_retry_workers",
            "eval_target_cases", "min_m2_coverage_pct", "max_chunk_chars",
        ):
            if k in raw:
                setattr(cfg, k, raw[k])
        return cfg


def _strip_inline_comment(raw: str) -> str:
    """去除未加引号值尾部的行内注释（仅当 `#` 位于开头或前接空白）。"""
    for idx, ch in enumerate(raw):
        if ch == "#" and (idx == 0 or raw[idx - 1].isspace()):
            return raw[:idx].rstrip()
    return raw.rstrip()


def _parse_dotenv_value(raw: str) -> str:
    """解析 .env 值：支持对称单/双引号包裹及未加引号时的行内注释。"""
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        quote = val[0]
        inner = val[1:-1]
        if quote == '"':
            return (
                inner.replace(r"\n", "\n")
                .replace(r"\r", "\r")
                .replace(r"\t", "\t")
                .replace(r"\"", '"')
                .replace(r"\\", "\\")
            )
        return inner
    return _strip_inline_comment(val)


def load_dotenv_if_present(dotenv_path: Path) -> list[str]:
    """安全加载项目根目录 .env（支持 UTF-8 BOM / export / 引号 / 注释；绝不覆盖非空终端环境变量，不打印密钥值）。"""
    loaded: list[str] = []
    if not dotenv_path.is_file():
        return loaded
    for raw_line in dotenv_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") and "=" in line:
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, raw_val = line.partition("=")
        key = key.strip()
        val = _parse_dotenv_value(raw_val)
        if key and val and not os.environ.get(key, "").strip():
            os.environ[key] = val
            loaded.append(key)
    return loaded


def _resolve_dashscope_key(cfg: PipelineConfig) -> tuple[str, str]:
    """解析百炼 API Key，优先级：终端环境变量 > .env > 配置对象回退。返回 (key, source_tag)。"""
    key_env = (cfg.m2_api_key_env or "DASHSCOPE_API_KEY").strip()
    env_val = os.environ.get(key_env, "").strip()
    if env_val:
        return env_val, f"env:{key_env}"
    if key_env != "DASHSCOPE_API_KEY":
        fallback_env = os.environ.get("DASHSCOPE_API_KEY", "").strip()
        if fallback_env:
            return fallback_env, "env:DASHSCOPE_API_KEY"
    cfg_val = (cfg.dashscope_api_key or "").strip()
    if cfg_val:
        return cfg_val, "config:dashscope_api_key"
    return "", "missing"


def find_active_crawler_pids() -> list[int]:
    """检测本机是否仍有 ccnu_web_pilot.py 采集进程正在写入 SQLite（Windows / POSIX 兼容）。"""
    pids: list[int] = []
    try:
        if os.name == "nt":
            ps_cmd = (
                "Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='py.exe'\" "
                "| Where-Object { $_.CommandLine -match 'ccnu_web_pilot\\.py' } "
                "| Select-Object -ExpandProperty ProcessId"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=15,
            )
            for token in proc.stdout.split():
                if token.isdigit():
                    pid = int(token)
                    if pid != os.getpid():
                        pids.append(pid)
        else:
            proc = subprocess.run(["pgrep", "-f", "ccnu_web_pilot.py"], capture_output=True, text=True, timeout=10)
            for token in proc.stdout.split():
                if token.isdigit() and int(token) != os.getpid():
                    pids.append(int(token))
    except Exception:
        return []
    return sorted(set(pids))


def wait_for_active_crawler(*, poll_seconds: int = 20) -> None:
    """若检测到后台采集正在运行，安静轮询直至退出再开始快照冻结，避免抢锁或半写状态。"""
    while True:
        pids = find_active_crawler_pids()
        if not pids:
            return
        print(f"[Pipeline] 检测到后台采集进程仍在运行（PID={pids}），等待 {poll_seconds}s 后复查...", flush=True)
        time.sleep(max(5, poll_seconds))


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
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def _load_m1_docs(m1_dir: Path, pool: str) -> list[dict]:
    target: list[dict] = []
    with gzip.open(m1_dir / "documents.jsonl.gz", "rt", encoding="utf-8") as handle:
        for line in handle:
            d = json.loads(line)
            if pool == "all" or (pool == "non_publicity" and d["knowledge_pool"] != "publicity") or d["knowledge_pool"] == pool:
                target.append(d)
    return target


def _count_pending_unique(docs: list[dict], cache_path: Path) -> tuple[int, int, int]:
    """返回 (精确缓存命中数, 同 content_hash 可直接复用数, 真正待推理唯一正文数)。"""
    by_key, by_hash = enrich_m2.load_enrichment_cache(cache_path)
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


def _materialize_hash_clones(docs: list[dict], cache_path: Path) -> int:
    """将已命中 content_hash 但 doc_id 尚未落盘的副本自动克隆写入共享缓存（零 LLM 调用）。"""
    by_key, by_hash = enrich_m2.load_enrichment_cache(cache_path)
    cloned = 0
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with cache_path.open("a", encoding="utf-8", newline="\n") as out_f:
        for d in docs:
            key = (d["doc_id"], d["content_hash"])
            if key in by_key:
                continue
            src_rec = by_hash.get(d["content_hash"])
            if src_rec is None:
                continue
            rec = enrich_m2._clone_from_hash_match(d, src_rec)
            out_f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
            by_key[key] = rec
            cloned += 1
        if cloned:
            out_f.flush()
    return cloned


def _resolve_cloud_client(cfg: PipelineConfig, provider: str) -> enrich_m2.OpenAICompatClient:
    presets = {
        "dashscope": ("https://dashscope.aliyuncs.com/compatible-mode/v1", "DASHSCOPE_API_KEY"),
        "deepseek": ("https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"),
        "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    }
    default_base, default_env = presets.get(provider, ("https://dashscope.aliyuncs.com/compatible-mode/v1", "DASHSCOPE_API_KEY"))
    api_base = cfg.m2_base_url or default_base
    if provider == "dashscope":
        key_env = (cfg.m2_api_key_env or default_env).strip()
        api_key, _ = _resolve_dashscope_key(cfg)
    else:
        key_env = default_env if (not cfg.m2_api_key_env or cfg.m2_api_key_env == "DASHSCOPE_API_KEY") else cfg.m2_api_key_env.strip()
        api_key = os.environ.get(key_env, "").strip()
    if not api_key:
        raise RuntimeError(f"M2 云端后端 `{provider}` 需要环境变量 `{key_env}`（请填入项目根目录 `.env` 或临时环境变量）。")
    return enrich_m2.OpenAICompatClient(
        model=cfg.m2_model,
        api_base=api_base,
        api_key=api_key,
        max_tokens=cfg.m2_max_tokens,
    )


def _run_m2_stage(cfg: PipelineConfig, m1_dir: Path, m2_work_dir: Path, delivery_dir: Path) -> dict:
    """执行增量 M2 精加工：共享缓存合并 -> 智能路由(跳过/实时/百炼Batch) -> 超时单条自动补跑 -> 导出自包含交付包。"""
    m2_work_dir.mkdir(parents=True, exist_ok=True)
    seed_stats = enrich_m2.seed_shared_cache(cfg.shared_cache_path, cfg.seed_caches)
    docs = _load_m1_docs(m1_dir, cfg.m2_pool)

    # 先把 content_hash 命中历史缓存的新增副本直接克隆落盘，减少无谓计算
    pre_cloned = _materialize_hash_clones(docs, cfg.shared_cache_path)
    exact_hits, hash_hits, pending_unique = _count_pending_unique(docs, cfg.shared_cache_path)
    print(
        f"[Pipeline:M2] 目标池 `{cfg.m2_pool}` 共 {len(docs):,} 篇 | 缓存命中 {exact_hits:,} | "
        f"预克隆同正文 {pre_cloned:,} | 待推理唯一正文 {pending_unique:,}",
        flush=True,
    )

    backend = cfg.m2_backend
    effective_backend = backend
    if backend == "auto":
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
        "seed_stats": seed_stats,
        "pre_cloned": pre_cloned,
        "pending_unique_initial": pending_unique,
    }

    if pending_unique > 0 and effective_backend != "skip":
        if effective_backend == "bailian-batch":
            batch_dir = m2_work_dir / "bailian_batch"
            api_key, _ = _resolve_dashscope_key(cfg)
            if not api_key:
                key_env = (cfg.m2_api_key_env or "DASHSCOPE_API_KEY").strip()
                raise RuntimeError(f"M2 百炼 Batch 后端需要 `{key_env}`（请填入项目根目录 `.env` 或临时环境变量）。")
            jobs_file = batch_dir / "batch_jobs.json"
            if not jobs_file.exists():
                prep = enrich_m2.export_batch_jsonl(
                    docs,
                    cfg.shared_cache_path,
                    batch_dir,
                    model=cfg.m2_model,
                    max_body_chars=cfg.m2_max_body_chars,
                    max_lines_per_file=cfg.m2_batch_max_lines,
                    max_tokens=cfg.m2_max_tokens,
                )
                m2_detail["batch_prepare"] = prep
                client = bailian_batch.BailianBatchClient(
                    api_key=api_key,
                    base_url=cfg.m2_base_url or bailian_batch.DEFAULT_BAILIAN_BASE,
                )
                sub = bailian_batch.submit_batch_directory(client, batch_dir, description_prefix=f"ccnu-{cfg.m2_pool}-{cfg.m2_model}")
                m2_detail["batch_submit"] = sub
            else:
                print(f"[Pipeline:M2] 检测到断点续传 Batch 任务文件 {jobs_file}，直接进入监听与回填阶段。", flush=True)
                client = bailian_batch.BailianBatchClient(
                    api_key=api_key,
                    base_url=cfg.m2_base_url or bailian_batch.DEFAULT_BAILIAN_BASE,
                )

            downloaded = bailian_batch.wait_and_download_results(
                client,
                batch_dir,
                poll_interval_s=cfg.m2_batch_poll_seconds,
                wait=True,
            )
            imp = enrich_m2.import_batch_results(docs, cfg.shared_cache_path, downloaded, default_model=cfg.m2_model)
            m2_detail["batch_import"] = imp

            # 自动捞回 Batch 瞬时 500 超时单条（低并发实时补跑）
            _, _, rem_after_batch = _count_pending_unique(docs, cfg.shared_cache_path)
            if 0 < rem_after_batch <= cfg.m2_auto_retry_limit:
                print(
                    f"[Pipeline:M2] Batch 完成后发现 {rem_after_batch} 条残余失败，自动低并发实时补跑 (workers={cfg.m2_auto_retry_workers})...",
                    flush=True,
                )
                rt_client = _resolve_cloud_client(cfg, "dashscope")
                _, retry_stats = enrich_m2.run_enrichment(
                    docs,
                    cfg.shared_cache_path,
                    rt_client,
                    workers=cfg.m2_auto_retry_workers,
                    max_body_chars=cfg.m2_max_body_chars,
                    progress_every=10,
                )
                m2_detail["auto_retry_stats"] = retry_stats

        elif effective_backend in ("dashscope", "deepseek", "openai"):
            rt_client = _resolve_cloud_client(cfg, effective_backend)
            _, rt_stats = enrich_m2.run_enrichment(
                docs,
                cfg.shared_cache_path,
                rt_client,
                workers=cfg.m2_realtime_workers,
                max_body_chars=cfg.m2_max_body_chars,
                progress_every=25,
            )
            m2_detail["realtime_stats"] = rt_stats
            # 若高并发仍有少量瞬时失败，自动降并发补跑一次
            _, _, rem = _count_pending_unique(docs, cfg.shared_cache_path)
            if 0 < rem <= min(50, cfg.m2_auto_retry_limit):
                print(f"[Pipeline:M2] 自动低并发复查剩余 {rem} 条失败文档...", flush=True)
                _, retry_stats = enrich_m2.run_enrichment(
                    docs,
                    cfg.shared_cache_path,
                    rt_client,
                    workers=min(3, cfg.m2_auto_retry_workers),
                    max_body_chars=cfg.m2_max_body_chars,
                    progress_every=10,
                )
                m2_detail["auto_retry_stats"] = retry_stats

        elif effective_backend == "ollama":
            with enrich_m2.managed_parallel_ollama(model=cfg.m2_model, num_parallel=min(4, cfg.m2_realtime_workers)) as purl:
                ol_client = enrich_m2.OllamaClient(model=cfg.m2_model, base_url=purl, num_predict=cfg.m2_max_tokens)
                ol_client.check_ready()
                _, ol_stats = enrich_m2.run_enrichment(
                    docs,
                    cfg.shared_cache_path,
                    ol_client,
                    workers=min(4, cfg.m2_realtime_workers),
                    max_body_chars=cfg.m2_max_body_chars,
                    progress_every=25,
                )
                m2_detail["ollama_stats"] = ol_stats
        else:
            raise ValueError(f"不支持的 m2_backend：{effective_backend}")

    print(f"[Pipeline:M2] 正在导出自包含交付包至 {delivery_dir} ...", flush=True)
    export_stats = enrich_m2.export_enriched_corpus(m1_dir, cfg.shared_cache_path, delivery_dir, model=cfg.m2_model)
    m2_detail["export_stats"] = export_stats
    return m2_detail


def run_pipeline(
    cfg: PipelineConfig,
    *,
    run_id: str | None = None,
    resume_dir: Path | None = None,
    reuse_snapshot: Path | None = None,
    dry_run: bool = False,
) -> dict:
    """执行端到端全自动知识库构建：支持断点续跑、缓存增量复用、原子发布 LATEST.json。"""
    repo_root = _TOOLS_DIR.parent
    loaded_dotenv_keys = load_dotenv_if_present(repo_root / ".env")

    as_of = cfg.as_of or datetime.now().strftime("%Y-%m-%d")
    if resume_dir is not None:
        release_dir = resume_dir.resolve()
        rid = release_dir.name
    else:
        rid = run_id or datetime.now().strftime("kb-%Y%m%d-%H%M%S")
        release_dir = (cfg.releases_root / rid).resolve()

    if dry_run:
        ds_key, ds_source = _resolve_dashscope_key(cfg)
        return {
            "dry_run": True,
            "run_id": rid,
            "release_dir": str(release_dir),
            "as_of": as_of,
            "db_path": str(cfg.db_path),
            "registry_path": str(cfg.registry_path),
            "shared_cache_path": str(cfg.shared_cache_path),
            "m2_backend": cfg.m2_backend,
            "m2_model": cfg.m2_model,
            "dotenv_loaded_keys": loaded_dotenv_keys,
            "dashscope_key_configured": bool(ds_key),
            "dashscope_key_source": ds_source,
            "active_crawler_pids": find_active_crawler_pids(),
            "run_wechat": cfg.run_wechat,
            "wechat_config_path": str(cfg.wechat_config_path),
        }

    release_dir.mkdir(parents=True, exist_ok=True)
    state_path = release_dir / "pipeline_state.json"
    state = _load_state(state_path, rid)
    stages = state["stages"]

    # Stage -1: 可选等待或执行上游采集
    if cfg.wait_for_crawl:
        wait_for_active_crawler(poll_seconds=cfg.crawl_poll_seconds)

    if cfg.run_crawl and not stages.get("crawl", {}).get("done"):
        crawl_cmd = [sys.executable, "-X", "utf8", "-u", str(_TOOLS_DIR / "ccnu_web_pilot.py"), "bfs", "--initial"]
        if cfg.crawl_attachments_only:
            crawl_cmd.append("--attachments-only")
        print(f"[Pipeline:Crawl] 启动采集：{' '.join(crawl_cmd)}", flush=True)
        subprocess.run(crawl_cmd, check=True, cwd=str(repo_root))
        stages["crawl"] = {"done": True, "completed_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        _save_state(state_path, state)

    if cfg.run_wechat and not stages.get("wechat", {}).get("done"):
        from ccnu_wechat_pilot import run_collection
        result = run_collection(cfg.wechat_config_path, db_override=cfg.db_path)
        stages["wechat"] = {"done": True, "stats": result,
                            "completed_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        _save_state(state_path, state)

    # Stage 0a: 冻结网页快照
    snap_dir = reuse_snapshot.resolve() if reuse_snapshot else (release_dir / "01_snapshot")
    if not stages.get("snapshot", {}).get("done"):
        if reuse_snapshot:
            snap_manifest, _ = snapshots.read_snapshot(snap_dir)
            print(f"[Pipeline:Snapshot] 复用已有冻结快照 {snap_dir}（{snap_manifest['document_count']:,} 篇）", flush=True)
        else:
            if snap_dir.exists():
                snap_manifest, _ = snapshots.read_snapshot(snap_dir)
            else:
                print(f"[Pipeline:Snapshot] 正在从 {cfg.db_path} 冻结网页快照...", flush=True)
                snap_manifest = snapshots.freeze(cfg.db_path, snap_dir)
        stages["snapshot"] = {
            "done": True,
            "dir": str(snap_dir),
            "document_count": snap_manifest["document_count"],
            "documents_sha256": snap_manifest["documents_sha256"],
        }
        _save_state(state_path, state)
    else:
        snap_dir = Path(stages["snapshot"]["dir"])

    # Stage 0b: 初期质量初筛闸门
    quality_dir = release_dir / "02_quality"
    if not stages.get("quality", {}).get("done"):
        if (quality_dir / "run.json").exists():
            q_summary = json.loads((quality_dir / "run.json").read_text(encoding="utf-8"))["summary"]
        else:
            print(f"[Pipeline:Quality] 执行网页数据质量初筛闸门（as_of={as_of}）...", flush=True)
            q_summary = quality_filter.run(
                snap_dir,
                quality_dir,
                db_path=cfg.db_path if cfg.db_path.exists() else None,
                as_of=as_of,
                seed=cfg.seed,
            )
        stages["quality"] = {"done": True, "dir": str(quality_dir), "summary": q_summary}
        _save_state(state_path, state)

    # Stage 0.5: 附件补救（ZIP/RAR/PPT 解压提取 + 扫描 PDF/图片云端 OCR，按 sha256 增量缓存）
    if cfg.enable_attachment_rescue and cfg.db_path.exists() and not stages.get("attachment_rescue", {}).get("done"):
        api_key, key_source = _resolve_dashscope_key(cfg)
        if api_key:
            print(f"[Pipeline:Rescue] 启动本地附件补救与视觉 OCR（密钥来源：{key_source}，缓存：{cfg.rescued_cache_path}）...", flush=True)
        else:
            print(
                f"[Pipeline:Rescue] 警告：未检测到 DASHSCOPE_API_KEY（.env 与环境变量均为空），"
                f"本次仅执行压缩包/PPT 本地提取并跳过云端 OCR（缓存：{cfg.rescued_cache_path}）...",
                flush=True,
            )
        rescue_stats = attachment_rescue.run_attachment_rescue(
            cfg.db_path,
            cfg.rescued_cache_path,
            api_key=api_key,
            ocr_model=cfg.ocr_model,
            ocr_base_url=cfg.m2_base_url or attachment_rescue.DEFAULT_OCR_BASE_URL,
            enable_ocr=bool(api_key),
            file_workers=cfg.ocr_file_workers,
            page_workers=cfg.ocr_page_workers,
            max_pdf_pages=cfg.ocr_max_pdf_pages,
        )
        stages["attachment_rescue"] = {"done": True, "stats": rescue_stats}
        _save_state(state_path, state)

    # Stage 1 (M1): 全库清洗修复、附件双向关联、版本链、四池分层、上下文切块与全局地图
    m1_dir = release_dir / "03_m1"
    if not stages.get("m1", {}).get("done"):
        if (m1_dir / "run.json").exists():
            m1_manifest = json.loads((m1_dir / "run.json").read_text(encoding="utf-8"))
        else:
            print(f"[Pipeline:M1] 正在构建 M1 数据层（合并网页与全部最新可读附件）...", flush=True)
            m1_manifest = builder.run_build(
                quality_dir,
                m1_dir,
                database=cfg.db_path if cfg.db_path.exists() else None,
                rescued_cache_path=cfg.rescued_cache_path if cfg.rescued_cache_path.exists() else None,
                registry_path=cfg.registry_path if cfg.registry_path and cfg.registry_path.exists() else None,
                as_of=as_of,
            )
        stages["m1"] = {
            "done": True,
            "dir": str(m1_dir),
            "totals": m1_manifest["totals"],
            "pool_counts": m1_manifest["pool_counts"],
        }
        _save_state(state_path, state)

    # Stage 2 (M2): 增量语义精加工与自包含导出
    m2_work_dir = release_dir / "04_m2"
    delivery_dir = release_dir / "05_delivery"
    if not stages.get("m2", {}).get("done"):
        m2_detail = _run_m2_stage(cfg, m1_dir, m2_work_dir, delivery_dir)
        stages["m2"] = {"done": True, "work_dir": str(m2_work_dir), "delivery_dir": str(delivery_dir), "detail": m2_detail}
        _save_state(state_path, state)

    # Stage 3 (M3): 黄金评测基准集 + SHA-256 刷新 + 端到端严格验收 + 报告与交接契约 + 原子更新 LATEST.json
    if not stages.get("m3", {}).get("done"):
        print(f"[Pipeline:M3] 生成 {cfg.eval_target_cases} 题黄金评测基准集并刷新全量 SHA-256...", flush=True)
        bench_summary = eval_m3.generate_golden_benchmark(
            delivery_dir,
            seed=cfg.seed,
            target_count=cfg.eval_target_cases,
        )
        file_hashes = eval_m3.write_checksums(delivery_dir)
        verify_report = eval_m3.verify_delivery(
            delivery_dir,
            max_chunk_chars=cfg.max_chunk_chars,
            min_m2_coverage_pct=cfg.min_m2_coverage_pct,
            strict=True,
        )
        manifest = json.loads((delivery_dir / "kb_catalog/kb_manifest.json").read_text(encoding="utf-8"))

        audit_md = eval_m3.render_pipeline_audit_report(
            delivery_dir,
            cfg.shared_cache_path,
            verify_report,
            bench_summary,
            run_id=rid,
            model=cfg.m2_model,
            file_hashes=file_hashes,
        )
        handoff_md = eval_m3.render_handoff_contract(manifest, verify_report, bench_summary)

        (delivery_dir / "pipeline_audit_report.md").write_text(audit_md, encoding="utf-8", newline="\n")
        (delivery_dir / "DATA_LAYER_HANDOFF.md").write_text(handoff_md, encoding="utf-8", newline="\n")
        (delivery_dir / "verify_report.json").write_text(
            json.dumps(verify_report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        if cfg.reports_mirror_dir is not None:
            cfg.reports_mirror_dir.mkdir(parents=True, exist_ok=True)
            (cfg.reports_mirror_dir / f"ccnu-kb-release-{rid}.md").write_text(audit_md, encoding="utf-8", newline="\n")

        # 原子更新 LATEST.json 指向已通过严格验收的交付目录
        cfg.latest_pointer.parent.mkdir(parents=True, exist_ok=True)
        latest_obj = {
            "schema_version": 1,
            "run_id": rid,
            "as_of": as_of,
            "published_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "release_dir": str(release_dir),
            "delivery_dir": str(delivery_dir),
            "documents_count": verify_report["documents_count"],
            "chunks_count": verify_report["chunks_count"],
            "m2_coverage_pct": verify_report["m2_coverage_pct"],
            "benchmark_cases": bench_summary["total_cases"],
            "verified_ok": verify_report["ok"],
        }
        tmp_latest = cfg.latest_pointer.with_suffix(".json.tmp")
        tmp_latest.write_text(json.dumps(latest_obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
        tmp_latest.replace(cfg.latest_pointer)

        stages["m3"] = {
            "done": True,
            "verify_report": verify_report,
            "benchmark_summary": bench_summary,
            "latest_pointer": str(cfg.latest_pointer),
        }
        _save_state(state_path, state)

    return state
