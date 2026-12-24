"""单个附件的获取、验证、原件保存和待验证清单。"""

from ccnu_app.storage.web import original, parts
import hashlib
import ipaddress
import re
import subprocess
import tempfile
import unicodedata
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from requests import RequestException

from .access import Access, Response, StopHost, classify
from .attachment_formats import (
    MAX_DOCUMENT_BYTES, SUPPORTED_EXTENSIONS,
    extract_attachment, file_extension, infer_item_extension, max_bytes_for_extension, validate_file,
)
from .ccnu_download import CCNUDownloadClient
from .parse import parse_article

CCNU_RETRYABLE_STATUSES = {
    "待正式下载渠道",
    "点击后未收到文件",
    "需要官网验证",
    "需要官网验证码",
}


def resolve_ccnu_target_url(item):
    """判断附件是否命中研究生院附件下载客户端的目标 URL。"""

    # 保留原始协议，不能通过改写 URL 将普通附件提升为专用客户端任务。
    url = item["url"]
    return url if CCNUDownloadClient.is_target_url(url) else None


@contextmanager
def managed_download_client(client, *, close=True):
    try:
        yield client
    finally:
        if close and client is not None and hasattr(client, "close"):
            client.close()


def attachment_id(parent, url):
    """附件记录跟随父通知与下载地址，同名文件仍能分别管理。"""

    return "ATT-" + hashlib.sha256(f"{parent}\n{url}".encode()).hexdigest()[:20]


def attachment_items(store):
    records = []
    for item in store.attachments():
        # 下载文字保留原样，附件号另存供引用，兼容中文和全角数字。
        label = unicodedata.normalize("NFKC", item["name"]).strip()
        number = re.match(r"附件\s*([0-9]+|[一二三四五六七八九十]+)", label)
        records.append(dict(item, attachment_id=attachment_id(item["parent_url"], item["url"]),
                            attachment_number=number[1] if number else None))
    return records


def _item(store, key):
    item = next((item for item in attachment_items(store) if item["attachment_id"] == key), None)
    if not item:
        raise ValueError(f"附件清单中找不到 {key}")
    return item


def prepare_attachment_import(key, data, *, item, filename=None, embedded_title=None, pre_extracted=None):
    """无数据库副作用的原件校验、哈希与正文提取，可在工作线程池并发执行。"""

    embedded = item["name"] == "页面内嵌 PDF"
    expected = "文档.pdf" if embedded else item["name"]
    if filename and file_extension(expected) not in SUPPORTED_EXTENSIONS:
        # “附件 1”和“点击下载”等原链接文字用于显示。未声明格式时用浏览器文件名辅助验证。
        expected = filename
    extension = validate_file(expected, data, fallback_name=filename)
    title = embedded_title or item["name"]
    digest = hashlib.sha256(data).hexdigest()
    extracted = pre_extracted if pre_extracted is not None else extract_attachment(extension, data)
    if extracted.body:
        # PDF 的字符映射偶尔只给出代理码位。修复可检索副本，原文件和哈希仍按收到的字节保存。
        body = extracted.body.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        if body != extracted.body:
            extracted = replace(extracted, body=body, status="部分可读",
                                detail="正文包含无法解析的 Unicode 字符。" + (extracted.detail or ""))
    return {
        "key": key,
        "item": item,
        "data": data,
        "extension": extension,
        "digest": digest,
        "extracted": extracted,
        "title": title,
    }


