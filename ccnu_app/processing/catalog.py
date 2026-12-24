"""组织知识库的文档关系与来源目录。构建和验收共用同一套附件关联规则。"""

from __future__ import annotations

from collections import Counter, defaultdict
from urllib.parse import urlsplit

from ccnu_app.config import Knowledge
from ccnu_app.processing import classifier, cleaner
from ccnu_app.processing.classifier import DOC_TYPE_ZH, resolve_host_info
from ccnu_app.selection import rules as selection_rules


def build_catalogs(
    docs: list[dict],
    chunk_counts: dict[str, int],
    host_map: dict[str, dict],
    coverage_raw: dict,
    *,
    as_of: str,
    quality_summary: dict,
    repair_stats: dict,
    knowledge,
) -> tuple[dict, dict, dict]:
    """返回 (kb_manifest, sources_catalog, coverage_gaps)。"""
    pool_counts = Counter()
    searchable_counts = Counter()
    doc_type_counts = Counter()
    tier_counts = Counter()
    visibility_counts = Counter()
    year_counts = Counter()
    webpage_total = 0
    attachment_total = 0
    series_ids = set()

    by_host: dict[str, dict] = {}
    core_titles_by_host: dict[str, list[tuple[int, str, str]]] = defaultdict(list)

    for doc in docs:
        pool_counts[doc["knowledge_pool"]] += 1
        # 仅供溯源的父页进入主表总量，不计入可检索规模、薄弱站点正文数和示例。
        searchable = doc.get("retrieval_enabled", True)
        if searchable:
            searchable_counts[doc["knowledge_pool"]] += 1
        doc_type_counts[doc["doc_type"]] += 1
        tier_counts[str(doc["authority_tier"])] += 1
        visibility_counts[doc["visibility"]] += 1
        y = doc["published_date"][:4] if doc["published_date"] else "unknown"
        year_counts[y] += 1
        if doc["doc_type"] == "attachment":
            attachment_total += 1
        else:
            webpage_total += 1
        if doc.get("series_id"):
            series_ids.add(doc["series_id"])

        h = doc["host"]
        entry = by_host.get(h)
        if entry is None:
            hinfo = resolve_host_info(h, doc["source"], host_map, knowledge)
            entry = {
                "host": h,
                "source_name": doc["source"] or hinfo["official_name"],
                "official_name": hinfo["official_name"],
                "org_group": hinfo["org_group"],
                "authority_tier": hinfo["authority_tier"],
                "responsibility": hinfo["responsibility"],
                "total_docs": 0,
                "webpage_docs": 0,
                "searchable_webpages": 0,
                "attachment_docs": 0,
                "pool_counts": Counter(),
                "doc_type_counts": Counter(),
                "min_date": "",
                "max_date": "",
            }
            by_host[h] = entry

        entry["total_docs"] += 1
        if doc["doc_type"] == "attachment":
            entry["attachment_docs"] += 1
        else:
            entry["webpage_docs"] += 1
            entry["searchable_webpages"] += int(searchable)
        entry["pool_counts"][doc["knowledge_pool"]] += 1
        entry["doc_type_counts"][doc["doc_type"]] += 1
        pub = doc["published_date"]
        if pub:
            if not entry["min_date"] or pub < entry["min_date"]:
                entry["min_date"] = pub
            if not entry["max_date"] or pub > entry["max_date"]:
                entry["max_date"] = pub

        if searchable and doc["knowledge_pool"] == "core" and doc["doc_type"] in ("policy", "guide", "contact", "notice"):
            prio = {"policy": 0, "guide": 1, "contact": 2, "notice": 3}.get(doc["doc_type"], 4)
            core_titles_by_host[h].append((prio, pub or "0000-00-00", doc["title_clean"]))

    att_gap_by_host = coverage_raw.get("attachment_gaps_by_host", {})
    sources_list = []
    for h, entry in by_host.items():
        cands = sorted(core_titles_by_host.get(h, []), key=lambda x: (x[0], -int(x[1][:4]) if x[1][:4].isdigit() else 0, x[2]))
        seen_t: set[str] = set()
        samples: list[str] = []
        for _, _, t in cands:
            if t not in seen_t:
                seen_t.add(t)
                samples.append(t)
                if len(samples) >= 5:
                    break
        gap_info = att_gap_by_host.get(h, {})
        sources_list.append({
            "host": h,
            "source_name": entry["source_name"],
            "official_name": entry["official_name"],
            "org_group": entry["org_group"],
            "authority_tier": entry["authority_tier"],
            "responsibility": entry["responsibility"],
            "total_docs": entry["total_docs"],
            "webpage_docs": entry["webpage_docs"],
            "searchable_webpages": entry["searchable_webpages"],
            "attachment_docs": entry["attachment_docs"],
            "missing_attachment_links": gap_info.get("missing", 0),
            "pool_counts": dict(entry["pool_counts"].most_common()),
            "doc_type_counts": dict(entry["doc_type_counts"].most_common()),
            "date_range": [entry["min_date"], entry["max_date"]],
            "sample_core_titles": samples,
        })

    sources_list.sort(key=lambda x: (x["authority_tier"], -x["pool_counts"].get("core", 0), -x["total_docs"], x["host"]))

    sources_catalog = {
        "schema_version": 1,
        "as_of": as_of,
        "total_hosts": len(sources_list),
        "org_group_counts": dict(Counter(s["org_group"] for s in sources_list).most_common()),
        "sources": sources_list,
    }

    # 识别高价值校级核心服务站点中采集偏薄的来源，向 Agent 诚实披露盲区
    key_service_hosts = {
        "jwc.ccnu.edu.cn", "gs.ccnu.edu.cn", "nisc.ccnu.edu.cn", "xgb.ccnu.edu.cn",
        "zizhu.ccnu.edu.cn", "cwc.ccnu.edu.cn", "hr.ccnu.edu.cn", "houqin.ccnu.edu.cn",
        "hosp.ccnu.edu.cn", "bwc.ccnu.edu.cn", "archives.ccnu.edu.cn", "zjc.ccnu.edu.cn",
        "zs.ccnu.edu.cn", "xlzx.ccnu.edu.cn", "career.ccnu.edu.cn", "xxb.ccnu.edu.cn",
    }
    thin_key_hosts = []
    for h in sorted(key_service_hosts):
        e = by_host.get(h)
        cnt = e["searchable_webpages"] if e else 0
        if cnt < 50:
            hinfo = resolve_host_info(h, "", host_map, knowledge)
            thin_key_hosts.append({
                "host": h,
                "name": hinfo["official_name"],
                "responsibility": hinfo["responsibility"],
                "crawled_webpages": cnt,
                "crawled_attachments": e["attachment_docs"] if e else 0,
                "note": "该核心服务站点首轮入库正文偏少（多因验证码/权限/登录限制），检索无结果时应提示用户访问官网核验。",
            })

    coverage_gaps = {
        "schema_version": 1,
        "as_of": as_of,
        "paused_hosts": coverage_raw.get("paused_hosts", []),
        "thin_key_service_hosts": thin_key_hosts,
        "attachment_link_totals": coverage_raw.get("attachment_link_totals", {}),
        "top_missing_attachment_hosts": sorted(
            [
                {"host": h, **vals}
                for h, vals in att_gap_by_host.items()
                if vals.get("missing", 0) > 0
            ],
            key=lambda x: (-x["missing"], x["host"]),
        )[:25],
        "filtered_low_quality_webpages": quality_summary.get("filtered_total", 0),
        "filtered_attachment_wrappers_rescued_via_attachments": repair_stats.get("attachments_from_wrapper_parents", 0),
    }

    kb_manifest = {
        "schema_version": 1,
        "stage": "M1",
        "as_of": as_of,
        "description": "华中师范大学 Agentic 知识库数据层（M1：清洗修复 + 四池分层 + 附件双向关联 + 版本链 + 上下文切块）。",
        "totals": {
            "documents": len(docs),
            "searchable_documents": sum(searchable_counts.values()),
            "webpages": webpage_total,
            "attachments": attachment_total,
            "chunks": chunk_counts.get("total", 0),
            "hosts": len(sources_list),
            "version_series": len(series_ids),
        },
        "knowledge_pools": {
            "core": {
                "count": pool_counts["core"],
                "searchable_count": searchable_counts["core"],
                "chunks": chunk_counts.get("core", 0),
                "usage": "默认主检索池：校/院规章制度、办事指南、联系方式、近几年事务通知及对应附件。",
            },
            "academic": {
                "count": pool_counts["academic"],
                "searchable_count": searchable_counts["academic"],
                "chunks": chunk_counts.get("academic", 0),
                "usage": "学术与师资池：教师个人主页与学术讲座/会议信息。",
            },
            "news_archive": {
                "count": pool_counts["news_archive"],
                "searchable_count": searchable_counts["news_archive"],
                "chunks": chunk_counts.get("news_archive", 0),
                "usage": "新闻与历史归档池：校园动态报道、历史旧通知与被新版本替代的往年文件，按需扩查。",
            },
            "publicity": {
                "count": pool_counts["publicity"],
                "searchable_count": searchable_counts["publicity"],
                "chunks": chunk_counts.get("publicity", 0),
                "usage": "个体名单公示隔离池：拟录取/成绩/获奖/招聘结果名单，默认与通用问答隔离。",
            },
        },
        "doc_type_counts": dict(doc_type_counts.most_common()),
        "doc_type_labels": DOC_TYPE_ZH,
        "authority_tier_counts": dict(sorted(tier_counts.items())),
        "visibility_counts": dict(visibility_counts.most_common()),
        "year_counts": dict(sorted(year_counts.items(), reverse=True)),
        "repair_summary": repair_stats,
        "recommended_agent_tools": [
            {"tool": "get_kb_map", "source_files": ["kb_catalog/kb_manifest.json", "kb_catalog/sources_catalog.json", "kb_catalog/coverage_gaps.json"]},
            {"tool": "search_kb", "source_files": ["chunks.jsonl.gz", "documents.jsonl.gz"], "default_pool": "core"},
            {"tool": "read_doc", "source_files": ["documents.jsonl.gz"]},
            {"tool": "get_doc_relations", "fields": ["attachments", "parent_doc_id", "series_id", "latest_in_series_doc_id", "outbound_doc_ids"]},
        ],
    }

    return kb_manifest, sources_catalog, coverage_gaps


