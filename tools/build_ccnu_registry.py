"""生成华中师范大学官网与公众号目标发现首轮台账。"""

from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path

from ccnu_registry.account_confirmation import confirm_explicit_accounts
from ccnu_registry.directory_builder import build_directory_registry
from ccnu_registry.coverage import build_organization_coverage
from ccnu_registry.exporter import export_tables, write_report
from ccnu_registry.search_discovery import discover_missing_candidates
from ccnu_registry.website_probe import probe_websites


def parse_args() -> argparse.Namespace:
    """解析命令行参数，允许复核时明确指定核验日期和输出位置。"""

    project_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--checked-at",
        default=date.today().isoformat(),
        help="本次核验日期，格式为 YYYY-MM-DD",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=project_root / "data" / "ccnu_targets",
        help="CSV 与 JSON 台账输出目录",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=project_root / "reports" / "ccnu-target-discovery-report.md",
        help="Markdown 汇总报告路径",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=8,
        help="不同网站之间的最大并行探测数",
    )
    return parser.parse_args()


def main() -> None:
    """按“权威名录 -> 网站探测 -> 线索导出”顺序执行任务。"""

    args = parse_args()
    if args.workers < 1 or args.workers > 16:
        raise SystemExit("--workers 必须在 1 到 16 之间")

    tables = build_directory_registry(args.checked_at)
    websites, candidates = probe_websites(
        tables["websites"], args.checked_at, max_workers=args.workers
    )
    tables["websites"] = websites
    tables["wechat_candidates"] = candidates

    candidates, search_warnings = discover_missing_candidates(
        tables["organizations"],
        tables["websites"],
        tables["organization_websites"],
        tables["wechat_candidates"],
        args.checked_at,
    )
    tables["wechat_candidates"] = candidates
    tables["warnings"].extend(search_warnings)

    # 只有官网文字明确给出公众号名称时才自动升级为 A 级账号。仅有二维码、
    # 文章链接或“官方微信”泛称的记录仍停留在候选表，等待人工核验主体信息。
    accounts, account_relations, account_evidence = confirm_explicit_accounts(
        tables["organization_websites"],
        tables["wechat_candidates"],
        args.checked_at,
    )
    tables["wechat_accounts"] = accounts
    tables["organization_wechat_accounts"] = account_relations
    tables["evidence"].extend(account_evidence)
    tables["organization_coverage"] = build_organization_coverage(
        tables["organizations"],
        tables["websites"],
        tables["organization_websites"],
        tables["wechat_candidates"],
        tables["organization_wechat_accounts"],
    )

    export_tables(args.output_dir, tables)
    write_report(args.report, args.checked_at, tables)

    print(f"组织记录: {len(tables['organizations'])}")
    print(f"网站入口: {len(tables['websites'])}")
    print(f"公众号候选: {len(tables['wechat_candidates'])}")
    print(f"输出目录: {args.output_dir.resolve()}")
    print(f"执行报告: {args.report.resolve()}")


if __name__ == "__main__":
    main()