def commit_prepared_attachment(store, prepared, acquisition="校方许可文件", visibility="project", *, commit=True):
    """将原件和当前解析结果写入 MySQL，支持外层合并单事务提交。"""

    key = prepared["key"]
    item = prepared["item"]
    data = prepared["data"]
    extension = prepared["extension"]
    digest = prepared["digest"]
    extracted = prepared["extracted"]
    title = prepared["title"]
    latest = store.db.execute("SELECT * FROM web_attachments WHERE attachment_id=%s", (key,)).fetchone()
    if latest and latest["sha256"] == digest and latest["visibility"] == visibility and latest["body"]:
        return latest
    # 只记录原件或权限变更次数。同一附件重新解析不计为一次修改。
    reuse = latest and latest["sha256"] == digest and latest["visibility"] == visibility
    number = (latest["version"] if reuse else latest["version"] + 1) if latest else 1
    row = {
        "attachment_id": key, "version": number, "parent_url": item["parent_url"],
        "url": item["url"], "sha256": digest, "kind": extension[1:],
        "acquired_at": latest["acquired_at"] if reuse else datetime.now(timezone.utc).isoformat(),
        "acquisition": latest["acquisition"] if reuse else acquisition,
        "visibility": visibility, "parse_status": extracted.status,
        "parse_detail": extracted.detail, "body": extracted.body, "title": title,
    }

    def _write():
        store.db.executemany("INSERT IGNORE INTO attachment_originals VALUES(%s,%s,%s)", parts(digest, data))
        store.db.execute("""
            REPLACE INTO web_attachments VALUES(
            %(attachment_id)s,%(version)s,%(parent_url)s,%(url)s,%(sha256)s,%(kind)s,%(acquired_at)s,
            %(acquisition)s,%(visibility)s,%(parse_status)s,%(parse_detail)s,%(body)s,%(title)s)
        """, row)
        if not latest or any(latest[k] != row[k] for k in ("sha256", "visibility", "body", "title", "parse_status")):
            store.db.attachment_changed(row)
        _update_status(store, item, f"原件已保存，{extracted.status}")

    if commit:
        with store.db:
            _write()
    else:
        _write()
    return row


def import_attachment(store, key, data, acquisition="校方许可文件", visibility="project", *,
                      item=None, filename=None):
    """原件按 SHA-256 去重。相同内容重复导入不会重写正文，内容变化时替换当前解析结果。"""

    # 批量下载已从数据库取得完整条目，可直接使用父通知和附件链接。
    if item is None:
        item = _item(store, key)
    embedded_title = None
    if item["name"] == "页面内嵌 PDF":
        original = store.rows("SELECT html FROM pages WHERE url=%s", (item["parent_url"],))[0]
        embedded_title = parse_article(Response(200, "text/html", original["html"]).text, item["parent_url"]).title
    prepared = prepare_attachment_import(key, data, item=item, filename=filename, embedded_title=embedded_title)
    return commit_prepared_attachment(store, prepared, acquisition=acquisition, visibility=visibility, commit=True)


def _update_status(store, item, status):
    store.db.execute(
        "UPDATE attachment_links SET status=%s WHERE parent_url=%s AND url=%s",
        (status, item["parent_url"], item["url"]),
    )


def _fetch_via_ccnu_client(store, key, item, target_url, *, download_client=None,
                           output_dir=None, staging_dir=None, wrap_errors=False):
    """对齐项目暂存风格：默认在独立临时目录按 attachment_id 暂存并保留原始文件名，入库后自动清理。"""

    active_client = download_client if download_client is not None else CCNUDownloadClient()
    with managed_download_client(active_client, close=download_client is None) as active:
        if output_dir is not None:
            try:
                filepath = active.download(target_url, output_dir=output_dir)
            except (RuntimeError, OSError, RequestException) as exc:
                if wrap_errors:
                    raise ValueError(str(exc)) from exc
                raise
            original_name = getattr(active, "last_filename", None) or filepath.name
            return import_attachment(
                store, key, read_local_file(filepath), "官网验证码客户端下载",
                item=item, filename=original_name,
            )
        with tempfile.TemporaryDirectory(prefix="ccnu-attachment-", dir=staging_dir) as directory:
            try:
                filepath = active.download(target_url, output_dir=directory, staged_name=key)
            except (RuntimeError, OSError, RequestException) as exc:
                if wrap_errors:
                    raise ValueError(str(exc)) from exc
                raise
            original_name = getattr(active, "last_filename", None) or filepath.name
            return import_attachment(
                store, key, read_local_file(filepath), "官网验证码客户端下载",
                item=item, filename=original_name,
            )


