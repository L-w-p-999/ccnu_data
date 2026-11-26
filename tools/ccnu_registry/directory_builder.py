"""从学校权威名录构建组织、网站、关系和证据基础台账。"""

from __future__ import annotations

from urllib.parse import urlsplit

from .config import DIRECTORY_SOURCES, SCHOOL_HOME_URL, SCHOOL_NAME
from .html_extractors import parse_directory
from .http_client import fetch_url
from .utils import normalize_url, stable_id


def _website_type(url: str) -> str:
    """依据入口路径给出保守的网站形态初判，后续允许人工修正。"""

    path = urlsplit(url).path.lower().rstrip("/")
    if not path or path.endswith(("/index.htm", "/index.html", "/index.jsp", "/index.php")):
        return "独立官网"
    if path.endswith((".htm", ".html", ".shtml", ".jsp", ".php")):
        return "官网子栏目"
    return "独立官网"


def _clean_anchor_name(value: str, fallback: str) -> str:
    """清理名录链接前的项目符号，不猜测或拆分机构正式名称。"""

    cleaned = value.replace("◆", "", 1).strip().strip("、，, ")
    return cleaned or fallback


def build_directory_registry(checked_at: str) -> dict[str, list[dict[str, str]]]:
    """读取三张权威名录并生成首层台账。

    返回值使用普通字典列表，便于直接导出 CSV，也便于后续探测阶段在不依赖
    数据库的情况下补充字段。
    """

    organizations: list[dict[str, str]] = []
    websites_by_url: dict[str, dict[str, str]] = {}
    organization_websites: list[dict[str, str]] = []
    evidence: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    school_org_id = "CCNU-ROOT"
    school_website_id = stable_id("WEB", normalize_url(SCHOOL_HOME_URL))
    organizations.append(
        {
            "organization_id": school_org_id,
            "organization_name": SCHOOL_NAME,
            "organization_type": "学校主体",
            "directory_name": "学校主站",
            "directory_url": SCHOOL_HOME_URL,
            "directory_entry_url": SCHOOL_HOME_URL,
            "review_status": "已确认",
            "checked_at": checked_at,
        }
    )
    websites_by_url[normalize_url(SCHOOL_HOME_URL)] = _new_website(
        school_website_id, SCHOOL_NAME, SCHOOL_HOME_URL, checked_at
    )
    organization_websites.append(
        {
            "organization_id": school_org_id,
            "website_id": school_website_id,
            "relation_type": "学校主站",
            "source_url": SCHOOL_HOME_URL,
        }
    )
    evidence.append(
        _new_evidence(
            school_website_id,
            "学校主站",
            SCHOOL_HOME_URL,
            SCHOOL_NAME,
            checked_at,
        )
    )

    for source in DIRECTORY_SOURCES:
        result = fetch_url(source.url)
        if not result.succeeded or not result.text:
            raise RuntimeError(f"无法读取权威名录 {source.name}: {result.error or result.status_code}")

        entries = parse_directory(result.text, result.final_url)
        if len(entries) != source.expected_entries:
            warnings.append(
                {
                    "warning_type": "名录数量变化",
                    "source_url": source.url,
                    "message": f"预期 {source.expected_entries} 项，实际解析 {len(entries)} 项",
                }
            )

        for entry in entries:
            organization_id = stable_id("ORG", source.code, entry.name)
            primary_url = normalize_url(entry.anchors[0].href)
            organizations.append(
                {
                    "organization_id": organization_id,
                    "organization_name": entry.name,
                    "organization_type": source.organization_type,
                    "directory_name": source.name,
                    "directory_url": source.url,
                    "directory_entry_url": primary_url,
                    "review_status": "已确认",
                    "checked_at": checked_at,
                }
            )

            # 同一个名录列表项可能包含多个正式入口，全部登记为组织关系。
            for index, anchor in enumerate(entry.anchors):
                normalized_url = normalize_url(anchor.href)
                if urlsplit(normalized_url).scheme not in {"http", "https"}:
                    continue
                website_id = stable_id("WEB", normalized_url)
                website_name = _clean_anchor_name(anchor.text, entry.name)
                websites_by_url.setdefault(
                    normalized_url,
                    _new_website(website_id, website_name, normalized_url, checked_at),
                )
                organization_websites.append(
                    {
                        "organization_id": organization_id,
                        "website_id": website_id,
                        "relation_type": "主要入口" if index == 0 else "同项次要入口",
                        "source_url": source.url,
                    }
                )
                evidence.append(
                    _new_evidence(
                        website_id,
                        "学校机构名录",
                        source.url,
                        f"{entry.name} -> {website_name}",
                        checked_at,
                    )
                )

    return {
        "organizations": organizations,
        "websites": list(websites_by_url.values()),
        "organization_websites": organization_websites,
        "evidence": evidence,
        "warnings": warnings,
    }


def _new_website(
    website_id: str, website_name: str, entry_url: str, checked_at: str
) -> dict[str, str]:
    """创建尚未进行可达性探测的网站记录。"""

    return {
        "website_id": website_id,
        "website_name": website_name,
        "entry_url": entry_url,
        "canonical_host": urlsplit(entry_url).hostname or "",
        "website_type": _website_type(entry_url),
        "evidence_level": "A",
        "final_url": "",
        "http_status": "",
        "content_type": "",
        "page_title": "",
        "access_status": "未检测",
        "collection_status": "待检测",
        "current_status": "未知",
        "probe_error": "",
        "checked_at": checked_at,
    }


def _new_evidence(
    website_id: str,
    evidence_type: str,
    evidence_url: str,
    evidence_text: str,
    checked_at: str,
) -> dict[str, str]:
    """创建一条网站身份与归属证据。"""

    return {
        "evidence_id": stable_id("EVI", website_id, evidence_type, evidence_url),
        "target_type": "网站",
        "target_id": website_id,
        "evidence_type": evidence_type,
        "evidence_url": evidence_url,
        "evidence_text": evidence_text,
        "captured_at": checked_at,
        "review_result": "通过",
        "review_note": "由华中师范大学官方机构名录直接证明",
    }

