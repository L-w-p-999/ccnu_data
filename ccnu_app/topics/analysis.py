"""冻结华师网页正文、发现主题簇并逐字节校验聚类回放。"""

import argparse
import csv
import json
import platform
from collections import Counter
from importlib.metadata import version
from pathlib import Path

from ccnu_app.core.artifacts import code_fingerprints, markdown_label, sha256_file
from ccnu_app.topics.snapshot import freeze, read_snapshot, staged_directory, write_json


_OUTPUTS = ("assignments.csv", "topics.json", "topics.md")


def write_outputs(stage, assignments, topics):
    with (stage / "assignments.csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=("url", "topic_id", "reason", "distance", "margin"))
        writer.writeheader()
        writer.writerows(assignments)
    topics = sorted(topics, key=lambda item: (-item["count"], item["topic_id"]))
    write_json(stage / "topics.json", topics)

    counts = Counter(row["reason"] for row in assignments)
    lines = [
        "# 华师网页无监督主题聚类",
        "",
        f"共 {len(assignments):,} 篇网页，{counts['clustered']:,} 篇归入 {len(topics)} 个主题簇。",
        f"未分簇网页中，纯链接 {counts['link_only']:,} 篇、无正文词项 {counts['no_body_terms']:,} 篇、"
        f"词项低于词表覆盖范围 {counts['outside_vocabulary']:,} 篇。",
        "",
        "主题词来自簇中心的文字特征。每簇展示最接近中心的不同题名，JSON 另保留一条边界样本。"
        "查明簇内容是否能回答校园问题后，再决定打标优先级。",
        "",
        "| 簇 | 网页数 | 高频区分词 | 代表题名 |",
        "| --- | ---: | --- | --- |",
    ]
    for topic in topics:
        examples = []
        for sample in topic["representatives"]:
            # 主题报告历史上会先处理实体符号，再按转义后的前 96 个字符截断。
            title = markdown_label(sample["title"].replace("&", "&amp;"), limit=96)
            examples.append(f"[{title}](<{sample['url']}>)")
        lines.append(f"| {topic['topic_id']} | {topic['count']:,} | {'、'.join(topic['keywords'])} | "
                     f"{'<br>'.join(examples[:3])} |")
    (stage / "topics.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def fingerprints():
    modules = Path(__file__).resolve().parent
    code = code_fingerprints(*sorted(modules.glob("*.py")))
    runtime = {name: version(name) for name in ("numpy", "scipy", "scikit-learn", "threadpoolctl", "joblib")}
    runtime.update(python=platform.python_version(), system=platform.system(), machine=platform.machine())
    return code, runtime


def run(snapshot, out, config, expected=None):
    from ccnu_app.topics.clustering import cluster

    frozen, rows = read_snapshot(snapshot)
    code, runtime = fingerprints()
    manifest = dict(schema_version=1, snapshot_directory=str(snapshot.resolve()),
                    documents_sha256=frozen["documents_sha256"], configuration=config,
                    code_sha256=code, runtime=runtime)
    if expected:
        # 路径可以移动。版本、输入字节和参数必须与被回放运行一致。
        for name in ("schema_version", "documents_sha256", "configuration", "code_sha256", "runtime"):
            if expected.get(name) != manifest[name]:
                raise ValueError(f"不能原样回放，以下字段已变化：{name}")
    print(f"已校验 {len(rows):,} 篇快照网页，开始生成特征和主题簇。", flush=True)
    assignments, topics, unique = cluster(rows, config)
    with staged_directory(out) as stage:
        write_outputs(stage, assignments, topics)
        manifest["outputs_sha256"] = {name: sha256_file(stage / name) for name in _OUTPUTS}
        if expected and expected.get("outputs_sha256") != manifest["outputs_sha256"]:
            raise ValueError("回放结果摘要与原运行不一致")
        manifest.update(document_count=len(rows), topic_count=len(topics), unique_feature_count=unique,
                        assigned_count=sum(bool(row["topic_id"]) for row in assignments))
        write_json(stage / "run.json", manifest)
    print(f"完成 {len(topics)} 个主题簇，归属 {manifest['assigned_count']:,} 篇。", flush=True)
    if expected:
        print("归属清单、主题摘要和样本报告的 SHA-256 全部一致。", flush=True)


def _configuration(args):
    if args.clusters < 2 or args.min_df < 1 or args.body_chars < 40:
        raise ValueError("簇数至少为 2，min-df 至少为 1，正文特征至少为 40 字符")
    return dict(clusters=args.clusters, seed=args.seed, body_chars=args.body_chars, min_df=args.min_df,
                max_df=0.65, max_features=20000, batch_size=1024, initializations=2,
                max_iterations=24, patience=18)


def main(argv=None, *, settings=None):
    from ccnu_app.config import Settings
    cfg = (settings or Settings.load()).pipeline
    parser = argparse.ArgumentParser(prog="python -m ccnu_app admin topics", description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    freeze_parser = sub.add_parser("snapshot", help="从 MySQL 读取并冻结聚类需要的网页字段")
    freeze_parser.add_argument("--out", type=Path, required=True)
    cluster_parser = sub.add_parser("cluster", help="对已冻结的网页发现主题簇")
    cluster_parser.add_argument("--snapshot", type=Path, required=True)
    cluster_parser.add_argument("--out", type=Path, required=True)
    cluster_parser.add_argument("--clusters", type=int, default=128)
    cluster_parser.add_argument("--seed", type=int, default=cfg.seed)
    cluster_parser.add_argument("--body-chars", type=int, default=260)
    cluster_parser.add_argument("--min-df", type=int, default=5)
    replay_parser = sub.add_parser("replay", help="按原运行配置重算，并确认产物逐字节一致")
    replay_parser.add_argument("--run", type=Path, required=True)
    replay_parser.add_argument("--snapshot", type=Path, help="快照移动时提供新的目录")
    replay_parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "snapshot":
            manifest = freeze(cfg.engine, args.out)
            print(f"已冻结 {manifest['document_count']:,} 篇网页。", flush=True)
        elif args.action == "cluster":
            run(args.snapshot, args.out, _configuration(args))
        else:
            expected = json.loads((args.run / "run.json").read_text(encoding="utf-8"))
            snapshot = args.snapshot or Path(expected["snapshot_directory"])
            run(snapshot, args.out, expected["configuration"], expected)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