def fetch_attachment(store, key, access, *, item=None, filename=None, allowed_hosts=None,
                     download_client=None, output_dir=None, staging_dir=None,
                     allow_http=False, allow_external_static=False, allow_ccnu_subdomains=False):
    """只请求清单中的官网链接一次。命中研究生院下载 URL 时走专用客户端流程。"""

    if item is None:
        item = _item(store, key)
    try:
        target_url = resolve_ccnu_target_url(item)
        if target_url is not None:
            data = _fetch_via_ccnu_client(
                store, key, item, target_url,
                download_client=download_client,
                output_dir=output_dir,
                staging_dir=staging_dir,
            )
            return {"attachment_id": key, "status": data["parse_status"], "saved": True}
        url, origin = _download_address(
            item, allowed_hosts=allowed_hosts, allow_http=allow_http,
            allow_external_static=allow_external_static,
            allow_ccnu_subdomains=allow_ccnu_subdomains,
        )
        fetch_kwargs = {"allow_http": True} if (allow_http and url.startswith("http://")) else {}
        response = access.fetch(url, origin, **fetch_kwargs)
        effective_name = filename or getattr(response, "filename", "") or None
        expected_ext = file_extension(effective_name or "") or infer_item_extension(item["name"], item["url"])
        item_limit = max_bytes_for_extension(expected_ext) if expected_ext else MAX_DOCUMENT_BYTES
        result = classify(response, max_bytes=item_limit)
        if result == "正常" and "html" not in response.content_type:
            source_label = "外部公开静态直链下载" if allow_external_static else "官网直接下载"
            data = import_attachment(store, key, response.body, source_label, item=item, filename=effective_name)
            return {"attachment_id": key, "status": data["parse_status"], "saved": True}
        status = "下载入口返回网页" if result == "正常" else result
    except StopHost as exc:
        status = "需要官网验证" if str(exc) == "验证码" else str(exc)
    except (ValueError, RuntimeError, OSError, RequestException) as exc:
        status = str(exc)
    with store.db:
        _update_status(store, item, status)
    return {"attachment_id": key, "status": status}


def is_ccnu_host(hostname):
    """判断主机名是否属于华师校内域名（ccnu.edu.cn 及其子域名）。"""

    if not hostname:
        return False
    lowered = hostname.lower().rstrip(".")
    return lowered == "ccnu.edu.cn" or lowered.endswith(".ccnu.edu.cn")


def _is_public_domain(hostname):
    """排除裸 IP、本机地址与内网主机名，避免外链直连触及非公开目标。"""

    if not hostname or "." not in hostname:
        return False
    lowered = hostname.lower().rstrip(".")
    if lowered in {"localhost"} or lowered.endswith((".local", ".internal", ".lan")):
        return False
    try:
        ipaddress.ip_address(lowered)
        return False
    except ValueError:
        return True


def _download_address(item, *, allowed_hosts=None, allow_http=False, allow_external_static=False,
                      allow_ccnu_subdomains=False):
    """使用校方页面记录的实际附件地址，默认限制为父通知所在 HTTPS 主机。"""

    parts = urlsplit(item["parent_url"])
    target = urlsplit(item["url"])
    same_host = target.netloc == parts.netloc
    official_static = (
        allowed_hosts is not None
        and target.hostname in allowed_hosts
        and not target.query
    )
    campus_static = (
        allow_ccnu_subdomains
        and is_ccnu_host(parts.hostname)
        and is_ccnu_host(target.hostname)
        and not target.query
        and file_extension(unquote(target.path.rsplit("/", 1)[-1])) in SUPPORTED_EXTENSIONS
    )
    external_static = (
        allow_external_static
        and _is_public_domain(target.hostname)
        and not target.query
        and file_extension(unquote(target.path.rsplit("/", 1)[-1])) in SUPPORTED_EXTENSIONS
    )
    if (not parts.hostname or parts.username or target.username
        or not (same_host or official_static or campus_static or external_static)
        or target.scheme not in {"http", "https"}):
        raise ValueError("此附件指向另一个主机，请从官网完成下载后导入")
    keep_http = allow_http and (
        external_static or (campus_static and not (allowed_hosts and target.hostname in allowed_hosts))
    )
    scheme = target.scheme if keep_http else "https"
    return target._replace(scheme=scheme, fragment="").geturl(), f"{scheme}://{target.netloc}"


