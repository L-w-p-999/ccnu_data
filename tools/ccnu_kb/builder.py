"""M1 全库数据层构建器：整合质量初筛快照、只读 SQLite 与官网台账，产出可回放交付件。"""

from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from ccnu_kb import attachment_rescue, catalog, chunker, classifier, cleaner
from ccnu_selection import quality as q
from ccnu_topics import snapshot as snapshots
from ccnu_wechat import kb as wechat_kb


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_jsonl_gz(path: Path, records, *, compresslevel: int = 6) -> int:
    count = 0
    with path.open("wb") as raw_file, gzip.GzipFile(
        filename="", mode="wb", fileobj=raw_file, mtime=0, compresslevel=compresslevel
    ) as packed:
        for rec in records:
            line = json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            packed.write(line.encode("utf-8") + b"\n")
            count += 1
    return count


def _load_quality_decisions(quality_dir: Path) -> tuple[dict[str, dict], dict]:
    decisions_by_url: dict[str, dict] = {}
    with (quality_dir / "decisions.jsonl").open(encoding="utf-8") as handle:
        for line in handle:
            item = json.loads(line)
            decisions_by_url[item["url"]] = item
    run_meta = json.loads((quality_dir / "run.json").read_text(encoding="utf-8"))
    return decisions_by_url, run_meta


