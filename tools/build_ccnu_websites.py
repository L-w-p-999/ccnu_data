"""重新核对学校官网入口并导出可追溯的 JSON 台账。"""

import argparse
import json
from collections import Counter
from pathlib import Path

from ccnu_registry.official_websites import build_website_inventory


def main() -> None:
    """全量请求完成后再写入快照，以免把半份结果交给下游使用。"""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checked-at", required=True, help="核验日期，格式 YYYY-MM-DD")
    parser.add_argument("--output", required=True, type=Path, help="JSON 台账路径")
    args = parser.parse_args()
    inventory = build_website_inventory(args.checked_at)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    staging = args.output.with_suffix(".json.tmp")
    staging.write_text(json.dumps(inventory, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    staging.replace(args.output)
    rows = inventory["rows"]
    print(f"名录机构 {inventory['directory_organizations']}，登记入口 {len(rows)}")
    print(dict(Counter(row["use"] for row in rows)))
    print(dict(Counter(row["status"] for row in rows)))
    print(f"待确认链接 {len(inventory['unmatched'])}，名录异常 {len(inventory['directory_warnings'])}")


if __name__ == "__main__":
    main()
