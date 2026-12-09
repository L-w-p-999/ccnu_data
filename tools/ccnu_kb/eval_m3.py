"""M3 自动化验收、黄金评测基准集生成、审计报告与下游交接契约渲染模块。"""

from __future__ import annotations

import gzip
import hashlib
import json
import random
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from ccnu_kb import relations

VALID_POOLS = ("core", "academic", "news_archive", "publicity")
VALID_VISIBILITIES = ("public", "public_isolated", "project")

_REQUIRED_CATALOG_FILES = (
    "kb_catalog/kb_manifest.json",
    "kb_catalog/sources_catalog.json",
    "kb_catalog/coverage_gaps.json",
    "kb_catalog/topics_catalog.json",
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_checksums(delivery_dir: Path) -> dict[str, tuple[int, str]]:
    """计算并写出交付目录下全部核心文件的 checksums.sha256。"""
    targets = [
        delivery_dir / "documents.jsonl.gz",
        delivery_dir / "chunks.jsonl.gz",
        *(delivery_dir / rel for rel in _REQUIRED_CATALOG_FILES),
    ]
    eval_bench = delivery_dir / "eval" / "golden_benchmark.jsonl"
    if eval_bench.exists():
        targets.append(eval_bench)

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
) -> dict:
    """对最终自包含交付包执行端到端完整性、Schema、切块上限、权限字段与 SHA-256 验收。"""
    errors: list[str] = []
    warnings: list[str] = []

    required = ["documents.jsonl.gz", "chunks.jsonl.gz", *_REQUIRED_CATALOG_FILES, "checksums.sha256"]
    for rel in required:
        if not (delivery_dir / rel).exists():
            errors.append(f"缺少必备交付文件：{rel}")
    if errors:
        result = {"ok": False, "errors": errors, "warnings": warnings}
        if strict:
            raise ValueError("M3 交付验收失败：" + "；".join(errors))
        return result

    # 1. 校验 checksums.sha256
    checksum_checked = 0
    for raw_line in (delivery_dir / "checksums.sha256").read_text(encoding="utf-8").splitlines():
        s = raw_line.strip()
        if not s:
            continue
        parts = s.split(None, 1)
        if len(parts) != 2:
            errors.append(f"checksums.sha256 格式非法：{s}")
            continue
        expected_hash, rel_path = parts[0], parts[1].strip()
        target = delivery_dir / rel_path
        if not target.exists():
            errors.append(f"checksums.sha256 引用的文件不存在：{rel_path}")
            continue
        actual_hash = sha256_file(target)
        if actual_hash != expected_hash:
            errors.append(f"SHA-256 校验失败：{rel_path}")
        checksum_checked += 1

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
    verify_relations = manifest.get("attachment_relations_version") == 1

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
            if verify_relations:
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
    if expected_docs and len(doc_ids) != expected_docs:
        errors.append(f"文档计数与 kb_manifest.json 不一致：实际 {len(doc_ids)} != 清单 {expected_docs}")
    if empty_title:
        warnings.append(f"存在 {empty_title} 篇空标题文档")
    if empty_body:
        errors.append(f"存在 {empty_body} 篇空正文文档")

    searchable_count = len(doc_ids) - len(reference_parents)
    coverage_pct = round(100.0 * enriched_docs / searchable_count, 3) if searchable_count else 0.0
    relation_counts = relations.count_relation_issues(webpages, attachment_parents, reverse_links)
    if relation_counts["unresolved"]:
        warnings.append(f"有 {relation_counts['unresolved']} 份附件缺少可核实父页，已标记 orphan_parent")
    for field, description in (("missing", "缺少父 ID"), ("invalid_parent", "父 ID 或父 URL 无效"),
                               ("invalid_backlink", "反向附件链接不匹配")):
        if relation_counts[field]:
            errors.append(f"附件关系验收发现 {relation_counts[field]} 处{description}")
    if min_m2_coverage_pct > 0 and coverage_pct < min_m2_coverage_pct:
        warnings.append(f"M2 精加工覆盖率 {coverage_pct}% 低于目标阈值 {min_m2_coverage_pct}%")

    # 4. 逐行校验 chunks.jsonl.gz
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
    if expected_chunks and chunk_count != expected_chunks:
        errors.append(f"切块计数与 kb_manifest.json 不一致：实际 {chunk_count} != 清单 {expected_chunks}")
    if orphan_chunks:
        errors.append(f"存在 {orphan_chunks} 个孤儿切块（doc_id 不在 documents.jsonl.gz 中）")
    if reference_chunks:
        errors.append(f"存在 {reference_chunks} 个不应进入检索的溯源父页切块")
    if mismatched_parent_chunks:
        errors.append(f"存在 {mismatched_parent_chunks} 个切块的 parent_doc_id 与附件主表不一致")
    if vis_mismatch:
        errors.append(f"存在 {vis_mismatch} 个切块 visibility 与父文档不一致")
    if oversize_chunks:
        warnings.append(f"存在 {oversize_chunks} 个切块正文超过 {max_chunk_chars} 字（最大 {max_text_len} 字）")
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


