"""M1 全库数据层构建器：整合质量初筛快照、MySQL 原文与官网来源清单，产出可回放交付件。"""

from __future__ import annotations

import sys
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from ccnu_app.config import Knowledge
from ccnu_app.core.artifacts import code_fingerprints, sha256_file
from ccnu_app.models import VALID_POOLS, wechat_doc_id
from ccnu_app.processing import catalog, chunker, classifier, cleaner
from ccnu_app.processing.source_data import (
    _load_quality_decisions,
    _load_source_data,
    _read_json_gz,
    _sha256_bytes,
    _write_json_gz,
    _write_jsonl_gz,
)
from ccnu_app.selection import rules as q
from ccnu_app.storage.cache import SqlCache
from ccnu_app.topics import snapshot as snapshots


def build_m1_dataset(
    quality_dir: Path,
    *,
    database = None,
    source_extract_path: Path | None = None,
    ocr_cache: SqlCache | None = None,
    web_sources=(),
    as_of: str = "",
    knowledge: Knowledge | None = None,
) -> tuple[list[dict], dict, dict, dict, dict]:
    """构建完整 M1 文档集合、目录与统计信息。"""
    as_of = as_of or datetime.now().date().isoformat()
    knowledge = knowledge or Knowledge()
    decisions_by_url, quality_run = _load_quality_decisions(quality_dir)
    _, kept_rows = snapshots.read_snapshot(quality_dir / "kept_snapshot")
    host_map = classifier.source_host_map(web_sources, knowledge)
    if source_extract_path is not None and source_extract_path.exists():
        source_data = _read_json_gz(source_extract_path)
    else:
        source_data = _load_source_data(
            database, decisions_by_url, kept_rows, as_of, ocr_cache=ocr_cache
        )

    html_repairs = source_data["html_repairs"]
    att_links_by_parent = source_data["att_links_by_parent"]

    # 1. 清洗与元数据修复所有保留网页
    repair_stats = Counter()
    web_records: list[dict] = []

    for row in kept_rows:
        url = row["url"]
        host = (urlsplit(url).hostname or "").lower()
        q_item = decisions_by_url.get(url, {})
        q_decision = q_item.get("decision", q.KEEP_CLEAN)
        q_flags = list(q_item.get("quality_flags", []))
        h_info = html_repairs.get(url)

        body_clean, cmeta = cleaner.deep_clean_body(row["title"], row["body"], row["source"], url)
        title_clean, title_src, needs_llm_title = cleaner.repair_title(
            row["title"], body_clean, row["source"], h_info
        )
        pub_date, date_src = cleaner.repair_date(
            row["published"], row["body"], url, host, as_of=as_of, html_info=h_info
        )

        if cmeta["removed_boilerplate"]:
            repair_stats["webpages_boilerplate_cleaned"] += 1
        if cmeta["removed_html_mso"] or cmeta["removed_hex"] or cmeta["removed_replacement"] or cmeta["removed_zero_width"]:
            repair_stats["webpages_char_residue_cleaned"] += 1
        if title_src != "raw":
            repair_stats[f"title_repaired:{title_src}"] += 1
            if title_src in ("html_heading", "body_first_line", "stripped_trailing_dash"):
                repair_stats["bad_titles_repaired_total"] += 1
        if date_src != "raw":
            repair_stats[f"date_repaired:{date_src}"] += 1
            if date_src != "unresolved":
                repair_stats["bad_dates_repaired_total"] += 1

        host_meta = classifier.resolve_host_info(host, row["source"], host_map, knowledge)
        doc_type, temporal_type = classifier.classify_webpage_type(
            url, title_clean, body_clean, q_decision, host_meta["org_group"]
        )

        # 公众号的文章标识与账号绑定。官网沿用 URL 生成的历史编号，附件关系无需迁移。
        account = row.get("account_id")
        identity = row.get("article_id", "")
        extra = {}
        if account:
            extra = {"wechat_account_id": account, "original_id": identity.split(":")[0],
                     "article_id": identity, "source_kind": "wechat", "source_id": account}
        web_records.append({
            **extra,
            "doc_id": wechat_doc_id(identity, url) if account else cleaner.make_webpage_id(url),
            "url": url,
            "host": host,
            "source": row["source"] or host_meta["official_name"],
            "org_group": host_meta["org_group"],
            "authority_tier": host_meta["authority_tier"],
            "title_raw": row["title"],
            "title_clean": title_clean,
            "title_normalized": title_clean,
            "title_repair_source": title_src,
            "needs_llm_title": needs_llm_title,
            "published_raw": row["published"],
            "published_date": pub_date,
            "date_repair_source": date_src,
            "doc_type": doc_type,
            "semantic_type": doc_type,
            "temporal_type": temporal_type,
            "knowledge_pool": "",
            # 细分类还会从修复后的标题识别公示，分类与检索范围必须同步。
            "visibility": "public_isolated" if doc_type == "publicity" else "public",
            "quality_decision": q_decision,
            "quality_flags": q_flags,
            "body_clean": body_clean,
            "cleaned_chars": cmeta["cleaned_chars"],
            "summary": "",
            "summary_source": "rule",
            "parent_doc_id": "",
            "parent_url": "",
            "parent_title": "",
            "file_kind": "",
            "parse_status": "可读",
            "attachments": att_links_by_parent.get(url, []),
            "merged_part_urls": [],
            "outbound_doc_ids": [],
        })

    # 2. 合并分页拆篇网页（*_1.htm / *_2.htm -> 主页）
    web_records, absorbed_map = cleaner.merge_paginated_records(web_records)
    repair_stats["paginated_parts_merged"] = len(absorbed_map)
    # 若被合并子页挂有附件，将附件列表并回主文档
    web_by_url = {d["url"]: d for d in web_records}
    for part_url, base_url in absorbed_map.items():
        extra_atts = att_links_by_parent.get(part_url, [])
        if extra_atts and base_url in web_by_url:
            existing_urls = {a["url"] for a in web_by_url[base_url]["attachments"]}
            for a in extra_atts:
                if a["url"] not in existing_urls:
                    web_by_url[base_url]["attachments"].append(a)
                    existing_urls.add(a["url"])

    # 3. 统一纳入所有可读附件（含父网页被过滤为“附件承载壳”或父页仅存于 HTML 的附件）
    att_records: list[dict] = []
    seen_att_ids: set[str] = set()
    # 只沿分页和去重映射重用正文页，避免构建顺序影响历史父页的归属。
    kept_web_by_url = dict(web_by_url)
    for att in source_data["readable_attachments"]:
        doc_id = cleaner.make_attachment_id(att.get("attachment_id", ""), att["url"])
        if doc_id in seen_att_ids:
            continue
        seen_att_ids.add(doc_id)

        raw_parent_url = att["parent_url"] or ""
        # 若父页在初筛中被判定为重复副本或被分页合并，自动重指向规范主页面
        p_q = decisions_by_url.get(raw_parent_url, {})
        resolved_parent_url = catalog.resolve_parent_url(raw_parent_url, kept_web_by_url, decisions_by_url, absorbed_map)
        parent_doc = web_by_url.get(resolved_parent_url)
        if parent_doc is None:
            parent_doc = catalog.build_reference_parent(
                raw_parent_url, p_q, html_repairs.get(raw_parent_url), att, host_map, as_of, knowledge
            )
            if parent_doc is not None:
                parent_doc["attachments"] = att_links_by_parent.get(raw_parent_url, [])
                web_by_url[raw_parent_url] = parent_doc
                web_records.append(parent_doc)
                repair_stats["attachment_reference_parents"] += 1

        host = (urlsplit(resolved_parent_url or att["url"]).hostname or "").lower()
        host_meta = classifier.resolve_host_info(host, att.get("legacy_source", ""), host_map, knowledge)

        if parent_doc is not None:
            parent_doc_id = parent_doc["doc_id"]
            parent_title = parent_doc["title_clean"]
            parent_pub = parent_doc["published_date"]
            parent_source = parent_doc["source"]
            if parent_doc.get("retrieval_enabled", True):
                parent_doc_type = parent_doc["doc_type"]
                parent_status = "kept_webpage"
            else:
                # 元数据页用于追溯来源，附件语义和分池继续依据附件内容。
                parent_doc_type = None
                parent_status = "reference_parent"
                if p_q.get("decision") == q.DROP_ATTACHMENT_STUB:
                    parent_status = "wrapper_parent_rescued"
                    repair_stats["attachments_from_wrapper_parents"] += 1
        else:
            parent_doc_id = ""
            h_info = html_repairs.get(raw_parent_url) or {}
            parent_raw_t = p_q.get("title") or h_info.get("html_heading") or h_info.get("html_title") or ""
            parent_source = p_q.get("source") or att.get("legacy_source") or host_meta["official_name"]
            parent_title = q.base_title(parent_raw_t, parent_source) if parent_raw_t else ""
            parent_pub = cleaner.normalize_date_str(
                p_q.get("published") or h_info.get("html_date") or att.get("legacy_published") or "",
                as_of=as_of,
            )
            parent_doc_type = None
            if p_q.get("decision") == q.DROP_ATTACHMENT_STUB:
                parent_status = "wrapper_parent_rescued"
                repair_stats["attachments_from_wrapper_parents"] += 1
            else:
                parent_status = "html_only_parent" if h_info else "orphan_parent"
                if h_info:
                    repair_stats["attachments_enriched_from_parent_html"] += 1

        att_body_clean = cleaner.clean_attachment_body(att["body"])
        att_title_clean = cleaner.repair_attachment_title(att.get("title", ""), parent_title)
        sem_type, temp_type = classifier.classify_attachment_semantics(att_title_clean, parent_title, parent_doc_type)

        att_records.append({
            "doc_id": doc_id,
            "url": att["url"],
            "host": host,
            "source": parent_source,
            "org_group": host_meta["org_group"],
            "authority_tier": host_meta["authority_tier"],
            "title_raw": att.get("title", ""),
            "title_clean": att_title_clean,
            "title_normalized": att_title_clean,
            "title_repair_source": "attachment_title",
            "needs_llm_title": False,
            "published_raw": parent_pub,
            "published_date": parent_pub,
            "date_repair_source": "inherited_parent" if parent_pub else "unresolved",
            "doc_type": "attachment",
            "semantic_type": sem_type,
            "temporal_type": temp_type,
            "knowledge_pool": "",
            "visibility": ("public_isolated" if parent_doc and parent_doc["visibility"] == "public_isolated"
                           and att.get("visibility") == "public" else att.get("visibility") or "project"),
            "quality_decision": parent_status,
            "quality_flags": [],
            "body_clean": att_body_clean,
            "cleaned_chars": len(q.compact(att_body_clean)),
            "summary": "",
            "summary_source": "rule",
            "parent_doc_id": parent_doc_id,
            "parent_url": resolved_parent_url,
            "parent_title": parent_title,
            "file_kind": att.get("kind", ""),
            "parse_status": att.get("parse_status", "可读"),
            "attachments": [],
            "merged_part_urls": [],
            "outbound_doc_ids": [],
        })

    catalog.sync_attachment_links(web_records, att_records, att_links_by_parent)
    all_docs = web_records + att_records

    # 4. 跨年版本链、四池划分、跨页引用图谱、规则基线简介与内容指纹
    classifier.assign_version_series(all_docs, knowledge)
    classifier.assign_knowledge_pools(all_docs, as_of=as_of, rules=knowledge)
    classifier.extract_outbound_links(all_docs)
    for doc in all_docs:
        doc["summary"] = classifier.build_rule_summary(doc)
        doc["content_hash"] = _sha256_bytes(
            (doc["title_clean"] + "\n" + doc["published_date"] + "\n" + doc["body_clean"]).encode("utf-8")
        )[:24]

    # 确定性排序：保证跨运行、回放字节完全一致
    all_docs.sort(key=lambda d: (d["doc_id"], d["url"]))
    return all_docs, dict(sorted(repair_stats.items())), quality_run.get("summary", {}), source_data, host_map


