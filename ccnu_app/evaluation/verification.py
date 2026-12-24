"""交付文件、文档和切块一致性验收，供流水线和独立 CLI 共用。"""

from __future__ import annotations

import gzip
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from ccnu_app.core.artifacts import sha256_file
from ccnu_app.models import VALID_POOLS
from ccnu_app.processing import catalog

VALID_VISIBILITIES = ("public", "public_isolated", "project")

_REQUIRED_CATALOG_FILES = (
    "kb_catalog/kb_manifest.json",
    "kb_catalog/sources_catalog.json",
    "kb_catalog/coverage_gaps.json",
    "kb_catalog/topics_catalog.json",
)


def _required_files(delivery_dir: Path) -> list[str]:
    """固定核心清单，公众号增量包还要包含账号目录，避免空清单通过验收。"""
    files = ["documents.jsonl.gz", "chunks.jsonl.gz", *_REQUIRED_CATALOG_FILES, "eval/golden_benchmark.jsonl"]
    manifest = delivery_dir / "kb_catalog/kb_manifest.json"
    if (delivery_dir / "kb_catalog/wechat_accounts_catalog.json").is_file() or (
        manifest.is_file() and "wechat_accounts_catalog" in json.loads(manifest.read_text(encoding="utf-8"))
    ):
        files.append("kb_catalog/wechat_accounts_catalog.json")
    return files