def resolve_parent_url(raw_url: str, web_by_url: dict, decisions: dict, absorbed: dict) -> str:
    """先使用原页，再沿质量去重或分页映射找实际保留的父文档。"""
    current = raw_url
    visited = set()
    while current and current not in visited:
        if current in web_by_url:
            return current
        visited.add(current)
        current = decisions.get(current, {}).get("canonical_url") or absorbed.get(current, "")
    # 映射缺目标或成环时保留官方原始网址，后续可以依据存档补父页。
    return raw_url


def build_reference_parent(url: str, decision: dict, archive: dict | None, attachment: dict,
                           host_map: dict, as_of: str, rules: Knowledge) -> dict | None:
    """依据已采集的父页构建可直读的溯源文档，避免把空正文投进搜索索引。"""
    if not url or (archive is None and not decision):
        return None
    host = (urlsplit(url).hostname or "").lower()
    if not host or urlsplit(url).scheme not in ("http", "https"):
        return None
    html = archive or {}
    source = decision.get("source") or attachment.get("legacy_source", "")
    meta = classifier.resolve_host_info(host, source, host_map, rules)
    source = source or meta["official_name"]
    raw_title = decision.get("title") or html.get("html_heading") or html.get("html_title") or ""
    title = selection_rules.base_title(raw_title, source) if raw_title else url
    published = decision.get("published") or html.get("html_date") or attachment.get("legacy_published") or ""
    flags = decision.get("quality_flags", [])
    isolated = "INDIVIDUAL_PUBLICITY" in flags or selection_rules.is_individual_publicity(raw_title)
    status = decision.get("decision", "archived_parent")
    doc_type, temporal_type = classifier.classify_webpage_type(
        url, title, "", selection_rules.KEEP_INDIVIDUAL_REVIEW if isolated else status, meta["org_group"]
    )
    return {
        "doc_id": cleaner.make_webpage_id(url), "url": url, "host": host, "source": source,
        "org_group": meta["org_group"], "authority_tier": meta["authority_tier"],
        "title_raw": raw_title, "title_clean": title, "title_normalized": title,
        "title_repair_source": "parent_metadata", "needs_llm_title": False,
        "published_raw": published, "published_date": cleaner.normalize_date_str(published, as_of=as_of),
        "date_repair_source": "parent_metadata" if published else "unresolved",
        "doc_type": doc_type, "semantic_type": doc_type, "temporal_type": temporal_type,
        "knowledge_pool": "", "visibility": "public_isolated" if doc_type == "publicity" else "public",
        "quality_decision": status, "quality_flags": flags, "retrieval_enabled": False,
        "body_clean": "", "cleaned_chars": 0, "summary": "", "summary_source": "rule",
        "parent_doc_id": "", "parent_url": "", "parent_title": "", "file_kind": "",
        "parse_status": "仅父页元数据", "attachments": [], "merged_part_urls": [], "outbound_doc_ids": [],
    }