def render_m1_report(kb_manifest: dict, sources_catalog: dict, coverage_gaps: dict) -> str:
    """生成面向数据层与存储/召回同学对齐的数据字典与 M1 构建报告。"""
    t = kb_manifest["totals"]
    pools = kb_manifest["knowledge_pools"]
    rep = kb_manifest["repair_summary"]

    lines = [
        "# 华师知识库 Agentic 数据层（M1）构建报告与数据字典",
        "",
        f"本产物是**数据层（M1）**面向下游存储/召回节点与 Agent 工具层交付的完整基础底座：基于初筛保留的 {t['webpages']:,} 篇合并后有效网页与 MySQL 中的 {t['attachments']:,} 份可读附件，完成正文深度清洗、坏标题/错日期恢复、分页合并、附件双向关联、版本链聚类、四池分层、上下文语义切块与全局知识库地图生成。",
        "",
        "## 一、数据规模与四池分布",
        "",
        "| 检索池 (`knowledge_pool`) | 文档数 | 占比 | 切块数 (`chunks`) | 用途与检索建议 |",
        "| --- | ---: | ---: | ---: | --- |",
    ]
    total_docs = max(t["documents"], 1)
    for pname in VALID_POOLS:
        info = pools[pname]
        pct = info["count"] * 100.0 / total_docs
        lines.append(f"| `{pname}` | {info['count']:,} | {pct:.2f}% | {info['chunks']:,} | {info['usage']} |")

    lines.extend([
        "",
        f"- **统一文档总数**：{t['documents']:,} 条（合并分页后网页 **{t['webpages']:,}** 篇 + 可读附件 **{t['attachments']:,}** 份）",
        f"- **上下文切块总数**：{t['chunks']:,} 块（每块均注入来源/类型/日期/标题/章节上下文头）",
        f"- **覆盖官网主机数**：{t['hosts']} 个；识别跨年/多批次版本链 **{t['version_series']:,}** 组",
        "",
        "## 二、数据清洗与元数据修复统计",
        "",
        "| 修复项 | 修复/处理数量 |",
        "| --- | ---: |",
        f"| 模板控件/阅读器回退/窗体标记清洗 | {rep.get('webpages_boilerplate_cleaned', 0):,} |",
        f"| 零宽字符/HTML与MSO标签/hex邮箱/乱码清洗 | {rep.get('webpages_char_residue_cleaned', 0):,} |",
        f"| 损坏/泛化标题规则恢复（HTML标题/正文首行/去异常连字符） | {rep.get('bad_titles_repaired_total', 0):,} |",
        f"| 缺失/错位日期自动恢复（HTML发布时间/正文/URL/落款） | {rep.get('bad_dates_repaired_total', 0):,} |",
        f"| 分页拆篇网页合并（`*_1.htm` 等并入主页面） | {rep.get('paginated_parts_merged', 0):,} |",
        f"| 从“附件承载壳”抢救入库的可读附件 | {rep.get('attachments_from_wrapper_parents', 0):,} |",
        f"| 从存档 HTML 补全父通知标题/日期的附件 | {rep.get('attachments_enriched_from_parent_html', 0):,} |",
        "",
        "## 三、文档类型与权威分级分布",
        "",
        "| `doc_type` | 中文含义 | 文档数 |",
        "| --- | --- | ---: |",
    ])
    labels = kb_manifest["doc_type_labels"]
    for dt, cnt in kb_manifest["doc_type_counts"].items():
        lines.append(f"| `{dt}` | {labels.get(dt, dt)} | {cnt:,} |")

    lines.extend([
        "",
        "权威分级（`authority_tier`）："
        f"Tier 1 校级主站与职能部门 **{kb_manifest['authority_tier_counts'].get('1', 0):,}** 条、"
        f"Tier 2 学部学院与科研机构 **{kb_manifest['authority_tier_counts'].get('2', 0):,}** 条、"
        f"Tier 3 校媒与附属培训单位 **{kb_manifest['authority_tier_counts'].get('3', 0):,}** 条。",
        "",
        "## 四、核心知识池来源覆盖前 15（节选自 `sources_catalog.json`）",
        "",
        "| 权威级 | 主机 | 机构名称 | `core` 文档数 | 总文档数 | 附件数 | 覆盖年份 |",
        "| :---: | --- | --- | ---: | ---: | ---: | --- |",
    ])
    for src in sources_catalog["sources"][:15]:
        dr = f"{src['date_range'][0][:4]}–{src['date_range'][1][:4]}" if src["date_range"][0] else "未知"
        lines.append(
            f"| T{src['authority_tier']} | `{src['host']}` | {src['source_name']} | "
            f"{src['pool_counts'].get('core', 0):,} | {src['total_docs']:,} | {src['attachment_docs']:,} | {dr} |"
        )

    lines.extend([
        "",
        "## 五、数据盲区披露（供 Agent 诚实兜底）",
        "",
        f"- **采集暂停主机**：{len(coverage_gaps['paused_hosts'])} 个（" + "、".join(
            f"`{p['host']}`({p['status']})" for p in coverage_gaps["paused_hosts"]
        ) + "）",
        "- **核心服务站首轮正文偏少（<50 篇）**：" + "、".join(
            f"`{h['host']}`({h['name']} {h['crawled_webpages']}篇)" for h in coverage_gaps["thin_key_service_hosts"]
        ),
        f"- **附件链接总计**：{coverage_gaps['attachment_link_totals'].get('total_links', 0):,} 条，"
        f"其中已可读入库 **{coverage_gaps['attachment_link_totals'].get('readable_docs', 0):,}** 份，其余明细见 `kb_catalog/coverage_gaps.json`。",
        "",
        "## 六、下游存储与召回层数据契约（字段说明）",
        "",
        "### 1. `documents.jsonl.gz`（每行一篇完整文档，网页与附件同构）",
        "- **标识与溯源**：`doc_id`（`DOC-...` / `ATT-...`）、`url`、`host`、`source`、`content_hash`（供增量 upsert）",
        "- **标题与简介**：`title_raw`（权威原名，引用用）、`title_clean`、`title_normalized`（M2 精加工覆盖此字段）、`summary`、`summary_source`（M1 为 `rule`，M2 升级为 `llm:...`）、`body_clean`",
        "- **路由与排序先验**：`knowledge_pool`（`core`/`academic`/`news_archive`/`publicity`）、`doc_type`、`semantic_type`、`authority_tier`（1/2/3）、`org_group`、`published_date`、`temporal_type`（`evergreen`/`annual`/`ephemeral`）、`visibility`（`public`/`public_isolated`/`project`，召回前必过滤）",
        "- **Agentic 关联图谱**：`attachments[]`（子附件清单及可读状态）、`parent_doc_id` / `parent_url` / `parent_title`（附件回溯父通知）、`series_id` / `series_size` / `is_latest_in_series` / `latest_in_series_doc_id`（跨年版本链）、`outbound_doc_ids[]`（正文引用的校内文档）、`merged_part_urls[]`（已合并的分页 URL）",
        "",
        "### 2. `chunks.jsonl.gz`（每行一个语义切块，直接入 ES / 向量库 / Reranker）",
        "- `chunk_id`（`<doc_id>#C000`）、`doc_id`、`chunk_index`、`chunk_total`、`section_heading`、`char_start`、`char_end`",
        "- `text`（纯块正文）、`embed_text`（带 `[来源 | 类型 | 日期 | 标题 | 章节]` 上下文头的增强文本，推荐直接送 Embedding 与 Reranker）",
        "- 继承父文档路由字段：`knowledge_pool`、`doc_type`、`authority_tier`、`published_date`、`temporal_type`、`is_latest_in_series`、`visibility`、`parent_doc_id`",
        "",
        "### 3. `kb_catalog/`（Agent 全局地图）",
        "- `kb_manifest.json`：库总览、四池规模、推荐工具路由",
        "- `sources_catalog.json`：全校 123 个站点职能映射、各池文档数与核心样例标题",
        "- `coverage_gaps.json`：暂停主机、薄弱服务站与附件缺口清单",
    ])
    return "\n".join(lines) + "\n"


