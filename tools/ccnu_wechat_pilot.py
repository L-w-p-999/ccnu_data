"""微信公众号采集 CLI。正文默认无需登录；latest-urls 使用专用后台扫码会话。"""
from __future__ import annotations

import argparse
import json
import os
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from ccnu_pilot.storage import Store
from ccnu_wechat import collector
from ccnu_wechat.repository import Repository, load_accounts

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def crawl_lock(folder):
    # 与 ccnu_web_pilot.exclusive_run 使用同一文件；不导入依赖 requests 的旧附件 CLI。
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / ".crawl.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                if not lock.read(1):
                    lock.write(b"\0")
                    lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("此知识库已有采集进程") from exc
        yield


def load_config(path):
    cfg = {"db_path": "data/ccnu_web_pilot/pilot.sqlite3", "registry_path": "data/ccnu_targets/registry.json",
           "accounts_path": "configs/wechat_accounts.json", "discovery_pages": [], "interval": 5.0,
           "article_limit": 100, "image_hosts": sorted(collector.IMAGE_HOSTS), "as_of": ""}
    cfg.update(json.loads(path.read_text(encoding="utf-8")))
    for key in ("db_path", "registry_path", "accounts_path"):
        if cfg.get(key):
            value = Path(cfg[key])
            cfg[key] = value if value.is_absolute() else ROOT / value
        else:
            cfg[key] = None
    if cfg["db_path"] is None or cfg["interval"] < 5 or not 1 <= cfg["article_limit"] <= 100:
        raise ValueError("必须设置数据库路径，间隔至少 5 秒，文章请求预算为 1—100")
    if not set(cfg["image_hosts"]) <= collector.IMAGE_HOSTS:
        raise ValueError("图片白名单仅支持已审核的微信 CDN 主机")
    return cfg


