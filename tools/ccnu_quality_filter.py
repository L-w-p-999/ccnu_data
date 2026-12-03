"""华师知识库初期网页数据质量筛选入口：过滤低质不可用原页，导出干净快照并支持原样回放。"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import platform
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from ccnu_selection import quality
from ccnu_topics import snapshot as snapshots

_REASON_LABELS = {
    "DEMO_PLATFORM_SHELL": "演示平台空壳页",
    "CAPTCHA_OR_AUTH_SHELL": "验证码/访问拦截壳页",
    "TEST_OR_SPAM_REPEAT": "测试占位或重复灌水页",
    "EMPTY_FACULTY_PROFILE": "空教师主页模板",
    "TITLE_ECHO_ONLY": "正文仅复读标题",
    "EMPTY_AFTER_BOILERPLATE": "去控件后无有效正文",
    "URL_ONLY": "正文仅为网址",
    "URL_POINTER_STUB": "正文仅为外链跳转导语",
    "ATTACHMENT_LINK_ONLY": "正文仅为附件下载地址",
    "PDF_VIEWER_FALLBACK_ONLY": "仅含 PDF 阅读器回退提示",
    "ATTACHMENT_WRAPPER_ONLY": "附件承载壳（有附件记录）",
    "ATTACHMENT_STUB_TEXT_ONLY": "附件占位提示（无独立正文）",
    "COLUMN_INDEX_LIST": "栏目列表/索引页误入",
    "BIB_CITATION_CARD": "外部论文纯题录卡",
    "SOFTWARE_TOOL_STUB": "通用软件下载壳页",
    "IMAGE_OR_VIDEO_ONLY_SHELL": "纯图片/媒体壳页",
    "PHOTO_CREDIT_OR_GALLERY_ONLY": "仅摄影/编辑署名图集页",
    "VIDEO_WRAPPER_STUB": "视频导语壳页",
    "EXACT_DUPLICATE_AFTER_CLEANING": "去模板噪声后完全重复副本",
}

_FLAG_LABELS = {
    "BOILERPLATE_IN_BODY": "正文混入上下篇/发布时间/下载次等模板噪声",
    "CHAR_OR_HTML_RESIDUE": "含零宽字符、HTML实体/MSO标签、乱码或加密hex邮箱",
    "GENERIC_OR_BAD_TITLE": "标题复用站名或末尾带异常连字符",
    "DATE_MISSING_OR_SUSPECT": "发布日期缺失、超界或疑似推荐区错日",
    "PAGINATED_PART": "分页拆篇网页（*_1.htm 等）",
    "REFERS_TO_ATTACHMENT": "正文有实质内容但同时依赖附件补充",
    "SHORT_BODY_REVIEW": "清洗后有效正文不足60字（建议抽检）",
    "INDIVIDUAL_PUBLICITY": "疑似个人名单/成绩/拟录取/处分公示",
}


def _csv_safe(value: str) -> str:
    if value.startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _md_escape(text: str) -> str:
    return " ".join(text.split()).replace("<", "&lt;").replace("|", "&#124;").replace("[", "&#91;").replace("]", "&#93;")


def _write_csv(path: Path, items: list[dict]) -> None:
    cols = (
        "网址", "库内标题", "来源", "库内日期", "判定结果", "理由码", "判定说明",
        "质量标记", "原始字数", "清洗后字数", "登记附件数", "可读附件数", "缺原件附件数", "代表页网址",
    )
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(cols)
        for item in items:
            writer.writerow((
                item["url"],
                _csv_safe(item["title"]),
                item["source"],
                item["published"],
                item["decision"],
                "、".join(item["reason_codes"]),
                item["reason"],
                "、".join(item["quality_flags"]),
                item["raw_chars"],
                item["cleaned_chars"],
                item["att_total"],
                item["att_readable"],
                item["att_missing"],
                item["canonical_url"],
            ))


def _write_kept_snapshot(
    folder: Path,
    rows: list[dict],
    decisions: list[dict],
    *,
    exclude_individual: bool,
    clean_text: bool,
) -> dict:
    """导出通过质量筛选的快照，兼容 ccnu_topics.snapshot.read_snapshot()。"""
    kept_statuses = {quality.KEEP_CLEAN, quality.KEEP_NEEDS_CLEANUP}
    if not exclude_individual:
        kept_statuses.add(quality.KEEP_INDIVIDUAL_REVIEW)
    kept_urls = {item["url"] for item in decisions if item["decision"] in kept_statuses}
    snap_dir = folder / "kept_snapshot"
    snap_dir.mkdir(parents=True, exist_ok=True)
    text_path = snap_dir / "documents.jsonl.gz"
    count = 0
    with text_path.open("wb") as raw_file, gzip.GzipFile(filename="", mode="wb", fileobj=raw_file, compresslevel=6, mtime=0) as packed:
        for row in rows:
            if row["url"] not in kept_urls:
                continue
            out_row = dict(row)
            if clean_text:
                cleaned, _ = quality.clean_body(row["title"], row["body"], row["source"])
                out_row["body"] = cleaned
            line = json.dumps(out_row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            packed.write(line.encode("utf-8") + b"\n")
            count += 1
    manifest = {
        "schema_version": 1,
        "document_count": count,
        "documents_sha256": snapshots.sha256_file(text_path),
        "exclude_individual": exclude_individual,
        "cleaned_body_applied": clean_text,
    }
    snapshots.write_json(snap_dir / "snapshot.json", manifest)
    return manifest


def _sample_by_reason(decisions: list[dict], seed: int, per_reason: int = 4) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for item in decisions:
        if item["decision"] in quality.FILTERED_STATUSES:
            grouped[item["reason_codes"][0]].append(item)
    picked: dict[str, list[dict]] = {}
    for code, items in sorted(grouped.items()):
        ordered = sorted(items, key=lambda x: hashlib.sha256(f"{seed}|{code}|{x['url']}".encode()).digest())
        picked[code] = ordered[:per_reason]
    return picked


def _write_report(path: Path, summary: dict, decisions: list[dict], seed: int) -> None:
    total = summary["total"] or 1
    lines = [
        "# 华师知识库初期网页数据质量筛选报告",
        "",
        "本筛选在进入打标和问答索引之前执行，只做**数据质量闸门**："
        "过滤无法作为独立原始正文页的低质壳页、跳转页、附件占位壳、纯图集/媒体壳、栏目/题录索引页与去噪后纯重复副本；"
        "对实质有效但存在可修复瑕疵的网页予以保留并打标，避免误杀短通知、联系方式与待恢复标题/日期的正常页面。",
        "",
        "## 一、总体分流结果",
        "",
        "| 类别 | 判定结果 | 页数 | 占比 | 说明 |",
        "| --- | --- | ---: | ---: | --- |",
    ]
    order = (
        ("保留", quality.KEEP_CLEAN, "正文有效且无明显模板污染或元数据阻塞缺陷"),
        ("保留", quality.KEEP_NEEDS_CLEANUP, "实质正文有效，含可自动清洗/修复的模板噪声、标题或日期瑕疵"),
        ("保留（隔离）", quality.KEEP_INDIVIDUAL_REVIEW, "有效网页，但属个人名单/成绩/拟录取等公示，建议与通用问答池隔离"),
        ("过滤", quality.DROP_ATTACHMENT_STUB, "网页本身无独立正文，实质内容全在附件或内嵌 PDF"),
        ("过滤", quality.DROP_EXACT_DUPLICATE, "清洗模板噪声后与代表页正文完全一致的重复副本"),
        ("过滤", quality.DROP_INDEX_OR_BIB, "误入正文库的栏目列表、外部论文纯题录卡或软件下载壳"),
        ("过滤", quality.DROP_INVALID_SHELL, "演示平台空壳、验证码拦截、测试灌水、空教师主页或仅复读标题"),
        ("过滤", quality.DROP_LINK_ONLY, "正文仅为跳转网址或外链导语，保留作来源线索"),
        ("过滤", quality.DROP_MEDIA_STUB, "纯图集/摄影署名/视频壳页，无独立纯文本正文"),
    )
    counts = summary["decision_counts"]
    for group, status, desc in order:
        c = counts.get(status, 0)
        lines.append(f"| {group} | {status} | {c:,} | {c / total * 100:.2f}% | {desc} |")
    lines.extend([
        "",
        f"- **总网页数**：{summary['total']:,} 篇",
        f"- **过滤剔除（不能作为独立文本原页）**：**{summary['filtered_total']:,} 篇**（{summary['filtered_total'] / total * 100:.2f}%）",
        f"- **保留有效原页（含名单公示）**：**{summary['kept_total']:,} 篇**（{summary['kept_total'] / total * 100:.2f}%）",
        f"- **通用有效原页（剔除低质并隔离名单公示）**：**{summary['general_kept_total']:,} 篇**（{summary['general_kept_total'] / total * 100:.2f}%）",
        "",
        "## 二、过滤原因明细",
        "",
        "| 理由码 | 中文说明 | 页数 |",
        "| --- | --- | ---: |",
    ])
    for code, count in summary["filtered_reason_counts"].items():
        lines.append(f"| `{code}` | {_REASON_LABELS.get(code, code)} | {count:,} |")

    lines.extend([
        "",
        "## 三、保留网页的质量修复标记（可重叠）",
        "",
        "以下网页已保留为有效原页，后续清洗管线按标记逐项修复即可：",
        "",
        "| 标记码 | 问题说明 | 涉及保留页数 |",
        "| --- | --- | ---: |",
    ])
    for flag, count in summary["kept_flag_counts"].items():
        lines.append(f"| `{flag}` | {_FLAG_LABELS.get(flag, flag)} | {count:,} |")

    lines.extend([
        "",
        "## 四、被过滤页面最多的站点（前 15）",
        "",
        "| 主机 | 被过滤页数 |",
        "| --- | ---: |",
    ])
    for host, count in list(summary["top_filtered_hosts"].items())[:15]:
        lines.append(f"| `{host}` | {count:,} |")

    lines.extend([
        "",
        "## 五、各类过滤结果抽样核对",
        "",
        "按固定随机种子从每种过滤理由中抽取代表样例，便于快速复核是否存在误杀：",
        "",
    ])
    samples = _sample_by_reason(decisions, seed, per_reason=4)
    for code, items in samples.items():
        lines.append(f"### `{code}` — {_REASON_LABELS.get(code, code)}（共 {summary['filtered_reason_counts'].get(code, 0):,} 篇）")
        lines.append("")
        for it in items:
            extra = f" · 清洗后 {it['cleaned_chars']} 字"
            if it["att_total"]:
                extra += f" · 附件 {it['att_total']}（可读 {it['att_readable']} / 缺件 {it['att_missing']}）"
            if it["canonical_url"]:
                extra += f" · 代表页：{it['canonical_url']}"
            lines.append(f"- [{_md_escape(it['title'])}](<{it['url']}>)（{_md_escape(it['source'])}{extra}）— {_md_escape(it['reason'])}")
        lines.append("")

    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def run(
    snapshot_path: Path,
    output: Path,
    *,
    db_path: Path | None = None,
    context_path: Path | None = None,
    as_of: str = "2026-11-25",
    seed: int = 20261125,
    exclude_individual: bool = False,
    clean_text: bool = False,
    expected: dict | None = None,
) -> dict:
    manifest, rows = snapshots.read_snapshot(snapshot_path)
    if context_path is not None:
        db_context = quality.read_db_context(context_path)
        context_sha = snapshots.sha256_file(context_path)
    elif db_path is not None:
        db_context = quality.load_db_context(db_path, rows)
        context_sha = ""
    else:
        db_context = {}
        context_sha = ""

    wechat = snapshots.read_wechat(snapshot_path)
    for item in wechat.get("articles", []):
        images = [b["url"] for b in item.get("blocks", []) if b["kind"] == "image"]
        db_context.setdefault(item["url"], {}).update({"wx_metadata": item, "wx_image_signature": images})

    code_sha = {
        Path(mod).name: snapshots.sha256_file(Path(mod))
        for mod in (__file__, quality.__file__, snapshots.__file__)
    }
    identity = {
        "schema_version": 1,
        "documents_sha256": manifest["documents_sha256"],
        "python": platform.python_version(),
        "as_of": as_of,
        "seed": seed,
        "exclude_individual": exclude_individual,
        "cleaned_body_applied": clean_text,
        "code_sha256": code_sha,
    }
    if manifest.get("wechat_sha256"):
        identity["wechat_sha256"] = manifest["wechat_sha256"]
    if expected:
        for field, val in identity.items():
            if expected.get(field) != val:
                raise ValueError(f"回放校验失败：字段 {field} 与原运行不一致")
        if expected.get("db_context_sha256", "") != context_sha:
            raise ValueError("回放校验失败：辅助上下文摘要与原运行不一致")

    decisions = quality.assess_quality(rows, db_context, as_of=as_of)
    summary = quality.summarize(decisions)
    filtered_items = [item for item in decisions if item["decision"] in quality.FILTERED_STATUSES]

    with snapshots.staged_directory(output) as folder:
        ctx_file = folder / "db_context.jsonl.gz"
        if db_context:
            quality.write_db_context(ctx_file, db_context)
            written_ctx_sha = snapshots.sha256_file(ctx_file)
        else:
            written_ctx_sha = ""

        with (folder / "decisions.jsonl").open("w", encoding="utf-8", newline="\n") as handle:
            for item in decisions:
                handle.write(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n")
        _write_csv(folder / "triage.csv", decisions)
        _write_csv(folder / "filtered_out.csv", filtered_items)
        _write_report(folder / "quality_report.md", summary, decisions, seed)
        kept_manifest = _write_kept_snapshot(
            folder,
            rows,
            decisions,
            exclude_individual=exclude_individual,
            clean_text=clean_text,
        )
        if wechat:
            wechat_path = folder / "kept_snapshot" / "wechat.json"
            snapshots.write_json(wechat_path, wechat)
            kept_manifest["wechat_sha256"] = snapshots.sha256_file(wechat_path)
            snapshots.write_json(folder / "kept_snapshot" / "snapshot.json", kept_manifest)

        output_hashes = {
            name: snapshots.sha256_file(folder / name)
            for name in ("decisions.jsonl", "triage.csv", "filtered_out.csv", "quality_report.md")
        }
        output_hashes["kept_snapshot/documents.jsonl.gz"] = kept_manifest["documents_sha256"]
        if wechat:
            output_hashes["kept_snapshot/wechat.json"] = kept_manifest["wechat_sha256"]
        if expected and output_hashes != expected.get("output_sha256"):
            raise ValueError("回放后的筛选产物或保留快照摘要发生变化")

        run_manifest = dict(
            identity,
            created_at_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            snapshot_directory=str(snapshot_path.resolve()),
            db_path=str(db_path.resolve()) if db_path else "",
            db_context_sha256=written_ctx_sha,
            kept_snapshot_count=kept_manifest["document_count"],
            summary=summary,
            output_sha256=output_hashes,
        )
        snapshots.write_json(folder / "run.json", run_manifest)

    print(json.dumps({
        "total": summary["total"],
        "filtered_total": summary["filtered_total"],
        "kept_total": summary["kept_total"],
        "general_kept_total": summary["general_kept_total"],
        "kept_snapshot_count": kept_manifest["document_count"],
        "decision_counts": summary["decision_counts"],
    }, ensure_ascii=False), flush=True)
    if expected:
        print("全库质量筛选判定、过滤清单、质量报告和保留快照的 SHA-256 均一致。", flush=True)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, help="冻结网页快照目录（含 snapshot.json）")
    parser.add_argument("--db", type=Path, help="可选只读 SQLite 主库路径，用于补充附件与 HTML 载体信息")
    parser.add_argument("--out", type=Path, required=True, help="新输出目录（不可已存在）")
    parser.add_argument("--as-of", default="2026-11-25", help="核验基准日期 YYYY-MM-DD")
    parser.add_argument("--seed", type=int, default=20261125, help="抽样核对随机种子")
    parser.add_argument("--exclude-individual", action="store_true", help="导出 kept_snapshot 时同时隔离名单/成绩公示页")
    parser.add_argument("--apply-clean-body", action="store_true", help="导出 kept_snapshot 时写入清洗模板噪声后的正文")
    parser.add_argument("--replay", type=Path, help="已有质量筛选运行目录，按冻结输入原样回放校验")
    args = parser.parse_args()
    try:
        if args.replay:
            original = json.loads((args.replay / "run.json").read_text(encoding="utf-8"))
            snap = args.snapshot or Path(original["snapshot_directory"])
            ctx_file = args.replay / "db_context.jsonl.gz"
            run(
                snap,
                args.out,
                context_path=ctx_file if ctx_file.is_file() else None,
                as_of=original["as_of"],
                seed=original["seed"],
                exclude_individual=original["exclude_individual"],
                clean_text=original["cleaned_body_applied"],
                expected=original,
            )
        elif args.snapshot:
            run(
                args.snapshot,
                args.out,
                db_path=args.db,
                as_of=args.as_of,
                seed=args.seed,
                exclude_individual=args.exclude_individual,
                clean_text=args.apply_clean_body,
            )
        else:
            parser.error("需要指定 --snapshot 或 --replay")
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
