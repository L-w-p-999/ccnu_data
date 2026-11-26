"""网站可达性探测与公众号候选线索发现。"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from .html_extractors import (
    find_relevant_internal_pages,
    find_wechat_candidates,
    parse_page,
)
from .http_client import fetch_url
from .utils import stable_id


def _classify_access(status_code: int | None, final_url: str, text: str, error: str) -> tuple[str, str, str]:
    """把底层 HTTP 结果转换为业务可理解的访问与采集状态。"""

    lowered_url = final_url.lower()
    sample = text[:20_000].lower()
    if status_code is None:
        return "网络错误", "待复核", "未知"
    if status_code == 403:
        return "HTTP 403", "待授权", "未知"
    if status_code in {404, 410}:
        return f"HTTP {status_code}", "暂缓", "可能停用"
    if not 200 <= status_code < 300:
        return f"HTTP {status_code}", "待复核", "未知"
    if "captcha" in lowered_url or "验证码" in sample or "wappoc_appmsgcaptcha" in sample:
        return "验证码", "待授权", "活跃"
    if any(token in lowered_url for token in ("/login", "passport", "authserver")):
        return "登录", "待授权", "活跃"
    if error:
        return "响应异常", "待复核", "未知"
    return "可访问", "可采集", "活跃"


def _probe_one(website: dict[str, str], checked_at: str) -> tuple[dict[str, str], list[dict[str, str]]]:
    """探测一个网站，并在有限范围内寻找公众号相关页面。"""

    updated = dict(website)
    result = fetch_url(website["entry_url"])
    access_status, collection_status, current_status = _classify_access(
        result.status_code, result.final_url, result.text, result.error
    )
    updated.update(
        {
            "final_url": result.final_url,
            "http_status": "" if result.status_code is None else str(result.status_code),
            "content_type": result.content_type,
            "access_status": access_status,
            "collection_status": collection_status,
            "current_status": current_status,
            "probe_error": result.error,
            "checked_at": checked_at,
        }
    )

    candidates: list[dict[str, str]] = []
    if not result.succeeded or "html" not in result.content_type or not result.text:
        return updated, candidates

    first_page = parse_page(result.text, result.final_url)
    updated["page_title"] = first_page.title
    pages = [(result.final_url, first_page)]

    # 每个网站最多继续读取两个相关页面，并在同一网站内串行、短暂停顿，避免
    # 对校方站点造成不必要的并发压力。
    for related_url in find_relevant_internal_pages(first_page, result.final_url, limit=2):
        time.sleep(0.2)
        related_result = fetch_url(related_url)
        if related_result.succeeded and "html" in related_result.content_type and related_result.text:
            pages.append(
                (related_result.final_url, parse_page(related_result.text, related_result.final_url))
            )

    seen: set[tuple[str, str]] = set()
    type_limits = {
        "公众号文章链接": 3,
        "公众号二维码候选": 10,
        "公众号相关链接": 5,
        "公众号文字线索": 5,
    }
    type_counts: dict[str, int] = {}
    for page_url, page in pages:
        for candidate in find_wechat_candidates(page, page_url):
            candidate_type = candidate["candidate_type"]
            key = (candidate_type, candidate["candidate_value"])
            if key in seen:
                continue
            if type_counts.get(candidate_type, 0) >= type_limits.get(candidate_type, 5):
                continue
            seen.add(key)
            type_counts[candidate_type] = type_counts.get(candidate_type, 0) + 1
            candidate_id = stable_id(
                "WXC",
                website["website_id"],
                candidate_type,
                candidate["candidate_value"],
            )
            candidates.append(
                {
                    "candidate_id": candidate_id,
                    "website_id": website["website_id"],
                    **candidate,
                    "evidence_level": "B" if candidate["candidate_type"] != "公众号文字线索" else "C",
                    "review_status": "待人工核验",
                    "captured_at": checked_at,
                }
            )
    return updated, candidates


def probe_websites(
    websites: list[dict[str, str]], checked_at: str, max_workers: int = 8
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """并行探测不同目标网站，输出更新后的网站表与公众号候选表。"""

    updated_by_id: dict[str, dict[str, str]] = {}
    candidates: list[dict[str, str]] = []
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(_probe_one, website, checked_at): website["website_id"]
            for website in websites
        }
        for future in as_completed(futures):
            website, discovered = future.result()
            updated_by_id[website["website_id"]] = website
            candidates.extend(discovered)

    # 恢复权威名录中的稳定顺序，避免并发完成先后导致 CSV 每次大幅变化。
    updated = [updated_by_id[item["website_id"]] for item in websites]
    candidates.sort(key=lambda item: (item["website_id"], item["candidate_type"], item["candidate_value"]))
    return updated, candidates