def run_collection(config_path, *, db_override=None):
    cfg = load_config(config_path)
    if db_override:
        cfg["db_path"] = db_override
    with crawl_lock(cfg["db_path"].parent):
        store = Store(cfg["db_path"])
        try:
            repo = Repository(store)
            repo.sync_accounts(load_accounts(cfg["registry_path"], cfg["accounts_path"]))
            hosts = [urlsplit(u).hostname for u in cfg["discovery_pages"]]
            collector.discover_cached(repo, hosts)
            collector.discover_web(repo, cfg["discovery_pages"])
            collector.refresh(repo, as_of=cfg["as_of"] or None)
            result = collector.fetch_pending(repo, interval=cfg["interval"], limit=cfg["article_limit"],
                image_hosts=set(cfg["image_hosts"]), as_of=cfg["as_of"] or None)
            return result
        finally:
            store.close()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("command", choices=("discover", "latest-urls", "import-links", "import-html", "fetch", "browser-fetch", "refresh", "ocr", "status", "report", "run", "unpause"))
    cli.add_argument("--config", type=Path, default=ROOT / "configs/wechat.json")
    cli.add_argument("--file", type=Path)
    cli.add_argument("--url")
    cli.add_argument("--account", default="")
    cli.add_argument("--biz", default="", help="latest-urls：已核验文章的 __biz，用于确认账号身份")
    cli.add_argument("--limit", type=int, default=20, help="latest-urls：文章 URL 数，默认 20，最多 100")
    cli.add_argument("--output", type=Path, help="latest-urls：CSV/JSON 输出目录")
    cli.add_argument("--resume", action="store_true", help="latest-urls：人工确认限流解除后显式恢复")
    cli.add_argument("--article", help="ocr 必填：WX-... 文档 ID")
    cli.add_argument("--model", default="qwen-vl-ocr")
    cli.add_argument("--dry-run", action="store_true")
    cli.add_argument("--headless", action="store_true", help="browser-fetch/latest-urls：无头 Chrome；默认显示专用窗口")
    cli.add_argument("--verify-wait", type=int, default=0, help="browser-fetch/latest-urls：等待用户验证或扫码的秒数（0—300）")
    cli.add_argument("--allow-history", action="store_true", help="browser-fetch：显式收录超过一年窗口的指定文章")
    args = cli.parse_args()
    try:
        cfg = load_config(args.config)
        if args.dry_run:
            print(json.dumps({"dry_run": True, "db_path": str(cfg["db_path"]), "interval": cfg["interval"],
                              "article_limit": cfg["article_limit"], "discovery_pages": cfg["discovery_pages"]}, ensure_ascii=False))
            return
        if args.command == "run":
            print(json.dumps(run_collection(args.config), ensure_ascii=False))
            return
        # 读取报告不迁移表，不改写审核记录，不获取网络。
        if args.command in {"status", "report"}:
            import sqlite3
            from ccnu_wechat.repository import snapshot_payload
            with sqlite3.connect(cfg["db_path"].resolve().as_uri() + "?mode=ro", uri=True) as db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN")
                print(json.dumps(snapshot_payload(db), ensure_ascii=False, indent=2))
            return
        if args.command == "latest-urls":
            if not args.account:
                cli.error("latest-urls 必须通过 --account 提供公众号名称")
            from ccnu_wechat.latest import collect_latest
            with crawl_lock(cfg["db_path"].parent):
                result = collect_latest(account=args.account, biz_id=args.biz, limit=args.limit,
                    output=args.output or cfg["db_path"].parent / "latest_urls",
                    profile=cfg["db_path"].parent / "latest_discovery/platform_profile",
                    headless=args.headless, verify_wait_seconds=args.verify_wait, resume=args.resume)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if result.get("status") != "ok":
                raise SystemExit(2)
            return
        with crawl_lock(cfg["db_path"].parent):
            store = Store(cfg["db_path"])
            try:
                repo = Repository(store)
                repo.sync_accounts(load_accounts(cfg["registry_path"], cfg["accounts_path"]))
                if args.command == "import-links":
                    if not args.file:
                        cli.error("import-links 必须提供 --file")
                    result = {"imported": collector.import_links(repo, args.file)}
                elif args.command == "import-html":
                    if not args.file or not args.url:
                        cli.error("import-html 必须提供 --file 和 --url")
                    url = repo.enqueue(args.url, "local HTML", args.account)
                    local_limit = 32 * 1024 * 1024
                    if args.file.stat().st_size > local_limit:
                        raise ValueError("本地 HTML 超出 32 MiB 大小预算")
                    did = repo.capture(url, args.file.read_bytes(), max_bytes=local_limit)
                    result = {"doc_id": did, "local_images": collector.import_saved_assets(repo, did, args.file)}
                elif args.command == "browser-fetch":
                    if not args.url:
                        cli.error("browser-fetch 必须提供 --url")
                    if not 0 <= args.verify_wait <= 300:
                        cli.error("--verify-wait 必须在 0—300 秒之间")
                    from ccnu_wechat.browser import collect_url
                    result = collect_url(repo, args.url, cfg["db_path"].parent / "browser_articles",
                        profile=cfg["db_path"].parent / "wechat_browser_profile", headless=args.headless,
                        verify_wait_seconds=args.verify_wait, allow_history=args.allow_history)
                elif args.command == "discover":
                    count = collector.discover_cached(repo, [urlsplit(u).hostname for u in cfg["discovery_pages"]])
                    result = {"cached_links": count, "website_visits": collector.discover_web(repo, cfg["discovery_pages"])}
                elif args.command == "refresh":
                    result = {"queued": collector.refresh(repo, as_of=cfg["as_of"] or None, url=args.url)}
                elif args.command == "unpause":
                    # 显式操作，绝不因重新启动自动清除平台限制。
                    with store.db:
                        store.db.execute("DELETE FROM host_pauses WHERE host='mp.weixin.qq.com'")
                        store.db.execute("UPDATE wx_jobs SET status='pending',attempts=0 WHERE status='paused'")
                    result = {"unpaused": "mp.weixin.qq.com"}
                elif args.command == "ocr":
                    if not args.article:
                        cli.error("ocr 必须通过 --article 指定文章")
                    from ccnu_kb.pipeline import load_dotenv_if_present
                    from ccnu_kb.attachment_rescue import DashScopeOCRClient, _normalize_image_to_jpeg
                    load_dotenv_if_present(ROOT / ".env")
                    key = os.environ.get("DASHSCOPE_API_KEY", "")
                    if not key:
                        raise ValueError("手动 OCR 需要 DASHSCOPE_API_KEY")
                    client = DashScopeOCRClient(api_key=key, model=args.model)
                    def recognize(data):
                        image = _normalize_image_to_jpeg(data)
                        if image is None:
                            raise ValueError("图片无法转换为 JPEG，需要 Pillow")
                        return client.ocr_jpeg(image)
                    result = collector.ocr_article(repo, args.article, ocr=recognize, model=args.model)
                else:
                    result = collector.fetch_pending(repo, interval=cfg["interval"], limit=cfg["article_limit"],
                        image_hosts=set(cfg["image_hosts"]), as_of=cfg["as_of"] or None)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                if args.command == "browser-fetch" and result.get("status") != "ok":
                    raise SystemExit(2)
            finally:
                store.close()
    except (ValueError, OSError, RuntimeError) as exc:
        cli.exit(1, f"微信采集失败：{exc}\n")


if __name__ == "__main__":
    main()
