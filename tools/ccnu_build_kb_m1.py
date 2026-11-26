"""华师知识库 Agentic 数据层（M1）构建与回放校验入口。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ccnu_kb import builder


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建华师知识库 M1 数据层（清洗修复、四池分层、附件挂接、上下文切块与全局目录）")
    parser.add_argument("--quality-dir", type=Path, help="上游质量初筛目录（含 decisions.jsonl 与 kept_snapshot/）")
    parser.add_argument("--db", type=Path, default=None, help="可选只读 SQLite（用于 HTML 标题/日期修复与读取全部可读附件）")
    parser.add_argument("--registry", type=Path, default=None, help="可选官网台账 registry.json（用于权威分级与部门映射）")
    parser.add_argument("--out", type=Path, required=True, help="新建输出目录")
    parser.add_argument("--as-of", default="2026-11-25", help="时间基准日 YYYY-MM-DD")
    parser.add_argument("--replay", type=Path, default=None, help="按已有 M1 运行目录复跑并核验全部输出 SHA-256")
    args = parser.parse_args(argv)

    if args.replay is not None:
        expected = json.loads((args.replay / "run.json").read_text(encoding="utf-8"))
        q_dir = Path(expected["quality_dir"])
        db_path = Path(expected["db_path"]) if expected.get("db_path") else None
        extract_path = args.replay / "sqlite_extract.json.gz"
        reg_path = Path(expected["registry_path"]) if expected.get("registry_path") else None
        manifest = builder.run_build(
            q_dir,
            args.out,
            database=db_path,
            sqlite_extract_path=extract_path if extract_path.exists() else None,
            registry_path=reg_path,
            as_of=expected["as_of"],
            expected=expected,
        )
    else:
        if args.quality_dir is None:
            raise SystemExit("必须提供 --quality-dir 或 --replay。")
        manifest = builder.run_build(
            args.quality_dir,
            args.out,
            database=args.db,
            registry_path=args.registry,
            as_of=args.as_of,
        )

    print(
        json.dumps(
            {
                "totals": manifest["totals"],
                "pool_counts": manifest["pool_counts"],
                "repair_summary": manifest["repair_summary"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
