"""通过公开搜索结果补充官网内部的公众号证据页面。

搜索引擎只承担候选页发现。所有输出线索都必须重新落到已登记的官方域名页面，
因此第三方结果、名称相似账号和搜索摘要不会直接进入正式台账。
"""

from __future__ import annotations

import time
from collections import defaultdict
from urllib.parse import quote, urlsplit

from .html_extractors import find_wechat_candidates, parse_page
from .http_client import fetch_url
from .utils import normalize_url, stable_id


SEARCH_ENDPOINT = "https://www.so.com/s?q="


def extract_official_result_urls(
    html: str,
    search_url: str,
    allowed_hosts: set[str],
    limit: int = 3,
) -> list[str]:
    """从搜索结果的 ``data-mdurl`` 中挑出已登记官方域名页面。"""

    page = parse_page(html, search_url)
    ranked: list[tuple[int, str]] = []
    seen: set[str] = set()
    for anchor in page.anchors:
        real_url = anchor.attributes.get("data-mdurl", "")
        if not real_url:
            continue
        normalized = normalize_url(real_url)
        host = (urlsplit(normalized).hostname or "").lower()
        if host not in allowed_hosts or normalized in seen:
            continue
        seen.add(normalized)
        searchable = f"{anchor.text} {normalized}"
        # 微信、联系和新媒体相关结果优先；普通主页只作为低优先级回退。
        score = 0
        if any(word in searchable for word in ("微信", "公众号", "新媒体")):
            score += 10
        if any(word in searchable for word in ("联系我们", "关于我们", "关注我们")):
            score += 5
        ranked.append((score, normalized))

    ranked.sort(key=lambda item: item[0], reverse=True)
    return [url for _, url in ranked[:limit]]


def discover_missing_candidates(
    organizations: list[dict[str, str]],
    websites: list[dict[str, str]],
    relations: list[dict[str, str]],
    existing_candidates: list[dict[str, str]],
    checked_at: str,
    max_queries: int = 90,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """针对当前无线索组织搜索并核验少量官方结果页。"""

    website_by_id = {item["website_id"]: item for item in websites}
    organization_sites: dict[str, set[str]] = defaultdict(set)
    for relation in relations:
        organization_sites[relation["organization_id"]].add(relation["website_id"])

    organizations_with_candidates: set[str] = set()
    site_organizations: dict[str, set[str]] = defaultdict(set)
    for organization_id, website_ids in organization_sites.items():
        for website_id in website_ids:
            site_organizations[website_id].add(organization_id)
    for candidate in existing_candidates:
        organizations_with_candidates.update(site_organizations.get(candidate["website_id"], set()))

    all_candidates = list(existing_candidates)
    warnings: list[dict[str, str]] = []
    candidate_keys = {
        (item["website_id"], item["candidate_type"], item["candidate_value"])
        for item in existing_candidates
    }
    scanned_sources = {normalize_url(item["source_url"]) for item in existing_candidates}
    query_count = 0

    for organization in organizations:
        organization_id = organization["organization_id"]
        if organization_id in organizations_with_candidates or query_count >= max_queries:
            continue

        website_ids = organization_sites.get(organization_id, set())
        allowed_hosts = {
            website_by_id[website_id]["canonical_host"].lower()
            for website_id in website_ids
            if website_id in website_by_id and website_by_id[website_id]["canonical_host"]
        }
        if not allowed_hosts:
            continue

        query = f"华中师范大学 {organization['organization_name']} 微信公众号"
        search_url = SEARCH_ENDPOINT + quote(query)
        if query_count:
            time.sleep(0.6)
        query_count += 1
        search_result = fetch_url(search_url)
        if not search_result.succeeded or not search_result.text:
            warnings.append(
                {
                    "warning_type": "搜索发现失败",
                    "source_url": search_url,
                    "message": search_result.error or f"HTTP {search_result.status_code}",
                }
            )
            continue
        if "安全验证" in search_result.text or "请输入验证码" in search_result.text:
            warnings.append(
                {
                    "warning_type": "搜索触发验证",
                    "source_url": search_url,
                    "message": "停止使用该页结果，未把验证页面计为目标",
                }
            )
            continue

        result_urls = extract_official_result_urls(
            search_result.text, search_result.final_url, allowed_hosts, limit=3
        )
        for result_url in result_urls:
            if result_url in scanned_sources:
                continue
            scanned_sources.add(result_url)
            time.sleep(0.2)
            page_result = fetch_url(result_url)
            if not page_result.succeeded or "html" not in page_result.content_type or not page_result.text:
                continue
            page = parse_page(page_result.text, page_result.final_url)
            page_candidates = find_wechat_candidates(page, page_result.final_url)
            for candidate in page_candidates:
                # 搜索补漏只保留强线索。普通公众号文章可能是转载，仍然进入人工
                # 审核，但每个结果页最多保存三条以控制审核规模。
                if candidate["candidate_type"] == "公众号文章链接":
                    article_count = sum(
                        1
                        for item in page_candidates[: page_candidates.index(candidate) + 1]
                        if item["candidate_type"] == "公众号文章链接"
                    )
                    if article_count > 3:
                        continue
                for website_id in website_ids:
                    website = website_by_id.get(website_id)
                    if not website or website["canonical_host"].lower() != (
                        urlsplit(page_result.final_url).hostname or ""
                    ).lower():
                        continue
                    key = (
                        website_id,
                        candidate["candidate_type"],
                        candidate["candidate_value"],
                    )
                    if key in candidate_keys:
                        continue
                    candidate_keys.add(key)
                    all_candidates.append(
                        {
                            "candidate_id": stable_id("WXC", *key),
                            "website_id": website_id,
                            **candidate,
                            "context": f"搜索补漏：{query} | {candidate['context']}",
                            "evidence_level": (
                                "B" if candidate["candidate_type"] != "公众号文字线索" else "C"
                            ),
                            "review_status": "待人工核验",
                            "captured_at": checked_at,
                        }
                    )

    all_candidates.sort(
        key=lambda item: (item["website_id"], item["candidate_type"], item["candidate_value"])
    )
    return all_candidates, warnings

