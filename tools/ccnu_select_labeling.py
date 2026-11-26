"""在冻结网页中按问题筛选可定位证据，并支持原样回放。"""

import argparse
import csv
import json
import platform
from pathlib import Path

from ccnu_selection import labeling
from ccnu_topics import snapshot as snapshots


def _markdown(text):
    return " ".join(text.split()).replace("<", "&lt;").replace("|", "&#124;")


def _write_artifacts(folder, decisions, summary):
    # JSONL 所用的字符位置引用冻结正文，CSV 和 Markdown 供人工快速检查。
    with (folder / "decisions.jsonl").open("w", encoding="utf-8", newline="\n") as file:
        for item in decisions:
            file.write(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n")
    lines = ["# 打标前证据筛选", "", "| 问题 | 标题命中 | 打标候选 | 证据待补 | 重复证据 |",
             "| --- | ---: | ---: | ---: | ---: |"]
    for topic in summary:
        lines.append(f"| {_markdown(topic['question'])} | {topic['matched']} | {len(topic['selected'])} | "
                     f"{topic['evidence_missing']} | {topic['duplicates']} |")
    lines.extend(("", "## 候选和原文定位", ""))
    with (folder / "candidates.csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("问题编号", "问题", "原始网页", "库内标题", "库内日期", "来源", "证据与正文字符位置"))
        for topic in summary:
            lines.extend((f"### {topic['question']}", ""))
            if not topic["selected"]:
                lines.extend(("当前配置和冻结材料中暂无符合证据条件的页面。", ""))
            for item in topic["selected"]:
                title = item["title"]
                if title.startswith(("=", "+", "-", "@")):
                    title = "'" + title
                evidence = "\n".join(f"{clip['role']} [{clip['start']}, {clip['end']}) {clip['quote']}"
                                     for clip in item["evidence"])
                writer.writerow((topic["question_id"], topic["question"], item["url"], title,
                                 item["published"], item["source"], evidence))
                label = _markdown(item["title"]).replace("[", "&#91;").replace("]", "&#93;")
                lines.append(f"- [{label}](<{item['url']}>)")
                for clip in item["evidence"]:
                    lines.append(f"  - **{clip['role']}**　{_markdown(clip['quote'])}")
            lines.append("")
    (folder / "selection.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def run(snapshot_path, policy_path, out, expected=None):
    frozen, rows = snapshots.read_snapshot(snapshot_path)
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    if policy.get("schema_version") != 1:
        raise ValueError("筛选配置版本未知")
    manifest = dict(snapshot_directory=str(snapshot_path.resolve()), documents_sha256=frozen["documents_sha256"],
                    python=platform.python_version(), policy_sha256=snapshots.sha256_file(policy_path),
                    code_sha256={Path(file).name: snapshots.sha256_file(Path(file))
                                 for file in (__file__, labeling.__file__, snapshots.__file__)})
    if expected and any(expected.get(field) != manifest[field]
                        for field in ("documents_sha256", "policy_sha256", "python", "code_sha256")):
        raise ValueError("回放所需的快照、规则或运行环境已变化")
    decisions, summary = labeling.select(rows, policy)
    with snapshots.staged_directory(out) as folder:
        (folder / "policy.json").write_bytes(policy_path.read_bytes())
        _write_artifacts(folder, decisions, summary)
        names = ("decisions.jsonl", "candidates.csv", "selection.md")
        manifest["outputs_sha256"] = {name: snapshots.sha256_file(folder / name) for name in names}
        if expected and manifest["outputs_sha256"] != expected.get("outputs_sha256"):
            raise ValueError("回放的候选清单与原运行不一致")
        manifest.update(documents=len(rows), matched_decisions=len(decisions), question_count=len(summary),
                        candidate_pages=len({item["url"] for item in decisions if item["status"] == "打标候选"}))
        snapshots.write_json(folder / "run.json", manifest)
    print(f"筛选 {len(rows):,} 篇网页，{manifest['candidate_pages']} 篇进入首批。", flush=True)
    if expected:
        print("逐页决策、标注候选和证据报告的 SHA-256 全部一致。", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--policy", type=Path, help="问题及证据条件 JSON")
    mode.add_argument("--replay", type=Path, help="用已有运行目录中的配置重新筛选")
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.replay:
            expected = json.loads((args.replay / "run.json").read_text(encoding="utf-8"))
            snapshot = args.snapshot or Path(expected["snapshot_directory"])
            run(snapshot, args.replay / "policy.json", args.out, expected)
        else:
            if args.snapshot is None:
                parser.error("新筛选需要指定 --snapshot")
            run(args.snapshot, args.policy, args.out)
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