def _load_sqlite_m1_data(
    database: Path | None,
    decisions_by_url: dict[str, dict],
    kept_rows: list[dict],
    as_of: str,
    *,
    rescued_cache_path: Path | None = None,
) -> dict:
    """只读读取 SQLite 中 M1 所需的附件链接、可读附件正文、缺失/坏标题日期 HTML 与停站盲区。"""
    empty = {
        "att_links_by_parent": {},
        "readable_attachments": [],
        "html_repairs": {},
        "paused_hosts": [],
        "attachment_gaps_by_host": {},
        "attachment_link_totals": {},
    }
    if database is None:
        return empty

    att_links_by_parent: dict[str, list[dict]] = defaultdict(list)
    readable_attachments: list[dict] = []
    paused_hosts: list[dict] = []
    att_gaps_by_host: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "readable": 0, "missing": 0})
    att_link_status = Counter()

    source_by_url: dict[str, str] = {r["url"]: r["source"] for r in kept_rows}
    for u, d in decisions_by_url.items():
        source_by_url.setdefault(u, d.get("source", ""))

    # 收集需要读 HTML 做标题或日期修复的网页 URL
    html_needed: set[str] = set()
    for row in kept_rows:
        d = decisions_by_url.get(row["url"], {})
        flags = set(d.get("quality_flags", ()))
        if "GENERIC_OR_BAD_TITLE" in flags or "DATE_MISSING_OR_SUSPECT" in flags:
            html_needed.add(row["url"])

    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")

        # 1. 读取所有可读附件（current_attachments + 遗留 pdf_documents）
        att_by_pair: dict[tuple[str, str], dict] = {}
        for r in db.execute(
            "SELECT attachment_id, version, parent_url, url, sha256, kind, acquired_at, visibility, parse_status, parse_detail, title, body "
            "FROM current_attachments ORDER BY attachment_id, parent_url, url"
        ):
            item = dict(r)
            if not (item.get("body") or "").strip():
                continue
            readable_attachments.append(item)
            att_by_pair[(item["parent_url"], item["url"])] = item
            if item["parent_url"] not in decisions_by_url:
                html_needed.add(item["parent_url"])

        # 1b. 合并补救解析/OCR 缓存中新增可读附件（只读 SQLite，绝不改主库）
        if rescued_cache_path is not None and rescued_cache_path.exists():
            rescued_by_sha = attachment_rescue.load_rescued_cache(rescued_cache_path)
            if rescued_by_sha:
                has_av = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attachment_versions'").fetchone()
                if has_av:
                    for r in db.execute(
                        "SELECT v.attachment_id, v.version, v.parent_url, v.url, v.sha256, v.kind, v.acquired_at, "
                        "v.visibility, v.parse_status, v.parse_detail, v.title, v.body "
                        "FROM attachment_versions v "
                        "WHERE v.version = (SELECT MAX(v2.version) FROM attachment_versions v2 WHERE v2.attachment_id = v.attachment_id) "
                        "ORDER BY v.attachment_id, v.parent_url, v.url"
                    ):
                        item = dict(r)
                        key = (item["parent_url"], item["url"])
                        if key in att_by_pair:
                            continue
                        rec = rescued_by_sha.get(item["sha256"])
                        if not rec or not (rec.get("body") or "").strip():
                            continue
                        item["body"] = rec["body"]
                        item["parse_status"] = "可读(补救)"
                        item["parse_detail"] = f"rescued:{rec.get('method', '')}"
                        readable_attachments.append(item)
                        att_by_pair[key] = item
                        if item["parent_url"] not in decisions_by_url:
                            html_needed.add(item["parent_url"])

        for r in db.execute(
            "SELECT url, parent_url, title, published, body, source, sha256 FROM pdf_documents ORDER BY parent_url, url"
        ):
            key = (r["parent_url"], r["url"])
            if key in att_by_pair or not (r["body"] or "").strip():
                continue
            item = {
                "attachment_id": cleaner.make_attachment_id("", r["url"]),
                "version": 1,
                "parent_url": r["parent_url"],
                "url": r["url"],
                "sha256": r["sha256"] or "",
                "kind": "pdf",
                "acquired_at": r["published"] or "",
                "visibility": "public",
                "parse_status": "可读",
                "parse_detail": "legacy_pdf_documents",
                "title": r["title"] or "",
                "body": r["body"] or "",
                "legacy_published": r["published"] or "",
                "legacy_source": r["source"] or "",
            }
            readable_attachments.append(item)
            att_by_pair[key] = item

        # 2. 读取 attachment_links 建立父网页的完整附件引用清单及缺件统计
        for r in db.execute("SELECT parent_url, url, name, status FROM attachment_links ORDER BY parent_url, url"):
            purl = r["parent_url"]
            aurl = r["url"]
            matched = att_by_pair.get((purl, aurl))
            h = (urlsplit(purl).hostname or "").lower()
            att_gaps_by_host[h]["total"] += 1
            if matched:
                att_gaps_by_host[h]["readable"] += 1
                link_status = matched["parse_status"]
                att_id = matched["attachment_id"]
                kind = matched["kind"]
            else:
                att_gaps_by_host[h]["missing"] += 1
                link_status = r["status"] or "未取得原件"
                att_id = ""
                kind = ""
            att_link_status[link_status] += 1
            att_links_by_parent[purl].append({
                "attachment_doc_id": att_id,
                "url": aurl,
                "name": r["name"] or "",
                "kind": kind,
                "status": link_status,
                "has_text": bool(matched),
            })

        # 3. 停站记录
        for r in db.execute("SELECT host, url, status, retry_after FROM host_pauses ORDER BY host"):
            paused_hosts.append(dict(r))

        # 4. 仅对需修复或缺失父页信息的少量 URL 读取存档 HTML
        html_repairs: dict[str, dict] = {}
        urls_sorted = sorted(html_needed)
        batch_size = 300
        for start in range(0, len(urls_sorted), batch_size):
            batch = urls_sorted[start : start + batch_size]
            placeholders = ",".join("?" for _ in batch)
            for url, raw_blob in db.execute(f"SELECT url, html FROM pages WHERE url IN ({placeholders})", batch):
                raw_html = raw_blob.decode("utf-8", errors="replace") if isinstance(raw_blob, bytes) else str(raw_blob)
                html_repairs[url] = cleaner.extract_html_title_and_date(
                    raw_html, source_by_url.get(url, ""), as_of=as_of
                )

    return {
        "att_links_by_parent": dict(att_links_by_parent),
        "readable_attachments": readable_attachments,
        "html_repairs": html_repairs,
        "paused_hosts": paused_hosts,
        "attachment_gaps_by_host": dict(att_gaps_by_host),
        "attachment_link_totals": {
            "total_links": sum(att_link_status.values()),
            "readable_docs": len(readable_attachments),
            "status_counts": dict(att_link_status.most_common()),
        },
    }


def _write_json_gz(path: Path, payload: dict, *, compresslevel: int = 6) -> None:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    with path.open("wb") as raw_file, gzip.GzipFile(
        filename="", mode="wb", fileobj=raw_file, mtime=0, compresslevel=compresslevel
    ) as packed:
        packed.write(raw)