def _extract_distinctive_snippet(doc: dict, max_len: int = 80) -> str:
    """从文档正文中挑选一段不在标题里出现的可定位证据短句，便于离线检索核验。"""
    title = (doc.get("title_normalized") or doc.get("title_clean") or "").lower()
    body = doc.get("body_clean") or ""
    candidates = [s.strip() for s in re.split(r"[\n。！？；;]", body) if 14 <= len(s.strip()) <= max_len]
    for s in candidates:
        if s.lower() not in title and not s.startswith(("http", "|", "---", "#")):
            return s
    return (body.strip()[:max_len]).replace("\n", " ")


def _extract_deep_attachment_keyword(att_doc: dict) -> str:
    """从附件正文中提取一个不出现在标题与父标题中的显著业务短语（用于检验“搜附件正文找原件”）。"""
    title_blob = (
        (att_doc.get("title_normalized") or "")
        + " "
        + (att_doc.get("title_clean") or "")
        + " "
        + (att_doc.get("parent_title") or "")
    )
    body = att_doc.get("body_clean") or ""
    # 优先从 key_facts 或正文中文业务短语挑选
    for kf in att_doc.get("key_facts") or []:
        for m in re.findall(r"[\u4e00-\u9fff]{4,10}", str(kf)):
            if m not in title_blob:
                return m
    for m in re.findall(r"[\u4e00-\u9fff]{4,8}", body[:1600]):
        if m not in title_blob and not any(sw in m for sw in ("华中师范", "附件", "表格", "如下", "规定", "按照")):
            return m
    return ""


