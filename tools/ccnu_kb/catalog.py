"""M1 全局知识库地图生成（kb_manifest / sources_catalog / coverage_gaps）。"""

from __future__ import annotations

from collections import Counter, defaultdict
from urllib.parse import urlsplit

from ccnu_kb.classifier import DOC_TYPE_ZH, resolve_host_info


def build_catalogs(
    docs: list[dict],
    chunk_counts: dict[str, int],
    registry_map: dict[str, dict],
    coverage_raw: dict,
    *,
    as_of: str,
    quality_summary: dict,
    repair_stats: dict,
) -> tuple[dict, dict, dict]:
    """返回 (kb_manifest, sources_catalog, coverage_gaps)。"""
    pool_counts = Counter()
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

        if doc.get("source_kind") == "wechat":
            continue  # 微信来源在独立账号目录中统计，不冒充一个共享域名的官网来源。
        h = doc["host"]
        entry = by_host.get(h)
        if entry is None:
            hinfo = resolve_host_info(h, doc["source"], registry_map)
            entry = {
                "host": h,
                "source_name": doc["source"] or hinfo["official_name"],
                "official_name": hinfo["official_name"],
                "org_group": hinfo["org_group"],
                "authority_tier": hinfo["authority_tier"],
                "responsibility": hinfo["responsibility"],
                "total_docs": 0,
                "webpage_docs": 0,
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
        entry["pool_counts"][doc["knowledge_pool"]] += 1
        entry["doc_type_counts"][doc["doc_type"]] += 1
        pub = doc["published_date"]
        if pub:
            if not entry["min_date"] or pub < entry["min_date"]:
                entry["min_date"] = pub
            if not entry["max_date"] or pub > entry["max_date"]:
                entry["max_date"] = pub

        if doc["knowledge_pool"] == "core" and doc["doc_type"] in ("policy", "guide", "contact", "notice"):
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
        cnt = e["webpage_docs"] if e else 0
        if cnt < 50:
            hinfo = resolve_host_info(h, "", registry_map)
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
            "webpages": webpage_total,
            "attachments": attachment_total,
            "chunks": chunk_counts.get("total", 0),
            "hosts": len(sources_list),
            "version_series": len(series_ids),
        },
        "knowledge_pools": {
            "core": {
                "count": pool_counts["core"],
                "chunks": chunk_counts.get("core", 0),
                "usage": "默认主检索池：校/院规章制度、办事指南、联系方式、近几年事务通知及对应附件。",
            },
            "academic": {
                "count": pool_counts["academic"],
                "chunks": chunk_counts.get("academic", 0),
                "usage": "学术与师资池：教师个人主页与学术讲座/会议信息。",
            },
            "news_archive": {
                "count": pool_counts["news_archive"],
                "chunks": chunk_counts.get("news_archive", 0),
                "usage": "新闻与历史归档池：校园动态报道、历史旧通知与被新版本替代的往年文件，按需扩查。",
            },
            "publicity": {
                "count": pool_counts["publicity"],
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
