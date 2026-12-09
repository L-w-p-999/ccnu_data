"""附件父页解析、溯源文档和双向链接，供 M1 构建与交付验收共用。"""

from urllib.parse import urlsplit

from ccnu_kb import classifier, cleaner
from ccnu_selection import quality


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
                           registry_map: dict, as_of: str) -> dict | None:
    """依据已采集的父页构建可直读的溯源文档，避免把空正文投进搜索索引。"""
    if not url or (archive is None and not decision):
        return None
    host = (urlsplit(url).hostname or "").lower()
    if not host or urlsplit(url).scheme not in ("http", "https"):
        return None
    html = archive or {}
    source = decision.get("source") or attachment.get("legacy_source", "")
    meta = classifier.resolve_host_info(host, source, registry_map)
    source = source or meta["official_name"]
    raw_title = decision.get("title") or html.get("html_heading") or html.get("html_title") or ""
    title = quality.base_title(raw_title, source) if raw_title else url
    published = decision.get("published") or html.get("html_date") or attachment.get("legacy_published") or ""
    flags = decision.get("quality_flags", [])
    isolated = "INDIVIDUAL_PUBLICITY" in flags or quality.is_individual_publicity(raw_title)
    status = decision.get("decision", "archived_parent")
    doc_type, temporal_type = classifier.classify_webpage_type(
        url, title, "", quality.KEEP_INDIVIDUAL_REVIEW if isolated else status, meta["org_group"]
    )
    return {
        "doc_id": cleaner.make_webpage_id(url), "url": url, "host": host, "source": source,
        "org_group": meta["org_group"], "authority_tier": meta["authority_tier"],
        "title_raw": raw_title, "title_clean": title, "title_normalized": title,
        "title_repair_source": "parent_metadata", "needs_llm_title": False,
        "published_raw": published, "published_date": cleaner.normalize_date_str(published, as_of=as_of),
        "date_repair_source": "parent_metadata" if published else "unresolved",
        "doc_type": doc_type, "semantic_type": doc_type, "temporal_type": temporal_type,
        "knowledge_pool": "", "visibility": "public_isolated" if isolated else "public",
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
