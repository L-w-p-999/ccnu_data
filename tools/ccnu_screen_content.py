"""基于网页自带证据生成全库初筛清单，支持固定输入回放。"""

import argparse
import csv
import json
import platform
from collections import Counter
from pathlib import Path

from ccnu_selection import intake
from ccnu_topics import snapshot as snapshots


def _selection_rows(folder, decisions, chosen):
    picked = {item["url"] for item in chosen}
    cols = ("网址", "库内标题", "来源", "库内日期", "状态", "原因", "证据类型", "需补上下文的证据", "相同出处", "进入首轮复核")
    with (folder / "triage.csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(cols)
        for item in decisions:
            title = item["title"]
            if title.startswith(("=", "+", "-", "@")):
                title = "'" + title
            incomplete = [kind for kind, fact in item["facts"].items() if fact["requires_context"]]
            writer.writerow((item["url"], title, item["source"], item["published"], item["status"], item["reason"],
                             "、".join(item["facts"]), "、".join(incomplete), item["duplicate_of"], item["url"] in picked))
    with (folder / "review.jsonl").open("w", encoding="utf-8", newline="\n") as file:
        for item in chosen:
            file.write(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n")


def _md(text):
    return " ".join(text.split()).replace("<", "&lt;").replace("|", "&#124;").replace("[", "&#91;").replace("]", "&#93;")


def _report(folder, counts, chosen):
    lines = ["# 网页原文证据筛选", "",
             "规则检查原文中的可定位条款、办理动作、材料、条件、数值和精确时间。"
             "可引用片段候选进入人工核验，复核时检查该片段能否说明对象、事实和限定条件。",
             "", "| 初筛状态 | 页数 |", "| --- | ---: |"]
    for status, count in counts.most_common():
        lines.append(f"| {status} | {count:,} |")
    lines.extend(("", "## 首轮复核样本", "", f"共 {len(chosen)} 篇，样本按证据类型和来源轮转。", ""))
    for item in chosen:
        lines.append(f"- [{_md(item['title'])}](<{item['url']}>)")
        for kind, fact in item["facts"].items():
            label = kind + "（需补上下文）" if fact["requires_context"] else kind
            lines.append(f"  - **{label}**　{_md(fact['quote'])}")
    (folder / "review.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def run(snapshot_path, output, limit, seed, original=None):
    if limit < 1:
        raise ValueError("样本上限必须为正数")
    manifest, rows = snapshots.read_snapshot(snapshot_path)
    identity = dict(documents_sha256=manifest["documents_sha256"], python=platform.python_version(),
                    sample_limit=limit, seed=seed,
                    code_sha256={Path(module).name: snapshots.sha256_file(Path(module))
                                 for module in (__file__, intake.__file__, snapshots.__file__)})
    if original and any(original.get(field) != value for field, value in identity.items()):
        raise ValueError("快照、代码、配置或 Python 版本已经变化")
    decisions = intake.assess(rows)
    counts = Counter(item["status"] for item in decisions)
    chosen = intake.priority_sample(decisions, limit, seed)
    with snapshots.staged_directory(output) as folder:
        _selection_rows(folder, decisions, chosen)
        _report(folder, counts, chosen)
        hashes = {name: snapshots.sha256_file(folder / name) for name in ("triage.csv", "review.jsonl", "review.md")}
        if original and hashes != original.get("output_sha256"):
            raise ValueError("回放后的判定或样本摘要发生变化")
        identity.update(snapshot_directory=str(snapshot_path.resolve()), counts=counts,
                        review_pages=len(chosen), output_sha256=hashes)
        snapshots.write_json(folder / "run.json", identity)
    print(json.dumps({"counts": counts, "review_pages": len(chosen)}, ensure_ascii=False), flush=True)
    if original:
        print("全库初筛、复核样本和证据报告的 SHA-256 均一致。", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--sample-limit", type=int, default=60)
    parser.add_argument("--seed", type=int, default=20261124)
    parser.add_argument("--replay", type=Path, help="已有筛选运行的目录")
    args = parser.parse_args()
    try:
        if args.replay:
            original = json.loads((args.replay / "run.json").read_text(encoding="utf-8"))
            snapshot_path = args.snapshot or Path(original["snapshot_directory"])
            run(snapshot_path, args.out, original["sample_limit"], original["seed"], original)
        elif args.snapshot:
            run(args.snapshot, args.out, args.sample_limit, args.seed)
        else:
            parser.error("需要指定 --snapshot 或 --replay")
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
