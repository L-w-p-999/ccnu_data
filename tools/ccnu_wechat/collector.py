"""有预算的公开 HTTP 采集、官网线索刷新和显式 OCR。"""
from __future__ import annotations

import csv
import json
import re
import time
from functools import partial
from datetime import datetime, timedelta
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, unquote
from zoneinfo import ZoneInfo

from ccnu_pilot.access import Access, StopHost, classify, send_http
from ccnu_registry.html_extractors import parse_page
from .parser import HOST, REMOVED, normalize_url
from .access import WechatAccess, classify as classify_wechat

IMAGE_HOSTS = {"mmbiz.qpic.cn", "mmbiz.qlogo.cn"}
FILE_LIMIT = 20 * 1024 * 1024
RUN_LIMIT = 200 * 1024 * 1024


def import_links(repo, path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream) if path.suffix.lower() == ".csv" else (json.loads(line) for line in stream if line.strip())
        count = 0
        for row in rows:
            repo.enqueue(row["url"], row.get("evidence_url") or "manual", row.get("wechat_account_id", ""))
            count += 1
    return count


def _links(raw, base):
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    # HTML 链接及正文中的裸链接；不能依赖正文是否通过质量闸门。
    links = [a.href for a in parse_page(text, base).anchors]
    links += re.findall(r'https://mp\.weixin\.qq\.com/s(?:/[^\s<>"\']+|\?[^\s<>"\']+)', text)
    return list(dict.fromkeys(unescape(u) for u in links))


def discover_cached(repo, allowed_hosts):
    allowed_hosts = set(allowed_hosts)
    count = 0
    for row in repo.db.execute("SELECT url,html FROM pages ORDER BY url").fetchall():
        if urlsplit(row["url"]).hostname not in allowed_hosts:
            continue
        for url in _links(row["html"], row["url"]):
            try:
                repo.enqueue(url, row["url"])
                count += 1
            except ValueError:
                pass
    return count


def discover_web(repo, pages, *, send=None, per_host=20):
    """每天重查配置入口；历史队列每站按上次检查时间推进，保存续跑位置。"""
    hosts = {urlsplit(u).hostname for u in pages}
    if any(not h or not (h == "ccnu.edu.cn" or h.endswith(".ccnu.edu.cn")) for h in hosts):
        raise ValueError("发现入口必须为已配置的华师官网")
    with repo.db:
        for url in pages:
            if urlsplit(url).scheme != "https":
                raise ValueError("发现入口必须使用 HTTPS")
            repo.db.execute("INSERT OR IGNORE INTO wx_discovery(url) VALUES(?)", (url,))
            repo.db.execute("UPDATE wx_discovery SET checked=0,status='pending' WHERE url=?", (url,))
    access = Access(repo.store, send=send, per_host=per_host, total=per_host * max(1, len(hosts)))
    visits = 0
    while True:
        # 每轮最多查看当前预算量，不对整个站点无限遍历。
        rows = repo.store.rows("SELECT * FROM wx_discovery ORDER BY checked,url")
        selected = next((r for r in rows if urlsplit(r["url"]).hostname in hosts
                         and access.counts[urlsplit(r["url"]).hostname] < per_host
                         and r["checked"] < time.time() - 20 * 3600), None)
        if selected is None:
            break
        url = selected["url"]
        origin = "https://" + urlsplit(url).netloc
        try:
            response = access.fetch(url, origin)
            state = classify(response)
            if state == "正常" and "html" in response.content_type:
                for link in _links(response.body, url):
                    try:
                        repo.enqueue(link, url)
                        continue
                    except ValueError:
                        pass
                    p = urlsplit(link)
                    if p.scheme == "https" and p.hostname == urlsplit(url).hostname and not p.query and re.search(r"\.(?:s?html?|htm)$|/$", p.path, re.I):
                        with repo.db:
                            repo.db.execute("INSERT OR IGNORE INTO wx_discovery(url) VALUES(?)", (link,))
            elif response.code in {301, 302, 303, 307, 308}:
                target = urljoin(url, response.location)
                try:
                    repo.enqueue(target, url)
                except ValueError:
                    if urlsplit(target).scheme == "https" and urlsplit(target).netloc == urlsplit(url).netloc:
                        with repo.db:
                            repo.db.execute("INSERT OR IGNORE INTO wx_discovery(url) VALUES(?)", (target,))
        except StopHost as exc:
            state = str(exc)
        with repo.db:
            repo.db.execute("UPDATE wx_discovery SET checked=?,status=? WHERE url=?", (time.time(), state, url))
        visits += 1
        if visits >= per_host * max(1, len(hosts)):
            break
    return visits


def image_allowed(url, hosts=IMAGE_HOSTS):
    try:
        p = urlsplit(url)
        return p.scheme == "https" and p.hostname in hosts and not p.username and not p.password and p.port in (None, 443)
    except ValueError:
        return False