def download_with_review(store, key, *, download_client=None, output_dir=None, staging_dir=None):
    """打开单个附件的可见浏览器窗口，或对命中的专用 URL 使用验证码下载客户端。"""

    item = _item(store, key)
    target_url = resolve_ccnu_target_url(item)
    if target_url is not None:
        return _fetch_via_ccnu_client(
            store, key, item, target_url,
            download_client=download_client,
            output_dir=output_dir,
            staging_dir=staging_dir,
            wrap_errors=True,
        )
    url, _ = _download_address(item)
    script = Path(__file__).with_name("review_download.cjs")
    with tempfile.TemporaryDirectory(prefix="ccnu-attachment-") as directory:
        staged = Path(directory) / "browser-download"
        try:
            subprocess.run(["node", str(script), url, str(staged)], check=True, timeout=205)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("浏览器会话没有取得原件，请查看官网验证页面或导入已下载的文件") from exc
        return import_attachment(store, key, read_local_file(staged), "官网浏览器下载后导入")


def read_local_file(file: Path, *, max_bytes=MAX_DOCUMENT_BYTES):
    """有界读取浏览器完成下载的原件，超过大小上限的文件由格式检查拒绝。"""

    with file.open("rb") as source:
        return source.read(max_bytes + 1)


def _attachment_dedupe_keys(raw_url):
    parts = urlsplit(raw_url)
    norm_url = parts._replace(scheme="https", fragment="").geturl() if parts.scheme in {"http", "https"} else raw_url
    wb_key = None
    if parts.hostname and parts.query:
        qs = parse_qs(parts.query)
        owner = (qs.get("owner") or [""])[0].strip()
        wbfileid = (qs.get("wbfileid") or [""])[0].strip()
        if owner and wbfileid and owner != "-99999" and wbfileid != "-1":
            wb_key = (parts.hostname.lower(), owner, wbfileid)
    return norm_url, wb_key


def dedupe_local_attachments(store, *, dry_run=False):
    """零网络复用本地已保存原件：按归一化地址或 (host, owner, wbfileid) 补齐跨通知/跨站重复引用。"""

    attachments = store.rows("""
        SELECT v.attachment_id, v.parent_url, v.url, v.sha256, v.kind,
               v.visibility, v.parse_status, v.parse_detail, v.body, v.title
        FROM web_attachments v
        ORDER BY (v.body IS NOT NULL) DESC, v.acquired_at DESC, v.attachment_id
    """)
    by_url = {}
    by_wb = {}
    acquired_ids = set()
    for row in attachments:
        acquired_ids.add(row["attachment_id"])
        norm_url, wb_key = _attachment_dedupe_keys(row["url"])
        by_url.setdefault(norm_url, row)
        if wb_key:
            by_wb.setdefault(wb_key, row)
    legacy = {(row["parent_url"], row["url"]) for row in store.rows("SELECT parent_url,url FROM pdf_documents")}
    has_attempts = True

    matches = []
    same_host = 0
    cross_host = 0
    with_text = 0
    for item in attachment_items(store):
        aid = item["attachment_id"]
        if aid in acquired_ids or (item["parent_url"], item["url"]) in legacy:
            continue
        norm_url, wb_key = _attachment_dedupe_keys(item["url"])
        source = by_url.get(norm_url) or (by_wb.get(wb_key) if wb_key else None)
        if not source:
            continue
        matches.append((item, source))
        if urlsplit(item["url"]).netloc == urlsplit(item["parent_url"]).netloc:
            same_host += 1
        else:
            cross_host += 1
        if source["body"]:
            with_text += 1

    if not dry_run and matches:
        now = datetime.now(timezone.utc).isoformat()
        with store.db:
            for item, source in matches:
                aid = item["attachment_id"]
                title = source["title"] if item["name"] == "页面内嵌 PDF" and source["title"] else item["name"]
                row = {
                    "attachment_id": aid, "version": 1, "parent_url": item["parent_url"],
                    "url": item["url"], "sha256": source["sha256"], "kind": source["kind"],
                    "acquired_at": now, "acquisition": "本地复用已保存原件",
                    "visibility": source["visibility"], "parse_status": source["parse_status"],
                    "parse_detail": source["parse_detail"], "body": source["body"], "title": title,
                }
                store.db.execute("""
                    REPLACE INTO web_attachments VALUES(
                    %(attachment_id)s,%(version)s,%(parent_url)s,%(url)s,%(sha256)s,%(kind)s,%(acquired_at)s,
                    %(acquisition)s,%(visibility)s,%(parse_status)s,%(parse_detail)s,%(body)s,%(title)s)
                """, row)
                store.db.attachment_changed(row)
                _update_status(store, item, f"原件已保存，{source['parse_status']}")
                if has_attempts:
                    store.db.execute("DELETE FROM browser_attachment_attempts WHERE attachment_id=%s", (aid,))
    return {
        "dry_run": dry_run,
        "matched": len(matches),
        "same_host": same_host,
        "cross_host": cross_host,
        "with_text": with_text,
    }


