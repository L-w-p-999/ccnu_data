"""冻结华师网页正文、发现主题簇并逐字节校验聚类回放。"""

import argparse
import json
import platform
from importlib.metadata import version
from pathlib import Path

from ccnu_topics.output import write_outputs
from ccnu_topics.snapshot import freeze, read_snapshot, sha256_file, staged_directory, write_json


_OUTPUTS = ("assignments.csv", "topics.json", "topics.md")


def fingerprints():
    modules = Path(__file__).resolve().parent / "ccnu_topics"
    code = {path.name: sha256_file(path) for path in sorted(modules.glob("*.py"))}
    code[Path(__file__).name] = sha256_file(Path(__file__))
    runtime = {name: version(name) for name in ("numpy", "scipy", "scikit-learn", "threadpoolctl", "joblib")}
    runtime.update(python=platform.python_version(), system=platform.system(), machine=platform.machine())
    return code, runtime


def run(snapshot, out, config, expected=None):
    from ccnu_topics.clustering import cluster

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    freeze_parser = sub.add_parser("snapshot", help="从 SQLite 读取并冻结聚类需要的网页字段")
    freeze_parser.add_argument("--db", type=Path, required=True)
    freeze_parser.add_argument("--out", type=Path, required=True)
    cluster_parser = sub.add_parser("cluster", help="对已冻结的网页发现主题簇")
    cluster_parser.add_argument("--snapshot", type=Path, required=True)
    cluster_parser.add_argument("--out", type=Path, required=True)
    cluster_parser.add_argument("--clusters", type=int, default=128)
    cluster_parser.add_argument("--seed", type=int, default=20261124)
    cluster_parser.add_argument("--body-chars", type=int, default=260)
    cluster_parser.add_argument("--min-df", type=int, default=5)
    replay_parser = sub.add_parser("replay", help="按原运行配置重算，并确认产物逐字节一致")
    replay_parser.add_argument("--run", type=Path, required=True)
    replay_parser.add_argument("--snapshot", type=Path, help="快照移动时提供新的目录")
    replay_parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.action == "snapshot":
            manifest = freeze(args.db, args.out)
            print(f"已冻结 {manifest['document_count']:,} 篇网页。", flush=True)
        elif args.action == "cluster":
            run(args.snapshot, args.out, _configuration(args))
        else:
            expected = json.loads((args.run / "run.json").read_text(encoding="utf-8"))
            snapshot = args.snapshot or Path(expected["snapshot_directory"])
            run(snapshot, args.out, expected["configuration"], expected)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
