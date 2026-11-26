"""采集华中师范大学公开网页，并查询本地知识库。"""

import argparse
import json
from contextlib import closing, contextmanager
from pathlib import Path

from ccnu_pilot.access import Access
from ccnu_pilot.attachment_commands import ACTIONS as ATTACHMENT_ACTIONS, run_attachment_command
from ccnu_pilot.bfs import expand, select_seeds
from ccnu_pilot.browser_batch import DEFAULT_ATTACHMENT_WORKERS, MAX_ATTACHMENT_WORKERS
from ccnu_pilot.ccnu_download import load_project_env
from ccnu_pilot.crawl import PILOT_SOURCES, crawl
from ccnu_pilot.dfs import seed_scope, walk
from ccnu_pilot.export_json import export_json
from ccnu_pilot.initial_web import collect_web
from ccnu_pilot.pdf_content import import_pdf
from ccnu_pilot.render import render_dom
from ccnu_pilot.report import export_report
from ccnu_pilot.storage import Store

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "ccnu_web_pilot"


@contextmanager
def exclusive_run(folder):
    """用操作系统文件锁防止同一知识库并行采集，进程退出后锁会释放。"""

    folder.mkdir(parents=True, exist_ok=True)
    with (folder / ".crawl.lock").open("a+b") as lock:
        try:
            if __import__("os").name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SystemExit("此知识库已有采集进程。") from exc
        yield


def main():
    load_project_env()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["crawl", "dfs", "bfs", "report", "search", "import-pdf",
                                           *sorted(ATTACHMENT_ACTIONS)])
    parser.add_argument("phrase", nargs="?")
    parser.add_argument("--seed", action="append", default=[], help="官网台账中的 HTTPS 种子，可重复指定")
    parser.add_argument("--file", type=Path, help="已获准取得的本地原件")
    parser.add_argument("--folder", type=Path, help="包含已获准下载附件的目录")
    parser.add_argument("--manifest", type=Path, help="校方导出文件与附件记录的 JSON 对照清单")
    parser.add_argument("--parent", help="按父通知地址过滤附件清单")
    parser.add_argument("--visibility", choices=["project", "public"], default="project",
                        help="本地文件的收录可见范围")
    parser.add_argument("--browser", action="store_true", help="在隔离的无头浏览器中渲染 DFS 网页")
    parser.add_argument("--limit", type=int, default=6, help="批量浏览器下载的本轮数量上限")
    parser.add_argument("--spread", action="store_true", help="从不同站点和父通知抽样下载")
    parser.add_argument("--origin", action="append", default=[], help="限定浏览器下载或复核重置的来源（如 https://skc.ccnu.edu.cn）")
    parser.add_argument("--unpause-host", action="append", default=[], help="配合 retry-attachments 解除已核实误判的停站主机")
    parser.add_argument("--include-paused", action="store_true", help="配合 retry-attachments 清理浏览器停站标记")
    parser.add_argument("--include-retryable", action="store_true", help="配合 retry-attachments 重排可重试失败附件")
    parser.add_argument("--include-upgraded", action="store_true", help="配合 retry-attachments 重排新增支持格式（jpg/png/wps）及 32-128 MiB 大文档")
    parser.add_argument("--dry-run", action="store_true", help="配合 retry-attachments / dedupe-attachments / fetch-external-attachments 仅预览受影响条目")
    parser.add_argument("--target", type=int, help="广度优先采集的可检索记录总数")
    parser.add_argument("--initial", action="store_true", help="持续广度优先采集并应用磁盘预算")
    parser.add_argument("--attachments-only", action="store_true", help="配合 bfs --initial 跳过网页队列，仅执行附件补采与校验")
    parser.add_argument("--attachment-workers", type=int, choices=range(1, MAX_ATTACHMENT_WORKERS + 1),
                        help="初始库附件阶段的跨站并发上限，默认四个站点")
    args = parser.parse_args()
    if args.attachment_workers is not None and (args.action != "bfs" or not args.initial):
        parser.error("--attachment-workers 仅适用于 bfs --initial")
    if args.attachments_only and (args.action != "bfs" or not args.initial):
        parser.error("--attachments-only 仅适用于 bfs --initial")
    db_path = DATA / "pilot.sqlite3"
    if args.action in {"crawl", "dfs", "bfs"}:
        with exclusive_run(DATA), closing(Store(db_path)) as store:
            if args.action == "bfs":
                path = ROOT / "data" / "ccnu_websites" / "registry.json"
                registry = json.loads(path.read_text(encoding="utf-8"))["rows"]
                seeds = select_seeds(registry)
                if args.seed:
                    selected = {url for url in args.seed}
                    seeds = [(url, name) for url, name in seeds if url in selected]
                    if len(seeds) != len(selected):
                        parser.error("BFS 种子需要选择官网台账中的公开入口")
                if args.initial:
                    workers = args.attachment_workers or DEFAULT_ATTACHMENT_WORKERS
                    collect_web(store, seeds, registry, DATA, args.target,
                                attachment_workers=workers, attachments_only=args.attachments_only)
                    return
                result = expand(store, seeds, 1000 if args.target is None else args.target,
                                progress=lambda n, d, q: print(f"可检索 {n} 条。已推进第 {d} 层，共 {q} 次请求。",
                                                               flush=True))
                print(json.dumps(result, ensure_ascii=False))
                print(export_json(store, DATA))
            elif args.action == "dfs":
                seeds, hosts = seed_scope(ROOT / "data" / "ccnu_websites" / "registry.json", args.seed)
                visits = walk(store, seeds, hosts, Access(store, per_host=6, total=10),
                              renderer=render_dom if args.browser else None)
                print(json.dumps(visits, ensure_ascii=False, indent=2))
            else:
                crawl(store, PILOT_SOURCES, Access(store))
            print(export_report(store, DATA))
        return
    if not db_path.is_file():
        parser.error("请先运行 crawl 生成本地数据库")
    if args.action in ATTACHMENT_ACTIONS:
        with exclusive_run(DATA), closing(Store(db_path)) as store:
            try:
                run_attachment_command(store, args, DATA)
            except (OSError, ValueError) as exc:
                parser.error(str(exc))
        return
    if args.action == "import-pdf":
        if not args.phrase:
            parser.error("import-pdf 需要父通知地址")
        with exclusive_run(DATA), closing(Store(db_path)) as store:
            try:
                title, size = import_pdf(store, args.phrase, args.file)
            except ValueError as exc:
                parser.error(str(exc))
            print(f"{title}已入库，共 {size} 字符。")
            export_report(store, DATA)
        return
    with closing(Store(db_path)) as store:
        if args.action == "report":
            print(export_report(store, DATA))
        elif args.phrase and args.phrase.strip():
            print(json.dumps(store.search(args.phrase), ensure_ascii=False, indent=2))
        else:
            parser.error("search 需要一个短语")


if __name__ == "__main__":
    main()