def fetch_external_static_attachments(store, *, limit=50, disk=None, dry_run=False, access=None):
    """按需补采通知中引用的外部公开静态文档（严格遵守 robots、限速与停站规则，排除裸 IP 与内网）。"""

    from .attachment_batch import missing_originals

    candidates = []
    for item in missing_originals(store):
        if item["status"] not in {"待正式下载渠道", "响应超出大小预算"}:
            continue
        parent = urlsplit(item["parent_url"])
        target = urlsplit(item["url"])
        host = (target.hostname or "").lower()
        if (parent.scheme != "https" or target.scheme not in {"http", "https"}
            or not host or target.netloc == parent.netloc
            or host == "ccnu.edu.cn" or host.endswith(".ccnu.edu.cn")
            or not _is_public_domain(host) or target.query):
            continue
        filename = unquote(target.path.rsplit("/", 1)[-1])
        if file_extension(filename) not in SUPPORTED_EXTENSIONS:
            continue
        if store.is_paused(host):
            continue
        candidates.append((item, filename))

    selected = candidates[:limit]
    if dry_run:
        return {
            "dry_run": True,
            "eligible": len(candidates),
            "selected": len(selected),
            "hosts": sorted({urlsplit(item["url"]).hostname.lower() for item, _ in selected}),
        }

    client = access or Access(store, per_host=16, total=max(limit * 2, 1), max_bytes=MAX_DOCUMENT_BYTES)
    results = []
    for item, filename in selected:
        host = (urlsplit(item["url"]).hostname or "").lower()
        if store.is_paused(host):
            continue
        if disk:
            disk.protect_database(store)
        outcome = fetch_attachment(
            store, item["attachment_id"], client, item=item, filename=filename,
            allow_http=True, allow_external_static=True,
        )
        results.append(outcome)
    deduped = dedupe_local_attachments(store)
    saved = sum(bool(row.get("saved")) for row in results)
    return {
        "dry_run": False,
        "eligible": len(candidates),
        "attempted": len(results),
        "saved": saved,
        "deduped": deduped["matched"],
        "results": results,
    }


def matching_uploads(store, directory: Path):
    """只匹配清单中唯一的文件名。重名和浏览器另存名称可手动指定附件 ID。"""

    def normalize(name):
        return unicodedata.normalize("NFKC", name).strip().casefold()

    index = {}
    for item in attachment_items(store):
        index.setdefault(normalize(item["name"]), []).append(item["attachment_id"])
    for file in sorted(directory.iterdir()):
        ids = index.get(normalize(file.name), [])
        if file.is_file() and len(ids) == 1:
            yield ids[0], file


def rescan_attachments(store):
    """用新版解析器从已保存的网页补齐附件记录，复扫过程不访问网络。"""

    previous = len(attachment_items(store))
    pages = store.rows("SELECT j.url,p.html FROM web_jobs j JOIN pages p USING(url) WHERE j.kind='article'")
    with store.db:
        for page in pages:
            url = page["url"]
            doc = parse_article(Response(200, "text/html", page["html"]).text, url)
            store.add_embedded_pdfs(url, doc.embedded_pdfs)
            store.db.executemany("INSERT IGNORE INTO attachment_links(parent_url,url,name) VALUES(%s,%s,%s)",
                                 ((url, address, name) for name, address in doc.attachments))
            if doc.embedded_pdfs and not doc.body:
                store.db.execute("""UPDATE web_jobs SET status='正文为内嵌 PDF',detail=''
                                    WHERE url=%s AND status='未识别到正文'""", (url,))
    return len(attachment_items(store)) - previous


def reparse_attachments(store):
    """仅重新解析当前已保存的原件，无需重新下载。"""

    pending = store.rows("""SELECT attachment_id, sha256, acquisition, visibility
                            FROM web_attachments WHERE body IS NULL ORDER BY attachment_id""")
    return [import_attachment(store, row["attachment_id"], original(store.db, row["sha256"]),
                              row["acquisition"], row["visibility"]) for row in pending]