def write_checksums(delivery_dir: Path) -> dict[str, tuple[int, str]]:
    """计算并写出交付目录下全部核心文件的 checksums.sha256。"""
    targets = [delivery_dir / rel for rel in _required_files(delivery_dir)]

    hashes: dict[str, tuple[int, str]] = {}
    lines: list[str] = []
    for path in targets:
        if not path.exists():
            continue
        rel = path.relative_to(delivery_dir).as_posix()
        digest = sha256_file(path)
        hashes[rel] = (path.stat().st_size, digest)
        lines.append(f"{digest}  {rel}")
    (delivery_dir / "checksums.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return hashes


def verify_delivery(
    delivery_dir: Path,
    *,
    max_chunk_chars: int = 1200,
    min_m2_coverage_pct: float = 95.0,
    strict: bool = True,
    incremental: bool = False,
) -> dict:
    """对最终自包含交付包执行端到端完整性、Schema、切块上限、权限字段与 SHA-256 验收。"""
    errors: list[str] = []
    warnings: list[str] = []

    required = [*_required_files(delivery_dir), "checksums.sha256"]
    if incremental:
        # 一批变更只验收内容、权限和切块。评测题需在显式评测时针对全库生成。
        required.remove("eval/golden_benchmark.jsonl")
    for rel in required:
        if not (delivery_dir / rel).is_file():
            errors.append(f"缺少必备交付文件：{rel}")
    if errors:
        result = {"ok": False, "errors": errors, "warnings": warnings}
        if strict:
            raise ValueError("M3 交付验收失败：" + "；".join(errors))
        return result

    # 1. 校验 checksums.sha256
    checksum_checked = 0
    listed: set[str] = set()
    for raw_line in (delivery_dir / "checksums.sha256").read_text(encoding="utf-8").splitlines():
        s = raw_line.strip()
        if not s:
            continue
        parts = s.split(None, 1)
        if len(parts) != 2:
            errors.append(f"checksums.sha256 格式非法：{s}")
            continue
        expected_hash, rel_path = parts[0], parts[1].strip()
        if rel_path in listed or rel_path not in required[:-1] or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
            errors.append(f"校验项重复、文件名未知或摘要格式错误：{rel_path}")
            continue
        listed.add(rel_path)
        target = delivery_dir / rel_path
        if not target.is_file():
            errors.append(f"checksums.sha256 引用的文件不存在：{rel_path}")
            continue
        actual_hash = sha256_file(target)
        if actual_hash != expected_hash:
            errors.append(f"SHA-256 校验失败：{rel_path}")
        else:
            checksum_checked += 1
    for rel in sorted(set(required[:-1]) - listed):
        errors.append(f"校验清单缺少必备文件：{rel}")

    # 2. 校验 4 个全局目录 JSON 可解析
    manifest = json.loads((delivery_dir / "kb_catalog/kb_manifest.json").read_text(encoding="utf-8"))
    sources_cat = json.loads((delivery_dir / "kb_catalog/sources_catalog.json").read_text(encoding="utf-8"))
    gaps_cat = json.loads((delivery_dir / "kb_catalog/coverage_gaps.json").read_text(encoding="utf-8"))
    topics_cat = json.loads((delivery_dir / "kb_catalog/topics_catalog.json").read_text(encoding="utf-8"))

    # 3. 逐行校验 documents.jsonl.gz
    doc_ids: set[str] = set()
    doc_visibility: dict[str, str] = {}
    pool_counts: Counter = Counter()
    summary_sources: Counter = Counter()
    enriched_docs = 0
    empty_title = 0
    empty_body = 0
    reference_parents: set[str] = set()
    webpages: dict[str, str] = {}
    attachment_parents: dict[str, tuple[str, str, str]] = {}
    reverse_links: dict[str, set[str]] = defaultdict(set)

    with gzip.open(delivery_dir / "documents.jsonl.gz", "rt", encoding="utf-8") as handle:
        for line in handle:
            doc = json.loads(line)
            did = doc.get("doc_id") or ""
            if not did:
                errors.append("存在缺失 doc_id 的文档记录")
                continue
            if did in doc_ids:
                errors.append(f"存在重复 doc_id：{did}")
            doc_ids.add(did)
            searchable = doc.get("retrieval_enabled", True)
            if searchable is False:
                reference_parents.add(did)
                if doc.get("doc_type") == "attachment" or not doc.get("url"):
                    errors.append(f"溯源父页 {did} 缺少网址或文档类型非法")
            elif searchable is not True:
                errors.append(f"文档 {did} 的 retrieval_enabled 必须为布尔值")
            # 所有导出都必须校验双向引用，清单缺字段也不能跳过断链检查。
            if doc.get("doc_type") == "attachment":
                attachment_parents[did] = (doc.get("parent_doc_id") or "", doc.get("parent_url") or "", doc.get("quality_decision", ""))
            else:
                webpages[did] = doc.get("url") or ""
                for link in doc.get("attachments", []):
                    if aid := link.get("attachment_doc_id"):
                        reverse_links[aid].add(did)
            vis = doc.get("visibility", "")
            if vis not in VALID_VISIBILITIES:
                errors.append(f"文档 {did} 存在非法 visibility：{vis}")
            doc_visibility[did] = vis
            pool = doc.get("knowledge_pool", "")
            if pool not in VALID_POOLS:
                errors.append(f"文档 {did} 存在非法 knowledge_pool：{pool}")
            pool_counts[pool] += 1
            src = doc.get("summary_source", "")
            summary_sources[src] += 1
            if searchable and (src.startswith("llm:") or src.startswith("ollama:")):
                enriched_docs += 1
            if not (doc.get("title_normalized") or doc.get("title_clean") or "").strip():
                empty_title += 1
            if searchable and not (doc.get("body_clean") or "").strip():
                empty_body += 1

    expected_docs = int((manifest.get("totals") or {}).get("documents") or 0)
    if expected_docs <= 0 or len(doc_ids) != expected_docs:
        errors.append(f"文档计数与 kb_manifest.json 不一致：实际 {len(doc_ids)} != 清单 {expected_docs}")
    if empty_title:
        warnings.append(f"存在 {empty_title} 篇空标题文档")
    if empty_body:
        errors.append(f"存在 {empty_body} 篇空正文文档")

    searchable_count = len(doc_ids) - len(reference_parents)
    coverage_pct = round(100.0 * enriched_docs / searchable_count, 3) if searchable_count else 0.0
    relation_counts = catalog.count_relation_issues(webpages, attachment_parents, reverse_links)
    if relation_counts["unresolved"]:
        warnings.append(f"有 {relation_counts['unresolved']} 份附件缺少可核实父页，已标记 orphan_parent")
    for field, description in (("missing", "缺少父 ID"), ("invalid_parent", "父 ID 或父 URL 无效"),
                               ("invalid_backlink", "反向附件链接不匹配")):
        if relation_counts[field]:
            errors.append(f"附件关系验收发现 {relation_counts[field]} 处{description}")
    if min_m2_coverage_pct > 0 and enriched_docs * 100 < min_m2_coverage_pct * searchable_count:
        errors.append(f"M2 精加工覆盖率 {coverage_pct}% 低于目标阈值 {min_m2_coverage_pct}%")

    # 4. 逐行校验 chunks.jsonl.gz
    pending_docs = doc_ids - reference_parents
    chunk_count = 0
    orphan_chunks = 0
    oversize_chunks = 0
    max_text_len = 0
    vis_mismatch = 0
    missing_header = 0
    chunks_with_tags = 0
    reference_chunks = 0
    mismatched_parent_chunks = 0

    with gzip.open(delivery_dir / "chunks.jsonl.gz", "rt", encoding="utf-8") as handle:
        for line in handle:
            ch = json.loads(line)
            chunk_count += 1
            did = ch.get("doc_id", "")
            if did not in doc_ids:
                orphan_chunks += 1
            elif ch.get("visibility") != doc_visibility.get(did):
                vis_mismatch += 1
            pending_docs.discard(did)
            reference_chunks += did in reference_parents
            if did in attachment_parents and ch.get("parent_doc_id") != attachment_parents[did][0]:
                mismatched_parent_chunks += 1
            tlen = len(ch.get("text") or "")
            if tlen > max_text_len:
                max_text_len = tlen
            if tlen > max_chunk_chars:
                oversize_chunks += 1
            if not str(ch.get("embed_text") or "").startswith("["):
                missing_header += 1
            if ch.get("topic_tags"):
                chunks_with_tags += 1

    expected_chunks = int((manifest.get("totals") or {}).get("chunks") or 0)
    if expected_chunks <= 0 or chunk_count != expected_chunks:
        errors.append(f"切块计数与 kb_manifest.json 不一致：实际 {chunk_count} != 清单 {expected_chunks}")
    if pending_docs:
        errors.append(f"存在 {len(pending_docs)} 篇可检索文档没有切块")
    if orphan_chunks:
        errors.append(f"存在 {orphan_chunks} 个孤儿切块（doc_id 不在 documents.jsonl.gz 中）")
    if reference_chunks:
        errors.append(f"存在 {reference_chunks} 个不应进入检索的溯源父页切块")
    if mismatched_parent_chunks:
        errors.append(f"存在 {mismatched_parent_chunks} 个切块的 parent_doc_id 与附件主表不一致")
    if vis_mismatch:
        errors.append(f"存在 {vis_mismatch} 个切块 visibility 与父文档不一致")
    if oversize_chunks:
        errors.append(f"存在 {oversize_chunks} 个切块正文超过 {max_chunk_chars} 字（最大 {max_text_len} 字）")
    if missing_header:
        errors.append(f"存在 {missing_header} 个切块缺少上下文头")

    report = {
        "ok": len(errors) == 0,
        "verified_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "delivery_dir": str(delivery_dir.resolve()),
        "checksum_files_verified": checksum_checked,
        "documents_count": len(doc_ids),
        "reference_parents": len(reference_parents),
        "attachment_relations": relation_counts,
        "enriched_docs": enriched_docs,
        "m2_coverage_pct": coverage_pct,
        "summary_sources": dict(summary_sources),
        "pool_counts": dict(pool_counts),
        "chunks_count": chunk_count,
        "chunks_with_tags": chunks_with_tags,
        "max_chunk_text_chars": max_text_len,
        "catalog_summary": {
            "stage": manifest.get("stage"),
            "sources_count": len(sources_cat.get("sources") or []),
            "paused_hosts_count": len(gaps_cat.get("paused_hosts") or []),
            "top_topics_count": len(topics_cat.get("top_topics") or []),
        },
        "errors": errors,
        "warnings": warnings,
    }
    if strict and errors:
        raise ValueError("M3 交付验收失败：" + "；".join(errors))
    return report