def run_build(
    quality_dir: Path,
    out_dir: Path,
    *,
    database = None,
    source_extract_path: Path | None = None,
    ocr_cache: SqlCache | None = None,
    web_sources=(),
    as_of: str = "",
    knowledge: Knowledge | None = None,
    max_chunk_chars: int = 1200,
    expected: dict | None = None,
    channel: str = "web", history=(),
) -> dict:
    """执行 M1 构建、写出全部交付件并可选执行 SHA-256 回放校验。"""
    if out_dir.exists() and any(out_dir.iterdir()):
        raise SystemExit(f"输出目录已存在且非空：{out_dir}")

    # 回放只取当时的业务参数，不读取当前模型密钥、任务计划或数据库连接信息。
    as_of = as_of or datetime.now().date().isoformat()
    if expected:
        channel = expected.get("channel", "web")
        web_sources = expected.get("web_sources", ())
    if expected and "knowledge" in expected:
        knowledge = Knowledge(**expected["knowledge"])
        max_chunk_chars = expected["max_chunk_chars"]
    knowledge = knowledge or Knowledge()
    chunk_settings = knowledge.chunks(max_chunk_chars)
    all_docs, repair_stats, quality_summary, source_data, host_map = build_m1_dataset(
        quality_dir,
        database=database,
        source_extract_path=source_extract_path,
        ocr_cache=ocr_cache,
        web_sources=web_sources,
        as_of=as_of, knowledge=knowledge,
    )

    # 只读取与本批相同的旧公众号文档，继承文档编号和可见性。
    # 既有可见性和文档编号必须保留，防止只发布新增部分或意外扩大历史文档可见范围。
    if channel == "wechat":
        by_url = {d["url"]: d for d in all_docs}
        by_doc = {d["doc_id"]: d for d in all_docs}
        by_id = {d["article_id"]: d for d in all_docs if d.get("article_id")}
        for old in history:
            current = by_id.get(old.get("article_id")) or by_doc.get(old["doc_id"]) or by_url.get(old["url"])
            if current:
                current["doc_id"] = old["doc_id"]
                if old["visibility"] != "public":
                    current["visibility"] = old["visibility"]
                if not old.get("retrieval_enabled", True):
                    current["retrieval_enabled"] = False
        all_docs.sort(key=lambda d: d["doc_id"])

    out_dir.mkdir(parents=True, exist_ok=True)
    catalog_dir = out_dir / "kb_catalog"
    catalog_dir.mkdir(parents=True, exist_ok=True)

    extract_out = out_dir / "source_extract.json.gz"
    _write_json_gz(extract_out, source_data)

    docs_path = out_dir / "documents.jsonl.gz"
    chunks_path = out_dir / "chunks.jsonl.gz"

    _write_jsonl_gz(docs_path, all_docs)

    chunk_counts: Counter = Counter()

    def chunk_stream():
        for doc in all_docs:
            for ch in chunker.chunk_document(doc, **chunk_settings):
                chunk_counts["total"] += 1
                chunk_counts[ch["knowledge_pool"]] += 1
                yield ch

    _write_jsonl_gz(chunks_path, chunk_stream())

    kb_manifest, sources_catalog, coverage_gaps = catalog.build_catalogs(
        all_docs,
        dict(chunk_counts),
        host_map,
        source_data,
        as_of=as_of,
        quality_summary=quality_summary,
        repair_stats=repair_stats, knowledge=knowledge,
    )
    # 每个导出目录独立记录渠道，验收始终检查附件和父页的双向引用。
    kb_manifest["channel"] = channel
    if channel == "wechat":
        accounts = {d["wechat_account_id"]: {"name": d["source"], "original_id": d.get("original_id")}
                    for d in all_docs if d.get("wechat_account_id")}
        kb_manifest["wechat_accounts_catalog"] = "kb_catalog/wechat_accounts_catalog.json"
        snapshots.write_json(catalog_dir / "wechat_accounts_catalog.json", accounts)
    kb_manifest["totals"]["reference_parents"] = repair_stats.get("attachment_reference_parents", 0)

    manifest_path = catalog_dir / "kb_manifest.json"
    sources_path = catalog_dir / "sources_catalog.json"
    gaps_path = catalog_dir / "coverage_gaps.json"
    report_path = out_dir / "m1_report.md"

    snapshots.write_json(manifest_path, kb_manifest)
    snapshots.write_json(sources_path, sources_catalog)
    snapshots.write_json(gaps_path, coverage_gaps)
    report_path.write_text(render_m1_report(kb_manifest, sources_catalog, coverage_gaps), encoding="utf-8")

    kb_root = Path(__file__).resolve().parent
    code_files = [
        kb_root / "cleaner.py",
        kb_root / "classifier.py",
        kb_root / "chunker.py",
        kb_root / "catalog.py",
        kb_root / "builder.py",
        kb_root / "source_data.py",
        kb_root.parent / "selection" / "rules.py",
        kb_root.parent / "services" / "pipeline.py",
    ]
    code_sha = code_fingerprints(*code_files)

    output_sha = {
        "documents.jsonl.gz": sha256_file(docs_path),
        "chunks.jsonl.gz": sha256_file(chunks_path),
        "kb_catalog/kb_manifest.json": sha256_file(manifest_path),
        "kb_catalog/sources_catalog.json": sha256_file(sources_path),
        "kb_catalog/coverage_gaps.json": sha256_file(gaps_path),
        "m1_report.md": sha256_file(report_path),
    }

    run_manifest = {
        "schema_version": 1,
        "stage": "M1", "channel": channel,
        "created_at_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "python": sys.version.split()[0],
        "as_of": as_of,
        "knowledge": asdict(knowledge), "max_chunk_chars": max_chunk_chars,
        "chunk_settings": chunk_settings,
        "quality_dir": str(quality_dir.resolve()),
        "quality_decisions_sha256": sha256_file(quality_dir / "decisions.jsonl"),
        "database": "mysql" if database is not None else "",
        "source_extract_sha256": sha256_file(extract_out),
        # 回放只保存本次用过的官网清单，不复制带有凭据的整份配置。
        "web_sources": list(web_sources),
        "code_sha256": code_sha,
        "output_sha256": output_sha,
        "totals": kb_manifest["totals"],
        "pool_counts": {k: v["count"] for k, v in kb_manifest["knowledge_pools"].items()},
        "repair_summary": repair_stats,
    }
    snapshots.write_json(out_dir / "run.json", run_manifest)

    if expected is not None:
        if expected.get("code_sha256") != code_sha:
            raise SystemExit("回放失败：代码 SHA-256 与原运行不一致。")
        if expected.get("quality_decisions_sha256") != run_manifest["quality_decisions_sha256"]:
            raise SystemExit("回放失败：上游质量初筛清单 SHA-256 不一致。")
        if expected.get("source_extract_sha256") and expected["source_extract_sha256"] != run_manifest["source_extract_sha256"]:
            raise SystemExit("回放失败：冻结 MySQL 提取快照 SHA-256 不一致。")
        for key, digest in expected.get("output_sha256", {}).items():
            if output_sha.get(key) != digest:
                raise SystemExit(f"回放失败：输出文件 {key} 的 SHA-256 不一致。")
        print("M1 全库文档、切块、全局目录和报告的 SHA-256 均一致。")

    return run_manifest