def sync_attachment_links(web_records: list[dict], attachments: list[dict], links_by_parent: dict) -> None:
    """以附件最终父 ID 同步反向链接，保留未取得正文的官网原件入口。"""
    web_by_id = {doc["doc_id"]: doc for doc in web_records}
    parent_by_attachment = {doc["doc_id"]: doc["parent_doc_id"] for doc in attachments}
    source_links = {
        link["attachment_doc_id"]: link
        for links in links_by_parent.values() for link in links if link["attachment_doc_id"]
    }
    reverse_ids: set[str] = set()
    for doc in web_records:
        links = []
        for link in doc["attachments"]:
            aid = link["attachment_doc_id"]
            if not aid or (parent_by_attachment.get(aid) == doc["doc_id"] and aid not in reverse_ids):
                links.append(link)
                if aid:
                    reverse_ids.add(aid)
        doc["attachments"] = links

    # 代表页可能原本没有附件，旧版 PDF 也可能没有登记入口，两种情况都补齐反向引用。
    for doc in attachments:
        aid = doc["doc_id"]
        if doc["parent_doc_id"] and aid not in reverse_ids:
            parent = web_by_id[doc["parent_doc_id"]]
            link = source_links.get(aid) or {
                "attachment_doc_id": aid, "url": doc["url"], "name": doc["title_raw"] or doc["title_clean"],
                "kind": doc["file_kind"], "status": doc["parse_status"], "has_text": True,
            }
            parent["attachments"].append(link)


def count_relation_issues(webpages: dict, parents: dict, reverse: dict) -> dict[str, int]:
    """验收时同时核对网页主键、原件回链与显式记录的无来源附件。"""
    urls = set(webpages.values())
    counts = {"unresolved": 0, "missing": 0, "invalid_parent": 0, "invalid_backlink": 0}
    for aid, (parent_id, parent_url, status) in parents.items():
        if not parent_id:
            if status == "orphan_parent" and parent_url not in urls:
                counts["unresolved"] += 1
            else:
                counts["missing"] += 1
        elif webpages.get(parent_id) != parent_url or parent_id not in webpages:
            counts["invalid_parent"] += 1
        elif reverse.get(aid, set()) != {parent_id}:
            counts["invalid_backlink"] += 1
    counts["invalid_backlink"] += sum(aid not in parents or not parents[aid][0] for aid in reverse)
    return counts
