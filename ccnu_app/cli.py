"""用户与运维入口。只解析参数、调用用例和输出结果，任务处理逻辑留在应用层。"""

import argparse
import json
import sys
from contextlib import closing
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from ccnu_app.app import Application
from ccnu_app.commands import COMMANDS, run_command
from ccnu_app.config import DEFAULT_CONFIG, TEMPLATE, Settings
from ccnu_app.models import Source, Task


def parser():
    cli = argparse.ArgumentParser(prog="python -m ccnu_app", description="华师知识库本地应用")
    cli.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="应用配置路径")
    actions = cli.add_subparsers(dest="action", required=True)
    actions.add_parser("config", help="校验并显示当前生效的配置，不输出密钥值，不打开数据库")
    actions.add_parser("init", help="首次创建本地配置并初始化应用数据库表")
    for name, help_text in (("run", "独占执行一项任务"), ("submit", "向常驻进程提交任务")):
        action = actions.add_parser(name, help=help_text)
        action.add_argument("task", choices=list(Task), type=Task,
                             help="web 拉官网，wechat 拉公众号（可能计费），publish 加工接收表，verify 验收，benchmark 评测，crawl 原库采集，build 增量加工")
    worker = actions.add_parser("worker", help="分渠道并发消费持久任务并按配置定时执行")
    worker.add_argument("--once", action="store_true", help="只领取一项到期任务，不触发调度")
    actions.add_parser("stop", help="通知执行器在当前任务结束后退出")
    actions.add_parser("status", help="查看心跳、各渠道文档和切块数量、缓存与任务").add_argument(
        "--limit", type=int, default=10, choices=range(1, 101), metavar="1-100")
    actions.add_parser("retry", help="重新排队指定失败任务").add_argument("job_id")
    get = actions.add_parser("get", help="按渠道和文档编号回读当前文档")
    get.add_argument("source", type=Source, choices=list(Source))
    get.add_argument("doc_id")
    admin = actions.add_parser("admin", help="运行采集、构建和评测等专项命令")
    admin.add_argument("command", choices=sorted(COMMANDS))
    admin.add_argument("arguments", nargs=argparse.REMAINDER)
    return cli


def _print(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def dispatch(app: Application, args) -> int:
    action = args.action
    if action == "init":
        _print({"database": app.settings.database})
    elif action == "status":
        _print(app.status(args.limit))
    elif action == "get":
        record = app.library.document(args.source, args.doc_id)
        _print(record)
        return int(record is None)
    elif action == "submit":
        _print({"job_id": app.queue.submit(args.task, {})})
    elif action == "retry":
        app.queue.retry(args.job_id)
        _print({"queued": args.job_id})
    elif action == "stop":
        app.runtime.request_stop()
        _print(app.runtime.status())
    elif action == "run":
        return int(not app.run(args.task))
    elif action == "worker":
        return int(not app.run(None, once=args.once))
    return 0


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    settings = None
    try:
        # 保留专项命令后置 --config 的写法，所有入口最终都只读取一份配置。
        if args.action == "admin":
            if any(token in {"-h", "--help"} for token in args.arguments):
                return run_command(args.command, args.arguments, Settings())
            local = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
            local.add_argument("--config", type=Path, default=args.config)
            options, args.arguments = local.parse_known_args(args.arguments)
            args.config = options.config
        if args.action == "init" and args.config == DEFAULT_CONFIG and not DEFAULT_CONFIG.exists():
            # 首次检出时只有空密钥模板。独占创建，绝不覆盖已有的本地文件。
            template = TEMPLATE.read_bytes()
            with DEFAULT_CONFIG.open("xb") as target:
                target.write(template)
        settings = Settings.load(args.config)
        if args.action == "config":
            _print(settings.preview())
            return 0
        if args.action == "admin":
            return run_command(args.command, args.arguments, settings)
        with closing(Application(settings)) as app:
            return dispatch(app, args)
    except (RuntimeError, OSError, ValueError, KeyError, SQLAlchemyError) as exc:
        detail = settings.redact(str(exc)) if settings else str(exc)
        print(f"执行失败，{detail}", file=sys.stderr)
        return 1