def _image_bytes_valid(data, mime):
    return (mime.startswith("image/") and
            (data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8\xff") or
             data.startswith((b"GIF87a", b"GIF89a")) or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")))


def import_saved_assets(repo, did, html_path):
    """只导入浏览器已保存的图片；不联网，也不跟随目录外路径或符号链接。"""
    root = html_path.resolve().parent
    candidates = {}
    class SavedImages(HTMLParser):
        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if tag == 'img' and a.get('data-src') and a.get('src'):
                candidates[a['data-src']] = a['src']
    parser = SavedImages()
    parser.feed(html_path.read_text(encoding='utf-8', errors='replace'))
    imported = 0
    received = 0
    for asset in repo.store.rows('SELECT url FROM wx_assets WHERE doc_id=? AND data IS NULL', (did,)):
        src = candidates.get(asset['url'], '')
        p = urlsplit(src)
        if not src or p.scheme or p.netloc or p.query or p.fragment:
            continue
        path = (root / unquote(p.path)).resolve()
        if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size > FILE_LIMIT:
            continue
        data = path.read_bytes()
        received += len(data)
        if received > RUN_LIMIT:
            break
        mime = ('image/png' if data.startswith(b'\x89PNG') else 'image/jpeg' if data.startswith(b'\xff\xd8')
                else 'image/gif' if data.startswith(b'GIF') else 'image/webp' if data.startswith(b'RIFF') else '')
        if _image_bytes_valid(data, mime):
            repo.save_asset(did, asset['url'], data, mime)
            imported += 1
    return {'imported': imported, 'remaining': repo.db.execute('SELECT COUNT(*) FROM wx_assets WHERE doc_id=? AND data IS NULL', (did,)).fetchone()[0]}


def download_assets(repo, access, *, budget=RUN_LIMIT, hosts=IMAGE_HOSTS):
    saved = 0
    received = 0
    for row in repo.store.rows("SELECT * FROM wx_assets WHERE data IS NULL ORDER BY doc_id,position"):
        if not image_allowed(row["url"], hosts):
            with repo.db:
                repo.db.execute("UPDATE wx_assets SET status='source_not_allowed' WHERE doc_id=? AND url=?", (row["doc_id"], row["url"]))
            continue
        if received >= budget:
            break
        try:
            origin = "https://" + urlsplit(row["url"]).netloc
            response = access.fetch(row["url"], origin)
            remaining = budget - received
            received += len(response.body)
            if len(response.body) > min(FILE_LIMIT, remaining):
                state = "over_budget"
            elif response.code == 200 and _image_bytes_valid(response.body, response.content_type):
                repo.save_asset(row["doc_id"], row["url"], response.body, response.content_type)
                saved += len(response.body)
                continue
            else:
                state = "invalid_image:" + classify(response, max_bytes=FILE_LIMIT)
        except StopHost as exc:
            state = str(exc)
        with repo.db:
            repo.db.execute("UPDATE wx_assets SET status=? WHERE doc_id=? AND url=?", (state, row["doc_id"], row["url"]))
    return saved


def fetch_pending(repo, *, send=None, interval=5.0, limit=100, image_hosts=IMAGE_HOSTS, as_of=None, download_images=True):
    """一轮最多 limit 次文章 HTTP 请求（含重试/跳转），默认 100；受限后停主机。"""
    interval = max(0, interval)  # CLI/config 强制 >=5；允许离线测试使用零等待。
    access = WechatAccess(repo.store, send=send or partial(send_http, max_bytes=5 * 1024 * 1024), interval=interval,
                         per_host=limit + 1, total=limit + 1, max_bytes=5 * 1024 * 1024)
    today = datetime.fromisoformat(as_of).date() if as_of else datetime.now(ZoneInfo("Asia/Shanghai")).date()
    cutoff = (today - timedelta(days=365)).isoformat()
    attempts = 0
    rows = repo.store.rows("SELECT * FROM wx_jobs WHERE status='pending' AND attempts<3 ORDER BY rowid")
    for row in rows:
        if attempts >= limit or repo.store.is_paused(HOST):
            break
        url = row["url"]
        request_url = url
        redirects = 0
        while attempts < limit:
            try:
                attempts += 1
                with repo.db:
                    repo.db.execute("UPDATE wx_jobs SET attempts=attempts+1 WHERE url=?", (url,))
                response = access.fetch(request_url, "https://" + HOST)
                if response.code in {301, 302, 303, 307, 308}:
                    redirects += 1
                    if redirects > 3:
                        raise ValueError("重定向次数超限")
                    target = urljoin(request_url, response.location)
                    if urlsplit(target).hostname == HOST and re.search(r"wappoc_appmsgcaptcha|/login|/verify", target):
                        with repo.db:
                            repo.db.execute("INSERT OR REPLACE INTO host_pauses VALUES(?,?,?,?)", (HOST, target, "验证码或登录重定向", ""))
                        raise StopHost("验证码或登录重定向")
                    request_url = normalize_url(target)
                    continue
                if response.code is None or (response.code and response.code >= 500):
                    count = repo.db.execute("SELECT attempts FROM wx_jobs WHERE url=?", (url,)).fetchone()[0]
                    if count < 3 and attempts < limit:
                        continue
                    state = "retry_exhausted" if count >= 3 else "pending"
                elif classify_wechat(response, max_bytes=5 * 1024 * 1024) != "正常" or "html" not in response.content_type:
                    state = "failed"
                elif REMOVED.search(response.text) and 'id="js_content"' not in response.text and "id='js_content'" not in response.text:
                    repo.mark_deleted(url, response.body)
                    break
                else:
                    from .parser import parse_article
                    parsed = parse_article(response.body, request_url)
                    if not parsed["title"] or not parsed["blocks"]:
                        state = "parse_failed"
                    elif parsed["published"] and parsed["published"] < cutoff:
                        # 仍归档，但不把超出回填窗口的文章投影入当前知识库。
                        repo.capture(url, response.body, cutoff=cutoff, resolved_url=request_url)
                        break
                    else:
                        repo.capture(url, response.body, resolved_url=request_url)
                        break
                with repo.db:
                    repo.db.execute("UPDATE wx_jobs SET status=?,detail=? WHERE url=?", (state, f"HTTP {response.code}", url))
                break
            except StopHost as exc:
                with repo.db:
                    state = "paused" if repo.store.is_paused(HOST) else "pending"
                    repo.db.execute("UPDATE wx_jobs SET status=?,detail=? WHERE url=?", (state, str(exc), url))
                break
            except (ValueError, OSError) as exc:
                with repo.db:
                    repo.db.execute("UPDATE wx_jobs SET status='failed',detail=? WHERE url=?", (str(exc), url))
                break
    if download_images and not repo.store.is_paused(HOST):
        image_access = Access(repo.store, send=send or (lambda u: send_http(u, max_bytes=FILE_LIMIT)),
                              interval=interval, per_host=1000, total=1000, max_bytes=FILE_LIMIT)
        download_assets(repo, image_access, hosts=image_hosts)
    return {"article_attempts": attempts, "counts": repo.report()["counts"], "paused": repo.store.is_paused(HOST)}


def refresh(repo, *, days=7, as_of=None, url=None):
    if url:
        repo.enqueue(url, "manual refresh", force=True)
        return 1
    today = datetime.fromisoformat(as_of).date() if as_of else datetime.now(ZoneInfo("Asia/Shanghai")).date()
    cutoff = (today - timedelta(days=days)).isoformat()
    count = 0
    for row in repo.store.rows("SELECT url,metadata,checked FROM wx_articles WHERE content_status<>'deleted'"):
        p = json.loads(row["metadata"])
        if p.get("published", "") >= cutoff and row["checked"] < time.time() - 20 * 3600:
            repo.enqueue(row["url"], "recent refresh", force=True)
            count += 1
    return count


def ocr_article(repo, did, *, ocr, model):
    row = repo.db.execute("SELECT * FROM wx_articles WHERE doc_id=?", (did,)).fetchone()
    if row is None:
        raise ValueError("未知文章 ID")
    p = json.loads(row["metadata"])
    if not repo.account(p) or row["content_status"] in {"unverified", "deleted", "out_of_window"}:
        raise ValueError("文章未审核或不可用于当前知识库")
    texts = {}
    for asset in repo.store.rows("SELECT * FROM wx_assets WHERE doc_id=? ORDER BY position", (did,)):
        if asset["data"] is None:
            continue
        cached = repo.db.execute("SELECT body FROM wx_ocr_cache WHERE sha256=? AND model=? AND parser_version='1'", (asset["sha256"], model)).fetchone()
        body = cached["body"] if cached else ocr(asset["data"]).strip()
        if not body:
            continue
        if not cached:
            with repo.db:
                repo.db.execute("INSERT OR REPLACE INTO wx_ocr_cache VALUES(?,?,?,?)", (asset["sha256"], model, "1", body))
        texts[asset["url"]] = body
    segments = []
    for block in p["blocks"]:
        if block["kind"] == "text":
            segments.append(block["text"])
        elif block["url"] in texts:
            segments.append("[图片文字 OCR]\n" + texts[block["url"]])
    if not texts:
        raise ValueError("没有已下载且可识别的正文图片")
    p["body"] = "\n\n".join(segments)
    p["ocr_body"] = texts
    image_count = sum(b["kind"] == "image" for b in p["blocks"])
    p["content_status"] = "readable" if len(texts) == image_count else "partial"
    with repo.db:
        repo.db.execute("UPDATE wx_articles SET metadata=?,content_status=? WHERE doc_id=?", (json.dumps(p, ensure_ascii=False), p["content_status"], did))
        repo._project(did)
    return {"doc_id": did, "ocr_images": len(texts), "content_status": p["content_status"]}
