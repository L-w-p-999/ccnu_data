"""将目标发现结果导出为可审阅的 CSV、JSON 和 Markdown 报告。"""

from __future__ import annotations

import csv
import json
from collections import Counter
from pathlib import Path
from typing import Iterable


TABLE_FIELDS: dict[str, list[str]] = {
    "organizations": [
        "organization_id",
        "organization_name",
        "organization_type",
        "directory_name",
        "directory_url",
        "directory_entry_url",
        "review_status",
        "checked_at",
    ],
    "websites": [
        "website_id",
        "website_name",
        "entry_url",
        "canonical_host",
        "website_type",
        "evidence_level",
        "final_url",
        "http_status",
        "content_type",
        "page_title",
        "access_status",
        "collection_status",
        "current_status",
        "probe_error",
        "checked_at",
    ],
    "organization_websites": [
        "organization_id",
        "website_id",
        "relation_type",
        "source_url",
    ],
    "wechat_accounts": [
        "wechat_account_id",
        "display_name",
        "wechat_id",
        "verified_subject",
        "biz_id",
        "evidence_level",
        "account_status",
        "collection_status",
        "checked_at",
    ],
    "organization_wechat_accounts": [
        "organization_id",
        "wechat_account_id",
        "relation_type",
        "source_url",
    ],
    "organization_coverage": [
        "organization_id",
        "organization_name",
        "organization_type",
        "website_count",
        "accessible_website_count",
        "wechat_candidate_count",
        "qr_candidate_count",
        "article_candidate_count",
        "official_account_count",
        "wechat_review_status",
        "checked_at",
    ],
    "wechat_candidates": [
        "candidate_id",
        "website_id",
        "candidate_type",
        "candidate_value",
        "context",
        "source_url",
        "evidence_level",
        "review_status",
        "captured_at",
    ],
    "evidence": [
        "evidence_id",
        "target_type",
        "target_id",
        "evidence_type",
        "evidence_url",
        "evidence_text",
        "captured_at",
        "review_result",
        "review_note",
    ],
    "warnings": ["warning_type", "source_url", "message"],
}


def write_csv(path: Path, rows: Iterable[dict[str, str]], fields: list[str]) -> None:
    """使用带 BOM 的 UTF-8 写 CSV，确保在常见中文版 Excel 中直接打开不乱码。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def export_tables(output_dir: Path, tables: dict[str, list[dict[str, str]]]) -> None:
    """输出所有约定表；即使暂时没有正式公众号，也保留带表头的空表。"""

    output_dir.mkdir(parents=True, exist_ok=True)
    for table_name, fields in TABLE_FIELDS.items():
        write_csv(output_dir / f"{table_name}.csv", tables.get(table_name, []), fields)

    # JSON 汇总保留嵌套结构，便于程序接入或审计某次运行的完整结果。
    with (output_dir / "registry.json").open("w", encoding="utf-8") as handle:
        json.dump(tables, handle, ensure_ascii=False, indent=2)


def write_report(
    report_path: Path,
    checked_at: str,
    tables: dict[str, list[dict[str, str]]],
) -> None:
    """生成首轮执行报告，明确区分正式目标和待人工审核候选。"""

    organizations = tables["organizations"]
    websites = tables["websites"]
    candidates = tables["wechat_candidates"]
    confirmed_accounts = tables["wechat_accounts"]
    coverage = tables["organization_coverage"]
    access_counts = Counter(item["access_status"] for item in websites)
    type_counts = Counter(item["website_type"] for item in websites)
    candidate_counts = Counter(item["candidate_type"] for item in candidates)
    inaccessible = [item for item in websites if item["access_status"] != "可访问"]
    organizations_with_candidates = sum(
        1 for item in coverage if int(item["wechat_candidate_count"]) > 0
    )

    lines = [
        "# 华中师范大学官方信息源首轮发现报告",
        "",
        f"核验日期：{checked_at}",
        "",
        "## 结果摘要",
        "",
        f"- 权威组织名录条目：{max(len(organizations) - 1, 0)} 个。",
        f"- 加上学校主体后的组织记录：{len(organizations)} 个。",
        f"- 去重后的网站入口：{len(websites)} 个。",
        f"- 组织与网站归属关系：{len(tables['organization_websites'])} 条。",
        f"- 网站官方身份证据：{sum(1 for item in tables['evidence'] if item['target_type'] == '网站')} 条。",
        f"- 公众号官方身份证据：{sum(1 for item in tables['evidence'] if item['target_type'] == '公众号')} 条。",
        f"- 自动发现的公众号候选线索：{len(candidates)} 条。",
        f"- 已发现公众号候选线索的组织：{organizations_with_candidates} 个。",
        f"- 尚未自动发现公众号线索的组织：{len(coverage) - organizations_with_candidates} 个。",
        f"- 已由官网明确文字确认的正式公众号：{len(tables['wechat_accounts'])} 个。",
        "",
        "公众号候选不能直接视为正式公众号。微信文章可能是转载内容，二维码也需要识别账号名称和认证主体后才能升级。",
        "",
    ]
    if confirmed_accounts:
        lines.extend(["## 已确认公众号", ""])
        lines.extend(
            f"- {item['display_name']}（{item['evidence_level']}级证据）。"
            for item in confirmed_accounts
        )
        lines.extend(["", "## 网站形态", ""])
    else:
        lines.extend(["## 网站形态", ""])
    lines.extend(f"- {name}：{count} 个。" for name, count in sorted(type_counts.items()))
    lines.extend(["", "## 可达性", ""])
    lines.extend(f"- {name}：{count} 个。" for name, count in sorted(access_counts.items()))
    lines.extend(["", "## 公众号候选类型", ""])
    if candidate_counts:
        lines.extend(f"- {name}：{count} 条。" for name, count in sorted(candidate_counts.items()))
    else:
        lines.append("- 本轮未自动发现可登记的公众号线索。")

    lines.extend(["", "## 需要复核的网站", ""])
    if inaccessible:
        lines.append("| 网站 | 入口 | 状态 | 错误 |")
        lines.append("| --- | --- | --- | --- |")
        for item in inaccessible:
            safe_error = item["probe_error"].replace("|", "\\|").replace("\n", " ")
            lines.append(
                f"| {item['website_name']} | {item['entry_url']} | {item['access_status']} | {safe_error} |"
            )
    else:
        lines.append("本轮所有入口均可访问。")

    lines.extend(
        [
            "",
            "## 下一步人工任务",
            "",
            "1. 按公众号候选线索逐条打开证据页，识别公众号名称、微信号和认证主体。",
            "2. 将其余审核通过的账号写入 `wechat_accounts.csv`，并补充组织与账号关系。",
            "3. 对二维码图片进行人工识别；图片文件名本身不能作为官方身份依据。",
            "4. 对不可访问入口区分临时故障、访问控制、迁移和正式停用。",
            "5. 从学校主站和单位官网继续登记长期业务网站，短期专题只进入候选区。",
            "",
        ]
    )

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines), encoding="utf-8")