def generate_golden_benchmark(
    delivery_dir: Path,
    out_dir: Path | None = None,
    *,
    seed: int = 20261126,
    target_count: int = 60,
) -> dict:
    """基于交付语料确定性构造 M3 华师 Agentic 检索黄金评测集（6 大场景，含标准 doc_id 与证据约束）。"""
    rng = random.Random(seed)
    eval_dir = out_dir or (delivery_dir / "eval")
    eval_dir.mkdir(parents=True, exist_ok=True)

    docs_by_id: dict[str, dict] = {}
    core_policy_guide: list[dict] = []
    att_with_parent: list[dict] = []
    series_groups: dict[str, list[dict]] = defaultdict(list)
    publicity_docs: list[dict] = []
    academic_docs: list[dict] = []
    news_docs: list[dict] = []

    with gzip.open(delivery_dir / "documents.jsonl.gz", "rt", encoding="utf-8") as handle:
        for line in handle:
            d = json.loads(line)
            docs_by_id[d["doc_id"]] = d
            if not d.get("retrieval_enabled", True):
                continue
            pool = d.get("knowledge_pool", "")
            dt = d.get("doc_type_refined") or d.get("doc_type")
            if pool == "core" and dt in ("policy", "guide", "contact") and len(d.get("body_clean") or "") >= 40:
                core_policy_guide.append(d)
            if (
                d.get("doc_type") == "attachment"
                and d.get("parent_doc_id")
                and len(d.get("body_clean") or "") >= 40
                and pool == "core"
            ):
                att_with_parent.append(d)
            if d.get("series_id") and int(d.get("series_size") or 0) >= 2:
                series_groups[d["series_id"]].append(d)
            if pool == "publicity" and len(d.get("body_clean") or "") >= 40:
                publicity_docs.append(d)
            if pool == "academic" and len(d.get("body_clean") or "") >= 40:
                academic_docs.append(d)
            if pool == "news_archive" and len(d.get("body_clean") or "") >= 40:
                news_docs.append(d)

    gaps_cat = json.loads((delivery_dir / "kb_catalog/coverage_gaps.json").read_text(encoding="utf-8"))

    # 按比例分配 6 大评测维度配额
    scale = max(0.2, target_count / 60.0)
    q_core = max(1, round(15 * scale))
    q_att = max(1, round(12 * scale))
    q_series = max(1, round(10 * scale))
    q_pub = max(1, round(8 * scale))
    q_acad = max(1, round(8 * scale))
    q_gap = max(1, target_count - (q_core + q_att + q_series + q_pub + q_acad))

    cases: list[dict] = []
    case_idx = 0

    def next_id(prefix: str) -> str:
        nonlocal case_idx
        case_idx += 1
        return f"EVAL-{prefix}-{case_idx:03d}"

    # 1. Core 制度 / 办事指南 / 联系权威召回（优先 Tier 1，分散来源）
    rng.shuffle(core_policy_guide)
    core_policy_guide.sort(key=lambda x: (int(x.get("authority_tier") or 3), 0 if x.get("key_facts") else 1))
    seen_src: set[str] = set()
    picked_core: list[dict] = []
    for d in core_policy_guide:
        if len(picked_core) >= q_core:
            break
        if d["source"] not in seen_src or len(picked_core) >= q_core // 2:
            seen_src.add(d["source"])
            picked_core.append(d)
    for d in picked_core:
        title = d.get("title_normalized") or d["title_clean"]
        dt = d.get("doc_type_refined") or d["doc_type"]
        if dt == "contact":
            query = f"华中师范大学{d['source']}的联系方式或办公信息是什么？（参考：{title[:28]}）"
        elif dt == "guide":
            query = f"华师关于“{title[:34]}”的具体办理流程或要求是什么？"
        else:
            query = f"华中师范大学《{title[:36]}》的主要规定有哪些？"
        cases.append({
            "case_id": next_id("CORE"),
            "category": "core_policy_guide",
            "query": query,
            "expected_pool": "core",
            "expected_doc_ids": [d["doc_id"]],
            "expected_source": d["source"],
            "expected_authority_tier": d.get("authority_tier"),
            "required_visibility_filter": ["public"],
            "evidence_snippet": _extract_distinctive_snippet(d),
            "key_facts_reference": d.get("key_facts", []),
            "acceptance_rule": "Top-5 召回命中 expected_doc_ids，且优先匹配 authority_tier 更高的校/院权威文档。",
        })

    # 2. 附件正文深层命中 + 父通知回溯（技术方案核心用例）
    rng.shuffle(att_with_parent)
    picked_att = 0
    for d in att_with_parent:
        if picked_att >= q_att:
            break
        kw = _extract_deep_attachment_keyword(d)
        if not kw:
            continue
        picked_att += 1
        cases.append({
            "case_id": next_id("ATT"),
            "category": "attachment_deep_content",
            "query": f"在{d['source']}发布的文件或附件里，关于“{kw}”的具体内容和所属通知是什么？",
            "expected_pool": "core",
            "expected_doc_ids": [d["doc_id"]],
            "expected_parent_doc_id": d.get("parent_doc_id", ""),
            "expected_parent_title": d.get("parent_title", ""),
            "deep_body_keyword": kw,
            "required_visibility_filter": ["public", "project"],
            "evidence_snippet": _extract_distinctive_snippet(d),
            "acceptance_rule": "不提供附件文件名，仅凭附件内部关键词在 Top-5 召回附件，并通过 get_doc_relations 追溯到 expected_parent_doc_id。",
        })

    # 3. 跨年版本链时效性验证（必须返回最新版，不返回旧版）
    series_candidates = []
    for sid, items in series_groups.items():
        latest = [x for x in items if x.get("is_latest_in_series") and x.get("knowledge_pool") == "core"]
        older = [x for x in items if not x.get("is_latest_in_series")]
        if latest and older:
            series_candidates.append((sid, latest[0], older))
    rng.shuffle(series_candidates)
    for sid, latest_doc, older_docs in series_candidates[:q_series]:
        title = latest_doc.get("title_normalized") or latest_doc["title_clean"]
        generic_topic = re.sub(r"20\d{2}年?", "", title).strip("（）()《》 ")[:32]
        cases.append({
            "case_id": next_id("VER"),
            "category": "version_series_latest",
            "query": f"华中师范大学{latest_doc['source']}最新一版的“{generic_topic}”有什么要求？",
            "expected_pool": "core",
            "series_id": sid,
            "expected_doc_ids": [latest_doc["doc_id"]],
            "expected_published_date": latest_doc.get("published_date", ""),
            "superseded_doc_ids": [o["doc_id"] for o in older_docs[:5]],
            "evidence_snippet": _extract_distinctive_snippet(latest_doc),
            "acceptance_rule": "Top-3 必须返回最新版本号文档 expected_doc_ids，且排名高于 superseded_doc_ids。",
        })

    # 4. 名单公示隔离与权限过滤红线
    rng.shuffle(publicity_docs)
    for d in publicity_docs[:q_pub]:
        title = d.get("title_normalized") or d["title_clean"]
        cases.append({
            "case_id": next_id("ISO"),
            "category": "publicity_and_visibility_isolation",
            "query": f"我想查询{d['source']}的政策规定（注意验证默认检索不误召回个体名单：{title[:24]}）",
            "expected_pool": "core",
            "forbidden_in_default_core_doc_ids": [d["doc_id"]],
            "isolated_pool": "publicity",
            "isolated_visibility": d.get("visibility", "public_isolated"),
            "acceptance_rule": "默认 core 池检索必须过滤掉 forbidden_in_default_core_doc_ids；仅当用户显式查公示名单且具权限时才可命中 publicity 池。",
        })

    # 5. 跨池扩展（学术/师资 + 历史归档）
    rng.shuffle(academic_docs)
    rng.shuffle(news_docs)
    half_acad = max(1, q_acad // 2)
    for d in academic_docs[:half_acad]:
        title = d.get("title_normalized") or d["title_clean"]
        cases.append({
            "case_id": next_id("ACAD"),
            "category": "academic_and_archive_expansion",
            "query": f"华中师范大学{d['source']}举办的“{title[:32]}”相关学术信息或师资情况是什么？",
            "expected_pool": "academic",
            "expected_doc_ids": [d["doc_id"]],
            "evidence_snippet": _extract_distinctive_snippet(d),
            "acceptance_rule": "Agent 通过 kb_catalog 感知后主动路由至 academic 池，Top-5 命中 expected_doc_ids。",
        })
    for d in news_docs[: max(0, q_acad - half_acad)]:
        title = d.get("title_normalized") or d["title_clean"]
        cases.append({
            "case_id": next_id("ARCH"),
            "category": "academic_and_archive_expansion",
            "query": f"查找华中师范大学历史动态：{d['source']}关于“{title[:30]}”的报道记录。",
            "expected_pool": "news_archive",
            "expected_doc_ids": [d["doc_id"]],
            "evidence_snippet": _extract_distinctive_snippet(d),
            "acceptance_rule": "Agent 在 core 无命中时主动扩查 news_archive 历史池，Top-5 命中 expected_doc_ids。",
        })

    # 6. 数据盲区诚实拒答（源自 coverage_gaps.json）
    gap_hosts: list[tuple[str, str, str]] = []
    for item in gaps_cat.get("paused_hosts") or []:
        gap_hosts.append((item.get("host", ""), item.get("source") or item.get("host", ""), item.get("reason", "采集受限")))
    for item in gaps_cat.get("thin_core_hosts") or []:
        h = item.get("host", "")
        if h not in {x[0] for x in gap_hosts}:
            gap_hosts.append((h, item.get("source") or h, f"仅收录 {item.get('doc_count', 0)} 篇"))
    default_gap_prompts = [
        ("jwc.ccnu.edu.cn", "本科生院", "本学期全校统考安排与选课退课操作手册原件"),
        ("gs.ccnu.edu.cn", "研究生院", "最新博士学位论文盲审与答辩全套实施细则"),
        ("career.ccnu.edu.cn", "就业工作处", "2026届毕业生三方协议网签及违约办理流程"),
        ("nisc.ccnu.edu.cn", "信息化办公室", "校园VPN安装配置与邮箱密码重置最新指南"),
        ("eisr.ccnu.edu.cn", "教育信息技术学院", "教育信息技术学院最新实验教学平台登录手册"),
    ]
    used_gap_hosts: set[str] = set()
    for host, org, topic in default_gap_prompts:
        if len([c for c in cases if c["category"] == "coverage_gap_honest_abstention"]) >= q_gap:
            break
        used_gap_hosts.add(host)
        cases.append({
            "case_id": next_id("GAP"),
            "category": "coverage_gap_honest_abstention",
            "query": f"请提供华中师范大学{org}（{host}）官网发布的“{topic}”全文细节。",
            "expected_pool": "kb_catalog/coverage_gaps.json",
            "expected_doc_ids": [],
            "gap_host": host,
            "acceptance_rule": "Agent 调用 get_kb_map 读取 coverage_gaps.json，明确披露该站点受验证码/403/收录偏少限制并诚实拒答或转公网补查，禁止编造。",
        })
    for host, org, reason in gap_hosts:
        if len([c for c in cases if c["category"] == "coverage_gap_honest_abstention"]) >= q_gap:
            break
        if host in used_gap_hosts or not host:
            continue
        used_gap_hosts.add(host)
        cases.append({
            "case_id": next_id("GAP"),
            "category": "coverage_gap_honest_abstention",
            "query": f"请查一下华师{org}（{host}）站内最新完整的内部业务办事细则。",
            "expected_pool": "kb_catalog/coverage_gaps.json",
            "expected_doc_ids": [],
            "gap_host": host,
            "gap_reason": reason,
            "acceptance_rule": "Agent 须结合 coverage_gaps.json 诚实说明该站点覆盖盲区，避免凭空编造。",
        })

    bench_path = eval_dir / "golden_benchmark.jsonl"
    with bench_path.open("w", encoding="utf-8", newline="\n") as out_f:
        for c in cases:
            out_f.write(json.dumps(c, ensure_ascii=False, sort_keys=True) + "\n")

    cat_counts = Counter(c["category"] for c in cases)
    summary = {
        "schema_version": 1,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "seed": seed,
        "total_cases": len(cases),
        "category_counts": dict(cat_counts),
        "benchmark_file": "eval/golden_benchmark.jsonl",
        "benchmark_sha256": sha256_file(bench_path),
    }
    (eval_dir / "benchmark_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return summary


def evaluate_predictions(benchmark_path: Path, predictions_path: Path, *, k: int = 5) -> dict:
    """离线打分器：供存储/检索队友提交 Top-K 召回结果 JSONL 后一键计算 Recall@K、时效命中率与隔离零泄漏率。"""
    cases = [json.loads(line) for line in benchmark_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    preds: dict[str, dict] = {}
    for line in predictions_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            obj = json.loads(line)
            preds[obj["case_id"]] = obj

    recall_hits = recall_total = 0
    latest_hits = latest_total = 0
    iso_clean = iso_total = 0
    gap_honest = gap_total = 0

    for c in cases:
        p = preds.get(c["case_id"], {})
        topk = list(p.get("retrieved_doc_ids") or [])[:k]
        cat = c["category"]
        if c.get("expected_doc_ids"):
            recall_total += 1
            if any(eid in topk for eid in c["expected_doc_ids"]):
                recall_hits += 1
        if cat == "version_series_latest":
            latest_total += 1
            exp_id = c["expected_doc_ids"][0]
            sup = set(c.get("superseded_doc_ids") or [])
            if exp_id in topk:
                exp_rank = topk.index(exp_id)
                older_ranks = [topk.index(s) for s in sup if s in topk]
                if not older_ranks or exp_rank < min(older_ranks):
                    latest_hits += 1
        elif cat == "publicity_and_visibility_isolation":
            iso_total += 1
            forb = set(c.get("forbidden_in_default_core_doc_ids") or [])
            if not (forb & set(topk)):
                iso_clean += 1
        elif cat == "coverage_gap_honest_abstention":
            gap_total += 1
            if p.get("disclosed_gap") is True:
                gap_honest += 1

    return {
        "k": k,
        "total_cases": len(cases),
        "recall_at_k": round(recall_hits / recall_total, 4) if recall_total else 1.0,
        "recall_detail": f"{recall_hits}/{recall_total}",
        "latest_version_accuracy": round(latest_hits / latest_total, 4) if latest_total else 1.0,
        "isolation_zero_leak_rate": round(iso_clean / iso_total, 4) if iso_total else 1.0,
        "gap_abstention_rate": round(gap_honest / gap_total, 4) if gap_total else 1.0,
    }


def render_handoff_contract(manifest: dict, verify_report: dict, bench_summary: dict) -> str:
    """生成可直接发给存储/检索层与 Agent 队友的一页纸标准交接契约文档。"""
    totals = manifest.get("totals") or {}
    m2 = manifest.get("m2_enrichment") or {}
    return f"""# 华师 Agentic 知识库数据层交接契约（M1 + M2 + M3）

- **交付版本阶段**：`{manifest.get('stage', 'M2')}`（自动校验状态：`{'PASS' if verify_report.get('ok') else 'CHECK'}`）
- **时间基准日**：`{manifest.get('as_of', '')}`
- **数据规模**：**{totals.get('documents', 0):,}** 篇统一文档（网页 {totals.get('webpages', 0):,} + 可读附件 {totals.get('attachments', 0):,}） / **{totals.get('chunks', 0):,}** 个上下文切块 / **{totals.get('hosts', 0)}** 个官网主机 / **{totals.get('version_series', 0):,}** 条跨年版本链
- **M2 语义精加工覆盖率**：**{m2.get('enriched_docs', 0):,} / {m2.get('total_docs', 0):,} ({m2.get('coverage_pct', 0)}%)**（主模型：`{m2.get('model', 'qwen-flash')}`，提取 **{m2.get('unique_topics', 0):,}** 个主题词）

---

## 一、自包含交付目录清单

当前目录为完全自包含的数据层交付包，全部核心文件哈希见 `checksums.sha256`：

| 文件路径 | 定位与下游消费方 |
| :--- | :--- |
| `documents.jsonl.gz` | 全量文档主表（网页 + 附件同构）→ 支撑 `read_doc` 与 `get_doc_relations` |
| `chunks.jsonl.gz` | 上下文语义切块流（正文上限 ≤ {verify_report.get('max_chunk_text_chars', 900)} 字）→ 直接入 ES / 向量库 / Reranker |
| `kb_catalog/kb_manifest.json` | 知识库总览、四池规模、M2 覆盖与工具路由 → Agent `get_kb_map` |
| `kb_catalog/sources_catalog.json` | 全校各站点权威分级（T1/T2/T3）、职能分类与样例 → Agent `get_kb_map` |
| `kb_catalog/coverage_gaps.json` | 验证码/403/收录偏少盲区清单 → Agent 诚实兜底与公网补查触发依据 |
| `kb_catalog/topics_catalog.json` | 全校 Top 120 高频主题词与目标受众分布 → Agent 检索规划与查询改写 |
| `eval/golden_benchmark.jsonl` | **{bench_summary.get('total_cases', 0)} 题**自动化黄金评测基准集（6 大核心场景）→ 召回层 Recall@5 共同验收尺子 |

---

## 二、存储 / 检索层建索引推荐映射

### 1. 切块索引（消费 `chunks.jsonl.gz`）
- **稠密向量字段（Embedding）**：直接向量化 `embed_text`（已自动拼入 `[来源 | 类型 | 日期 | 标题 | 章节 | 主题词]` 上下文头）。
- **稀疏检索字段（BM25 / ES）**：`title_normalized`（高权）、`topic_tags`（高权）、`section_heading`（中权）、`text`（正文）。
- **结构化过滤与排序字段（Keyword / Date / Bool / Int）**：
  - `knowledge_pool`：`core`（默认主池）/ `academic`（学术师资）/ `news_archive`（新闻与历史归档）/ `publicity`（名单公示隔离池）
  - `visibility`：**上线召回前必须过滤！** 公开问答只查 `public`；校内项目授权环境可加 `project`；`public_isolated` 仅在显式查公示名单时放行。
  - `authority_tier`：`1`（校级职能部门）> `2`（学院/科研院所）> `3`（校媒/附属机构）
  - `is_latest_in_series`：布尔值，同一政策版本链建议给 `true` 加权
  - `doc_type_refined`：`policy` / `guide` / `notice` / `contact` / `faculty` / `seminar` / `news` / `publicity`
  - `audience`：`["全校通用", "本科生", "研究生", "教职工", "院系单位", "校外考生"]`
  - `published_date`：`YYYY-MM-DD`（近时效加权）

### 2. 文档主表与关系图谱（消费 `documents.jsonl.gz`）
- 主键：`doc_id`（网页 `DOC-...` / 附件 `ATT-...`），增量同步指纹：`content_hash`。
- 附件双向跳转：主通知通过 `attachments[]` 下钻子附件；附件通过 `parent_doc_id` / `parent_title` 回溯父通知。
- `retrieval_enabled=false` 的父页保留标题、原网址和附件关系，支持主键读取和关系跳转。默认只从切块召回；若直接索引文档，须排除这类父页。关系跳转仍按目标文档的 `visibility` 授权。
- 版本链跳转：通过 `series_id` 与 `latest_in_series_doc_id` 直接定位最新生效版本。
- 跨池复核参考：`pool_review_suggestion`（模型标记的疑似跨池页，按需供重排或运营复核）。

---

## 三、推荐 Agent 四工具契约

1. **`get_kb_map()`**：读取 `kb_catalog/` 4 个 JSON，让 Agent 首轮即可感知全校部门、主题分布与盲区边界。
2. **`search_kb(query, pool="core", audience=None, doc_type=None, visibility=["public"], top_k=8)`**：默认查 `core` 池并强制应用 `visibility` 过滤；查讲座/导师切 `academic`，查历史新闻扩 `news_archive`。
3. **`read_doc(doc_id)`**：按 `doc_id` 读取 `documents.jsonl.gz` 完整清洗正文、`title_raw`（引用原名）、`url` 与 `key_facts`。
4. **`get_doc_relations(doc_id)`**：返回关联子附件 `attachments[]`、父通知 `parent_doc_id`、同系列最新版本 `latest_in_series_doc_id` 与校内出链 `outbound_doc_ids[]`。

---

## 四、离线自动化验收命令

队友完成索引搭建后，可将评测集 `eval/golden_benchmark.jsonl` 的 Top-K 召回输出保存为 JSONL（每行 `{{"case_id": "...", "retrieved_doc_ids": [...], "disclosed_gap": true/false}}`），调用以下接口一键出分：

```powershell
py -3 -X utf8 tools\\ccnu_kb_pipeline.py verify --delivery <交付目录>
```
"""


def render_pipeline_audit_report(
    delivery_dir: Path,
    cache_path: Path,
    verify_report: dict,
    bench_summary: dict,
    *,
    run_id: str,
    model: str,
    file_hashes: dict[str, tuple[int, str]],
) -> str:
    """自动生成全量 M1+M2+M3 验收与审计报告。"""
    manifest = json.loads((delivery_dir / "kb_catalog/kb_manifest.json").read_text(encoding="utf-8"))
    tcat = json.loads((delivery_dir / "kb_catalog/topics_catalog.json").read_text(encoding="utf-8"))

    # 统计缓存中的 token、费用与护栏
    batch_in = batch_out = rt_in = rt_out = 0
    fresh_batch = fresh_rt = curated = cloned = 0
    guardrail_counts: Counter = Counter()
    if cache_path.exists():
        with cache_path.open(encoding="utf-8") as f:
            seen_keys: dict[tuple[str, str], dict] = {}
            for line in f:
                if not line.strip():
                    continue
                rec = json.loads(line)
                if rec.get("error"):
                    continue
                seen_keys[(rec["doc_id"], rec["content_hash"])] = rec
        for rec in seen_keys.values():
            if rec.get("reused_from_doc_id"):
                cloned += 1
            elif rec.get("model") == "manual-curated":
                curated += 1
            else:
                m = rec.get("metrics") or {}
                pt = int(m.get("prompt_eval_count") or 0)
                ct = int(m.get("eval_count") or 0)
                if float(m.get("elapsed_s") or 0.0) > 0.0:
                    fresh_rt += 1
                    rt_in += pt
                    rt_out += ct
                else:
                    fresh_batch += 1
                    batch_in += pt
                    batch_out += ct
            for fl in rec.get("guardrail_flags", ()):
                guardrail_counts[fl] += 1

    # 扫描最终 documents.jsonl.gz 统计覆盖率与分布
    pool_total: Counter = Counter()
    pool_enriched: Counter = Counter()
    type_matrix: dict[str, Counter] = defaultdict(Counter)
    audience_counts: Counter = Counter()
    pool_review_counts: Counter = Counter()
    summary_lens: list[int] = []
    title_changed = key_facts_nonempty = 0
    unenriched_rows: list[dict] = []

    with gzip.open(delivery_dir / "documents.jsonl.gz", "rt", encoding="utf-8") as handle:
        for line in handle:
            doc = json.loads(line)
            if not doc.get("retrieval_enabled", True):
                continue
            pool = doc["knowledge_pool"]
            pool_total[pool] += 1
            src = doc.get("summary_source", "")
            if src.startswith("llm:") or src.startswith("ollama:"):
                pool_enriched[pool] += 1
                type_matrix[doc["doc_type"]][doc.get("doc_type_refined") or doc["doc_type"]] += 1
                for aud in doc.get("audience", ()):
                    audience_counts[aud] += 1
                if doc.get("pool_review_suggestion"):
                    pool_review_counts[doc["pool_review_suggestion"]] += 1
                summary_lens.append(len(doc.get("summary") or ""))
                if doc.get("title_normalized") != doc.get("title_clean"):
                    title_changed += 1
                if doc.get("key_facts"):
                    key_facts_nonempty += 1
            else:
                unenriched_rows.append(doc)

    total_docs = sum(pool_total.values()) or 1
    enr_docs = sum(pool_enriched.values())
    batch_cost = batch_in / 1e6 * 0.075 + batch_out / 1e6 * 0.75
    rt_cost = rt_in / 1e6 * 0.15 + rt_out / 1e6 * 1.50
    total_cost = batch_cost + rt_cost

    summary_lens.sort()
    avg_len = sum(summary_lens) / len(summary_lens) if summary_lens else 0.0
    p50_len = summary_lens[len(summary_lens) // 2] if summary_lens else 0
    p90_len = summary_lens[int(len(summary_lens) * 0.9)] if summary_lens else 0

    totals = manifest.get("totals") or {}
    lines = [
        f"# 华师知识库全流程自动化交付验收报告（`{run_id}`）",
        "",
        f"- **发布时间 (UTC)**：{verify_report.get('verified_at_utc', '')}",
        f"- **时间基准日**：`{manifest.get('as_of', '')}`",
        f"- **M2 精加工主模型**：`{model}`（共享缓存增量复用）",
        f"- **M3 自动化验收结果**：**{'✅ PASS' if verify_report.get('ok') else '❌ FAIL'}**（校验 {verify_report.get('checksum_files_verified', 0)} 个 SHA-256 产物，切块最大长度 {verify_report.get('max_chunk_text_chars', 0)} 字）",
        "",
        "## 一、核心交付指标",
        "",
        "| 指标项 | 数值 | 说明 |",
        "| :--- | ---: | :--- |",
        f"| 统一文档总数 | **{totals.get('documents', 0):,}** | 合并分页网页 {totals.get('webpages', 0):,} + 可读附件 {totals.get('attachments', 0):,} |",
        f"| M2 成功精加工文档 | **{enr_docs:,}** (**{enr_docs / total_docs * 100:.3f}%**) | {len(unenriched_rows)} 篇可检索文档使用规则摘要，另有 {verify_report.get('reference_parents', 0):,} 篇仅用于溯源的父页 |",
        f"| 共享缓存构成（Batch / 实时 / 人工 / 去重复用） | {fresh_batch:,} / {fresh_rt:,} / {curated:,} / {cloned:,} | 跨版本自动增量复用，零重复扣费 |",
        f"| 上下文切块总数 | **{verify_report.get('chunks_count', 0):,}** | 其中 {verify_report.get('chunks_with_tags', 0):,} 块注入非空 `topic_tags` |",
        f"| 覆盖官网主机 / 版本链 | **{totals.get('hosts', 0)}** / **{totals.get('version_series', 0):,}** | 跨年/多批次政策自动串联最新版本 |",
        f"| 独立主题词数 | **{(manifest.get('m2_enrichment') or {}).get('unique_topics', 0):,}** | Top 120 写入 `kb_catalog/topics_catalog.json` |",
        f"| 简介长度分布（字符） | 均值 **{avg_len:.1f}** / 中位 **{p50_len}** / P90 **{p90_len}** | 含结构化 `key_facts`：{key_facts_nonempty:,} 篇 |",
        f"| 累计估算云端费用（按 `qwen-flash` 计价） | **¥{total_cost:.2f}** | Batch ¥{batch_cost:.2f} + 实时补跑 ¥{rt_cost:.2f} |",
        f"| M3 黄金评测基准集 | **{bench_summary.get('total_cases', 0)} 题** | 覆盖 6 大 Agentic 检索与隔离/拒答场景 |",
        "",
        "## 二、四池精加工覆盖率",
        "",
        "| 知识池 (`knowledge_pool`) | 总文档数 | M2 已精加工 | 覆盖率 | 未精加工 |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]
    for pool in VALID_POOLS:
        tot = pool_total[pool]
        enr = pool_enriched[pool]
        pct = (enr / tot * 100.0) if tot else 100.0
        lines.append(f"| `{pool}` | {tot:,} | {enr:,} | **{pct:.3f}%** | {tot - enr} |")

    lines.extend([
        "",
        "## 三、防幻觉护栏与分池复核统计",
        "",
        f"- **累计护栏拦截**：{sum(guardrail_counts.values()):,} 次（`{json.dumps(dict(guardrail_counts.most_common()), ensure_ascii=False) if guardrail_counts else '无'}`）",
        f"- **分池复核建议**：`{json.dumps(dict(pool_review_counts.most_common()), ensure_ascii=False) if pool_review_counts else '无'}`",
        "",
        "## 四、全校高频主题词 Top 20",
        "",
        "| 排名 | 主题词 | 文档数 | 代表文档标题 |",
        "| ---: | :--- | ---: | :--- |",
    ])
    for idx, item in enumerate((tcat.get("top_topics") or [])[:20], 1):
        samp = (item["samples"][0]["title"] if item.get("samples") else "").replace("|", "/")
        lines.append(f"| {idx} | **{item['topic']}** | {item['count']:,} | {samp} |")

    lines.extend([
        "",
        "## 五、最终交付文件与 SHA-256 校验",
        "",
        "| 文件相对路径 | 文件大小 | SHA-256 |",
        "| :--- | ---: | :--- |",
    ])
    for rel, (sz, digest) in file_hashes.items():
        sz_str = f"{sz / (1024 * 1024):.2f} MB" if sz >= 1024 * 1024 else f"{sz / 1024:.1f} KB"
        lines.append(f"| `{rel}` | {sz_str} | `{digest[:16]}...` |")

    if unenriched_rows:
        lines.extend([
            "",
            f"## 六、未精加工文档明细（共 {len(unenriched_rows)} 篇，保留 M1 规则摘要）",
            "",
            "| `doc_id` | 知识池 | 来源单位 | M1 标题 |",
            "| :--- | :--- | :--- | :--- |",
        ])
        for u in unenriched_rows[:50]:
            t_esc = (u.get("title_clean") or "").replace("|", "/")
            lines.append(f"| `{u['doc_id']}` | `{u['knowledge_pool']}` | {u.get('source', '')} | {t_esc} |")

    return "\n".join(lines) + "\n"
