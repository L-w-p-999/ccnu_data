"""从单位官网明确文字中确认公众号名称并生成正式账号记录。"""

from __future__ import annotations

import re
from collections import defaultdict

from .utils import stable_id


ACCOUNT_NAME_PATTERNS = (
    # 例如“微信公众号：生科好故事”。冒号是强约束，可避免把后续导航文字
    # 错认成账号名称。
    re.compile(r"微信公众号\s*[：:]\s*([^\s|，。；;：:]{2,40})"),
    # 例如“‘华中师范大学校史馆’微信公众号粉丝数量突破1万”。
    re.compile(r"[“‘]([^”’]{2,40})[”’]\s*微信公众号"),
    # 例如二维码 alt 文本“微信扫一扫，关注华中师范大学幼儿园小助手”。
    re.compile(r"关注([\u4e00-\u9fffA-Za-z0-9·（）()_-]{2,40})(?:\s|$)"),
)


def extract_account_name(context: str) -> str:
    """仅从具有明确语法边界的官网文字中提取公众号名称。"""

    for pattern in ACCOUNT_NAME_PATTERNS:
        match = pattern.search(context)
        if not match:
            continue
        name = match.group(1).strip("“”‘’：:，,。 ")
        if name and not name.lower().startswith(("http", "www")):
            return name
    return ""


def confirm_explicit_accounts(
    relations: list[dict[str, str]],
    candidates: list[dict[str, str]],
    checked_at: str,
) -> tuple[
    list[dict[str, str]],
    list[dict[str, str]],
    list[dict[str, str]],
]:
    """把官网明确展示名称的候选升级为 A 级正式公众号。

    返回正式账号、组织账号关系和新增证据。认证主体、微信号与 ``biz`` 尚无法
    从公开网页取得时保持为空，不能用推测值填充。
    """

    organizations_by_site: dict[str, set[str]] = defaultdict(set)
    for relation in relations:
        organizations_by_site[relation["website_id"]].add(relation["organization_id"])

    accounts_by_id: dict[str, dict[str, str]] = {}
    account_relations: list[dict[str, str]] = []
    evidence: list[dict[str, str]] = []
    relation_keys: set[tuple[str, str]] = set()
    evidence_keys: set[tuple[str, str]] = set()

    for candidate in candidates:
        account_name = extract_account_name(candidate["context"])
        if not account_name:
            continue
        for organization_id in organizations_by_site.get(candidate["website_id"], set()):
            account_id = stable_id("WXA", organization_id, account_name)
            accounts_by_id.setdefault(
                account_id,
                {
                    "wechat_account_id": account_id,
                    "display_name": account_name,
                    "wechat_id": "",
                    "verified_subject": "",
                    "biz_id": "",
                    "evidence_level": "A",
                    "account_status": "活跃",
                    "collection_status": "身份已确认，接入待评估",
                    "checked_at": checked_at,
                },
            )

            relation_key = (organization_id, account_id)
            if relation_key not in relation_keys:
                relation_keys.add(relation_key)
                account_relations.append(
                    {
                        "organization_id": organization_id,
                        "wechat_account_id": account_id,
                        "relation_type": "单位官网明确展示",
                        "source_url": candidate["source_url"],
                    }
                )

            evidence_key = (account_id, candidate["source_url"])
            if evidence_key not in evidence_keys:
                evidence_keys.add(evidence_key)
                evidence.append(
                    {
                        "evidence_id": stable_id(
                            "EVI", account_id, "单位官网文字", candidate["source_url"]
                        ),
                        "target_type": "公众号",
                        "target_id": account_id,
                        "evidence_type": "单位官网文字",
                        "evidence_url": candidate["source_url"],
                        "evidence_text": candidate["context"],
                        "captured_at": checked_at,
                        "review_result": "通过",
                        "review_note": "单位官网明确展示公众号名称",
                    }
                )
            candidate["review_status"] = "已提取正式账号"

    accounts = sorted(accounts_by_id.values(), key=lambda item: item["display_name"])
    account_relations.sort(key=lambda item: (item["organization_id"], item["wechat_account_id"]))
    return accounts, account_relations, evidence