def _read_json_gz(path: Path) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return json.load(handle)


def build_m1_dataset(
    quality_dir: Path,
    *,
    database: Path | None = None,
    sqlite_extract_path: Path | None = None,
    rescued_cache_path: Path | None = None,
    registry_path: Path | None = None,
    as_of: str = "2026-11-25",
) -> tuple[list[dict], dict, dict, dict, dict]:
    """构建完整 M1 文档集合、目录与统计信息。"""
    decisions_by_url, quality_run = _load_quality_decisions(quality_dir)
    _, kept_rows = snapshots.read_snapshot(quality_dir / "kept_snapshot")
    wechat_payload = snapshots.read_wechat(quality_dir / "kept_snapshot")
    wechat_meta = wechat_kb.metadata_by_url(wechat_payload)
    alternate_sources = defaultdict(list)
    for original_url, decision in decisions_by_url.items():
        if decision.get("canonical_url"):
            wx = wechat_meta.get(original_url, {})
            alternate_sources[decision["canonical_url"]].append({
                "url": original_url, "source": decision.get("source", ""),
                "source_kind": wx.get("source_kind", "website"),
                "source_id": wx.get("source_id", urlsplit(original_url).hostname or ""),
            })
    registry_map = classifier.load_registry_host_map(registry_path)
    if sqlite_extract_path is not None and sqlite_extract_path.exists():
        sqlite_data = _read_json_gz(sqlite_extract_path)
    else:
        sqlite_data = _load_sqlite_m1_data(
            database, decisions_by_url, kept_rows, as_of, rescued_cache_path=rescued_cache_path
        )

    html_repairs = sqlite_data["html_repairs"]
    att_links_by_parent = sqlite_data["att_links_by_parent"]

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
            row["title"], body_clean, row["source"], url, h_info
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

        host_meta = classifier.resolve_host_info(host, row["source"], registry_map)
        wx = wechat_meta.get(url)
        if wx:
            host_meta = {**host_meta, "org_group": wx["org_group"], "authority_tier": wx["authority_tier"]}
            # 微信日期仅来自文章本身；不从正文提及的事件日期猜测发布时间。
            pub_date = wx.get("published", "")
        doc_type, temporal_type = classifier.classify_webpage_type(
            url, title_clean, body_clean, q_decision, host_meta["org_group"]
        )

        web_records.append({
            "doc_id": cleaner.make_webpage_id(url),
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
            "visibility": "public_isolated" if q_decision == q.KEEP_INDIVIDUAL_REVIEW else "public",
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
        wechat_kb.apply_source(web_records[-1], wx)
        web_records[-1]["alternate_sources"] = alternate_sources.get(url, [])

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
    for att in sqlite_data["readable_attachments"]:
        doc_id = cleaner.make_attachment_id(att.get("attachment_id", ""), att["url"])
        if doc_id in seen_att_ids:
            continue
        seen_att_ids.add(doc_id)

        raw_parent_url = att["parent_url"] or ""
        # 若父页在初筛中被判定为重复副本或被分页合并，自动重指向规范主页面
        p_q = decisions_by_url.get(raw_parent_url, {})
        resolved_parent_url = p_q.get("canonical_url") or absorbed_map.get(raw_parent_url) or raw_parent_url
        parent_doc = web_by_url.get(resolved_parent_url)

        host = (urlsplit(resolved_parent_url or att["url"]).hostname or "").lower()
        host_meta = classifier.resolve_host_info(host, att.get("legacy_source", ""), registry_map)

        if parent_doc is not None:
            parent_doc_id = parent_doc["doc_id"]
            parent_title = parent_doc["title_clean"]
            parent_pub = parent_doc["published_date"]
            parent_source = parent_doc["source"]
            parent_doc_type = parent_doc["doc_type"]
            parent_status = "kept_webpage"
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
            "visibility": att.get("visibility") or "project",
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

    for att in att_records:
        parent_meta = wechat_meta.get(att.get("parent_url", ""))
        wechat_kb.apply_source(att)
        if parent_meta:
            for key in ("source_kind", "source_id", "organization_ids", "authority_tier", "org_group"):
                att[key] = parent_meta[key]
            att["wechat_account_id"] = parent_meta["account_id"]
    all_docs = web_records + att_records
    sqlite_data["wechat"] = wechat_payload

    # 4. 跨年版本链、四池划分、跨页引用图谱、规则基线简介与内容指纹
    classifier.assign_version_series(all_docs)
    classifier.assign_knowledge_pools(all_docs, as_of=as_of)
    classifier.extract_outbound_links(all_docs)
    for doc in all_docs:
        doc["summary"] = classifier.build_rule_summary(doc)
        doc["content_hash"] = _sha256_bytes(
            (doc["title_clean"] + "\n" + doc["published_date"] + "\n" + doc["body_clean"]).encode("utf-8")
        )[:24]

    # 确定性排序：保证跨运行、回放字节完全一致
    all_docs.sort(key=lambda d: (d["doc_id"], d["url"]))
    return all_docs, dict(sorted(repair_stats.items())), quality_run.get("summary", {}), sqlite_data, registry_map


def render_m1_report(kb_manifest: dict, sources_catalog: dict, coverage_gaps: dict) -> str:
    """生成面向数据层与存储/召回同学对齐的数据字典与 M1 构建报告。"""
    t = kb_manifest["totals"]
    pools = kb_manifest["knowledge_pools"]
    rep = kb_manifest["repair_summary"]

    lines = [
        "# 华师知识库 Agentic 数据层（M1）构建报告与数据字典",
        "",
        f"本产物是**数据层（M1）**面向下游存储/召回节点与 Agent 工具层交付的完整基础底座：基于初筛保留的 {t['webpages']:,} 篇合并后有效网页与 SQLite 中的 {t['attachments']:,} 份可读附件，完成正文深度清洗、坏标题/错日期恢复、分页合并、附件双向关联、版本链聚类、四池分层、上下文语义切块与全局知识库地图生成。",
        "",
        "## 一、数据规模与四池分布",
        "",
        "| 检索池 (`knowledge_pool`) | 文档数 | 占比 | 切块数 (`chunks`) | 用途与检索建议 |",
        "| --- | ---: | ---: | ---: | --- |",
    ]
    total_docs = max(t["documents"], 1)
    for pname in ("core", "academic", "news_archive", "publicity"):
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
        f"- **核心服务站首轮正文偏少（<50 篇）**：" + "、".join(
            f"`{h['host']}`({h['name']} {h['crawled_webpages']}篇)" for h in coverage_gaps["thin_key_service_hosts"]
        ),
        f"- **附件链接总计**：{coverage_gaps['attachment_link_totals'].get('total_links', 0):,} 条，"
        f"其中已可读入库 **{coverage_gaps['attachment_link_totals'].get('readable_docs', 0):,}** 份，其余明细见 `kb_catalog/coverage_gaps.json`。",
        "",
        "## 六、下游存储与召回层数据契约（字段说明）",
        "",
        "### 1. `documents.jsonl.gz`（每行一篇完整文档，网页与附件同构）",
        "- **标识与溯源**：`doc_id`（`DOC-...` / `ATT-...`）、`url`、`host`、`source`、`content_hash`（供增量 upsert）",
        "- **标题与简介**：`title_raw`（权威原名，引用用）、`title_clean`、`title_normalized`（M2 精加工覆盖此字段）、`summary`、`summary_source`（M1 为 `rule`，M2 升级为 `ollama:...`）、`body_clean`",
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
    database: Path | None = None,
    sqlite_extract_path: Path | None = None,
    rescued_cache_path: Path | None = None,
    registry_path: Path | None = None,
    as_of: str = "2026-11-25",
    expected: dict | None = None,
) -> dict:
    """执行 M1 构建、写出全部交付件并可选执行 SHA-256 回放校验。"""
    if out_dir.exists() and any(out_dir.iterdir()):
        raise SystemExit(f"输出目录已存在且非空：{out_dir}")

    all_docs, repair_stats, quality_summary, sqlite_data, registry_map = build_m1_dataset(
        quality_dir,
        database=database,
        sqlite_extract_path=sqlite_extract_path,
        rescued_cache_path=rescued_cache_path,
        registry_path=registry_path,
        as_of=as_of,
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    catalog_dir = out_dir / "kb_catalog"
    catalog_dir.mkdir(parents=True, exist_ok=True)

    extract_out = out_dir / "sqlite_extract.json.gz"
    _write_json_gz(extract_out, sqlite_data)

    docs_path = out_dir / "documents.jsonl.gz"
    chunks_path = out_dir / "chunks.jsonl.gz"

    _write_jsonl_gz(docs_path, all_docs)

    chunk_counts: Counter = Counter()

    def chunk_stream():
        for doc in all_docs:
            for ch in chunker.chunk_document(doc):
                chunk_counts["total"] += 1
                chunk_counts[ch["knowledge_pool"]] += 1
                yield ch

    _write_jsonl_gz(chunks_path, chunk_stream())

    kb_manifest, sources_catalog, coverage_gaps = catalog.build_catalogs(
        all_docs,
        dict(chunk_counts),
        registry_map,
        sqlite_data,
        as_of=as_of,
        quality_summary=quality_summary,
        repair_stats=repair_stats,
    )

    manifest_path = catalog_dir / "kb_manifest.json"
    sources_path = catalog_dir / "sources_catalog.json"
    gaps_path = catalog_dir / "coverage_gaps.json"
    report_path = out_dir / "m1_report.md"

    snapshots.write_json(manifest_path, kb_manifest)
    snapshots.write_json(sources_path, sources_catalog)
    snapshots.write_json(gaps_path, coverage_gaps)
    wechat_payload = sqlite_data.get("wechat", {})
    if wechat_payload:
        account_catalog = wechat_kb.build_account_catalog(wechat_payload, all_docs)
        snapshots.write_json(catalog_dir / "wechat_accounts_catalog.json", account_catalog)
        kb_manifest["wechat_accounts_catalog"] = "kb_catalog/wechat_accounts_catalog.json"
        coverage_gaps["wechat"] = {"discovery_complete": False, "counts": account_catalog["counts"], "pauses": account_catalog["pauses"]}
        snapshots.write_json(manifest_path, kb_manifest)
        snapshots.write_json(gaps_path, coverage_gaps)
    report_path.write_text(render_m1_report(kb_manifest, sources_catalog, coverage_gaps), encoding="utf-8")

    kb_root = Path(__file__).resolve().parent
    code_files = [
        kb_root / "cleaner.py",
        kb_root / "classifier.py",
        kb_root / "chunker.py",
        kb_root / "catalog.py",
        kb_root / "builder.py",
        kb_root.parent / "ccnu_build_kb_m1.py",
    ]
    code_sha = {p.name: snapshots.sha256_file(p) for p in code_files if p.exists()}

    output_sha = {
        "documents.jsonl.gz": snapshots.sha256_file(docs_path),
        "chunks.jsonl.gz": snapshots.sha256_file(chunks_path),
        "kb_catalog/kb_manifest.json": snapshots.sha256_file(manifest_path),
        "kb_catalog/sources_catalog.json": snapshots.sha256_file(sources_path),
        "kb_catalog/coverage_gaps.json": snapshots.sha256_file(gaps_path),
        "m1_report.md": snapshots.sha256_file(report_path),
    }
    if wechat_payload:
        output_sha["kb_catalog/wechat_accounts_catalog.json"] = snapshots.sha256_file(catalog_dir / "wechat_accounts_catalog.json")

    run_manifest = {
        "schema_version": 1,
        "stage": "M1",
        "created_at_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "python": sys.version.split()[0],
        "as_of": as_of,
        "quality_dir": str(quality_dir.resolve()),
        "quality_decisions_sha256": snapshots.sha256_file(quality_dir / "decisions.jsonl"),
        "db_path": str(database.resolve()) if database else "",
        "sqlite_extract_sha256": snapshots.sha256_file(extract_out),
        "registry_path": str(registry_path.resolve()) if registry_path else "",
        "registry_sha256": snapshots.sha256_file(registry_path) if registry_path and registry_path.exists() else "",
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
        if expected.get("sqlite_extract_sha256") and expected["sqlite_extract_sha256"] != run_manifest["sqlite_extract_sha256"]:
            raise SystemExit("回放失败：冻结 SQLite 提取快照 SHA-256 不一致。")
        for key, digest in expected.get("output_sha256", {}).items():
            if output_sha.get(key) != digest:
                raise SystemExit(f"回放失败：输出文件 {key} 的 SHA-256 不一致。")
        print("M1 全库文档、切块、全局目录和报告的 SHA-256 均一致。")

    return run_manifest
