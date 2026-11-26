"""按组织汇总官网和公众号候选覆盖情况。"""

from __future__ import annotations

from collections import Counter, defaultdict


def build_organization_coverage(
    organizations: list[dict[str, str]],
    websites: list[dict[str, str]],
    relations: list[dict[str, str]],
    candidates: list[dict[str, str]],
    account_relations: list[dict[str, str]],
) -> list[dict[str, str]]:
    """生成逐组织核验视图，避免用全局候选总数掩盖单位级漏项。"""

    website_by_id = {item["website_id"]: item for item in websites}
    organization_sites: dict[str, set[str]] = defaultdict(set)
    organizations_by_site: dict[str, set[str]] = defaultdict(set)
    for relation in relations:
        organization_sites[relation["organization_id"]].add(relation["website_id"])
        organizations_by_site[relation["website_id"]].add(relation["organization_id"])

    candidate_types_by_org: dict[str, Counter[str]] = defaultdict(Counter)
    for candidate in candidates:
        for organization_id in organizations_by_site.get(candidate["website_id"], set()):
            candidate_types_by_org[organization_id][candidate["candidate_type"]] += 1
    account_counts = Counter(item["organization_id"] for item in account_relations)

    coverage: list[dict[str, str]] = []
    for organization in organizations:
        organization_id = organization["organization_id"]
        website_ids = organization_sites.get(organization_id, set())
        accessible_count = sum(
            1
            for website_id in website_ids
            if website_by_id.get(website_id, {}).get("access_status") == "可访问"
        )
        type_counts = candidate_types_by_org[organization_id]
        candidate_count = sum(type_counts.values())
        coverage.append(
            {
                "organization_id": organization_id,
                "organization_name": organization["organization_name"],
                "organization_type": organization["organization_type"],
                "website_count": str(len(website_ids)),
                "accessible_website_count": str(accessible_count),
                "wechat_candidate_count": str(candidate_count),
                "qr_candidate_count": str(type_counts["公众号二维码候选"]),
                "article_candidate_count": str(type_counts["公众号文章链接"]),
                "official_account_count": str(account_counts[organization_id]),
                "wechat_review_status": (
                    "已确认正式公众号"
                    if account_counts[organization_id]
                    else "发现线索，待人工核验"
                    if candidate_count
                    else "未自动发现，需人工核验"
                ),
                "checked_at": organization["checked_at"],
            }
        )
    return coverage

