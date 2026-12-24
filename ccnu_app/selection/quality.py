"""面向原始网页的数据质量初筛：过滤低质壳页并标注可修复缺陷。"""

from __future__ import annotations

import gzip
import hashlib
from datetime import date
import json
from collections import Counter, defaultdict
from ccnu_app.storage.web import reader
from pathlib import Path
from urllib.parse import urlsplit

# 状态与判定规则都从 rules 读取，本模块只负责将规则应用到网页。
from . import rules
from .rules import (
    DROP_ATTACHMENT_STUB, DROP_EXACT_DUPLICATE, DROP_INDEX_OR_BIB, DROP_INVALID_SHELL,
    DROP_LINK_ONLY, DROP_MEDIA_STUB, FILTERED_STATUSES, KEEP_CLEAN, KEEP_INDIVIDUAL_REVIEW,
    KEEP_NEEDS_CLEANUP, KEPT_STATUSES, clean_body, compact, is_individual_publicity,
)


def _collect_html_signals(db, urls: list[str]) -> dict[str, dict]:
    """仅对少量疑似低质/空壳网址查存档 HTML，确认是否存在图片、视频、内嵌 PDF 或表格。"""
    signals: dict[str, dict] = {}
    batch_size = 400
    for start in range(0, len(urls), batch_size):
        batch = urls[start : start + batch_size]
        placeholders = ",".join("%s" for _ in batch)
        for url, raw_blob in db.execute(f"SELECT url, html FROM pages WHERE url IN ({placeholders})", batch):
            raw_html = raw_blob.decode("utf-8", errors="replace") if isinstance(raw_blob, bytes) else str(raw_blob)
            match = rules._HTML_CONTENT_DIV.search(raw_html)
            zone = match.group(1) if match else raw_html
            signals[url] = {
                "html_img_count": len(rules._HTML_IMG.findall(zone)),
                "html_has_video": bool(rules._HTML_VIDEO.search(zone)),
                "html_has_iframe_pdf": bool(rules._HTML_IFRAME_PDF.search(raw_html)),
                "html_has_table": bool(rules._HTML_TABLE.search(zone)),
            }
    return signals


def load_db_context(database, rows: list[dict]) -> dict[str, dict]:
    """从只读 MySQL 读取附件元信息，并对疑似短页/壳页核对存档 HTML 载体。"""
    context: dict[str, dict] = {}
    with reader(database) as db:
        archived_articles = {r[0] for r in db.related("""
            SELECT j.url FROM web_jobs j WHERE j.kind = 'article'
            AND NOT EXISTS (SELECT 1 FROM web_documents d WHERE d.url = j.url)
        """, column="j.url", has_where=True)}
        att_links: dict[str, list[dict]] = defaultdict(list)
        for r in db.related("SELECT parent_url, url, name, status FROM attachment_links", order=" ORDER BY parent_url,url"):
            att_links[r["parent_url"]].append(dict(r))

        att_text_keys: dict[tuple[str, str], str] = {}
        for r in db.related(
            "SELECT parent_url, url, parse_status, COALESCE(CHAR_LENGTH(body), 0) AS blen FROM current_attachments"
        ):
            key = (r["parent_url"], r["url"])
            att_text_keys[key] = r["parse_status"] if r["blen"] > 0 else "无文本"
        for r in db.related("SELECT parent_url, url, COALESCE(CHAR_LENGTH(body), 0) AS blen FROM pdf_documents"):
            key = (r["parent_url"], r["url"])
            if key not in att_text_keys and r["blen"] > 0:
                att_text_keys[key] = "可读"

        # 先用低开销条件筛出需要核对存档 HTML 载体的短页/壳页（仅 ~2,000 页，几秒内完成）
        probe_urls: list[str] = []
        for row in rows:
            body = row["body"]
            if len(body) < 420 or "福昕" in body or "Adobe Reader" in body:
                cleaned, stats = clean_body(row["title"], body, row["source"])
                if stats["cleaned_chars"] < 60 or stats["has_pdf_fallback"] or rules._IMAGE_POINTER.search(body) or rules._VIDEO_POINTER.search(body):
                    probe_urls.append(row["url"])
        html_signals = _collect_html_signals(db, sorted(set(probe_urls)))

    for row in rows:
        url = row["url"]
        links = att_links.get(url, [])
        sig = html_signals.get(url)
        if not links and not sig and url not in archived_articles:
            continue
        readable = 0
        needs_ocr = 0
        missing = 0
        names: list[str] = []
        for lk in links:
            if lk["name"]:
                names.append(lk["name"])
            st = att_text_keys.get((url, lk["url"]))
            if st in {"可读", "部分可读"}:
                readable += 1
            elif st in {"待 OCR", "待转换", "待复核", "归档待解析"}:
                needs_ocr += 1
            else:
                missing += 1
        entry = {
            "url": url,
            "att_total": len(links),
            "att_readable": readable,
            "att_needs_ocr": needs_ocr,
            "att_missing": missing,
            "att_names": names[:12],
            "att_urls": sorted({lk["url"] for lk in links}),
        }
        if sig:
            entry.update(sig)
        if url in archived_articles:
            entry["archived_article"] = True
        context[url] = entry
    return context


def write_db_context(path: Path, context: dict[str, dict]) -> None:
    """以确定性顺序和固定 gzip 头写出辅助上下文，保证回放哈希一致。"""
    with path.open("wb") as raw_file, gzip.GzipFile(filename="", mode="wb", fileobj=raw_file, mtime=0) as packed:
        for url in sorted(context):
            line = json.dumps(context[url], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            packed.write(line.encode("utf-8") + b"\n")


def read_db_context(path: Path) -> dict[str, dict]:
    context: dict[str, dict] = {}
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            item = json.loads(line)
            context[item["url"]] = item
    return context


def _canonical_rank(item: dict) -> tuple:
    """重复正文组内选出最适合保留的代表页。"""
    host = urlsplit(item["url"]).hostname or ""
    flags = set(item["quality_flags"])
    return (
        item["_archived_article"],
        "GENERIC_OR_BAD_TITLE" in flags,
        "DATE_MISSING_OR_SUSPECT" in flags,
        "BOILERPLATE_IN_BODY" in flags,
        "CHAR_OR_HTML_RESIDUE" in flags,
        host not in rules._AUTHORITATIVE_HOSTS,
        len(item["url"]),
        item["url"],
    )


def _quality_flags(row: dict, stats: dict, att_total: int, as_of: str) -> list[str]:
    """为保留网页打上可修复的数据质量与治理标记。"""
    flags: list[str] = []
    url, title, published, body, source = row["url"], row["title"], row["published"], row["body"], row["source"]
    host = urlsplit(url).hostname or ""

    if stats["has_boilerplate"] or stats["has_pdf_fallback"]:
        flags.append("BOILERPLATE_IN_BODY")
    if stats["has_zero_width"] or stats["has_html_entity"] or stats["has_html_leak"] or stats["has_replacement"] or stats["has_hex_blob"]:
        flags.append("CHAR_OR_HTML_RESIDUE")
    t_strip = title.strip()
    if t_strip in rules._GENERIC_TITLES or compact(t_strip) == compact(source) or bool(rules._TRAILING_DASH_TITLE.search(t_strip)):
        flags.append("GENERIC_OR_BAD_TITLE")
    if not published or published > (as_of or date.today().isoformat()) or published < "1995-01-01" or (host, published) in rules._SUSPECT_HOST_DATES:
        flags.append("DATE_MISSING_OR_SUSPECT")
    if rules._PAGINATED_URL.search(urlsplit(url).path):
        flags.append("PAGINATED_PART")
    if att_total > 0 and rules._ATT_WRAPPER_HINT.search(body):
        flags.append("REFERS_TO_ATTACHMENT")
    if stats["cleaned_chars"] < 60:
        flags.append("SHORT_BODY_REVIEW")
    if is_individual_publicity(title, body):
        flags.append("INDIVIDUAL_PUBLICITY")
    return sorted(flags)


def assess_quality(
    rows: list[dict],
    db_context: dict[str, dict] | None = None,
    *,
    as_of: str = "",
) -> list[dict]:
    """对每篇网页给出唯一质量闸门判定、过滤/修复理由及去重代表映射。"""
    ctx_map = db_context or {}
    decisions: list[dict] = []

    for row in rows:
        url, title, body, source, published = row["url"], row["title"], row["body"], row["source"], row["published"]
        ctx = ctx_map.get(url, {})
        att_total = ctx.get("att_total", 0)
        att_readable = ctx.get("att_readable", 0)
        att_missing = ctx.get("att_missing", 0)
        att_needs_ocr = ctx.get("att_needs_ocr", 0)
        att_names = ctx.get("att_names", [])
        html_imgs = ctx.get("html_img_count", 0)
        html_video = ctx.get("html_has_video", False)
        html_iframe_pdf = ctx.get("html_has_iframe_pdf", False)
        html_table = ctx.get("html_has_table", False)

        cleaned, stats = clean_body(title, body, source)
        cleaned_chars = stats["cleaned_chars"]
        flags = _quality_flags(row, stats, att_total, as_of)
        short_fact = cleaned_chars < 60 and rules._has_short_notice_fact(title, cleaned, source, att_names)

        decision = ""
        reason_codes: list[str] = []
        reason = ""
        target_urls: list[str] = []

        # 1. 硬性无效空壳：演示平台、验证码拦截、测试灌水、空个人主页
        if cleaned_chars < 30 and rules._DEMO_PLATFORM.search(body):
            decision = DROP_INVALID_SHELL
            reason_codes = ["DEMO_PLATFORM_SHELL"]
            reason = "演示平台空壳页，去控件后无正文"
        elif cleaned_chars < 60 and rules._CAPTCHA_SHELL.search(body):
            decision = DROP_INVALID_SHELL
            reason_codes = ["CAPTCHA_OR_AUTH_SHELL"]
            reason = "下载验证码或访问拦截壳页"
        elif (rules._TEST_TITLE.match(title.strip()) and cleaned_chars < 200) or (
            not (stats["has_pdf_fallback"] and cleaned_chars < 30)
            and rules._is_repetitive_spam(stats["ct_base"], body, stats["cleaned_key"])
        ):
            decision = DROP_INVALID_SHELL
            reason_codes = ["TEST_OR_SPAM_REPEAT"]
            reason = "测试占位页或重复短语灌水页"
        elif rules._is_empty_faculty_profile(url, body):
            decision = DROP_INVALID_SHELL
            reason_codes = ["EMPTY_FACULTY_PROFILE"]
            reason = "教师主页无个人简介内容（空模板或仅加密邮箱）"

        # 2. 纯链接 / 外部跳转页（先于附件壳判断纯外链，若指向附件文件则结合附件数判断）
        if not decision and ("http://" in body or "https://" in body) and (cleaned_chars < 650 or body.count("http") >= 3):
            is_ptr, _, ptr_urls = rules._url_pointer_residual(title, body, source)
            if is_ptr:
                target_urls = ptr_urls[:3]
                if att_total > 0 and any(rules._ATT_EXT.search(u) or "downloadattachurl" in u.lower() for u in ptr_urls):
                    decision = DROP_ATTACHMENT_STUB
                    reason_codes = ["ATTACHMENT_LINK_ONLY"]
                    reason = "正文仅为附件下载地址，无独立网页正文"
                else:
                    decision = DROP_LINK_ONLY
                    reason_codes = ["URL_ONLY" if rules._URL.fullmatch(body.strip()) else "URL_POINTER_STUB"]
                    reason = "正文仅为跳转网址或简短外链导语，保留作来源线索"

        # 3. 附件 / 内嵌 PDF 承载壳（网页本身无独立正文，内容完全依赖附件）
        if not decision and cleaned_chars < 300:
            has_att_carrier = att_total > 0 or html_iframe_pdf
            has_att_hint = bool(rules._ATT_WRAPPER_HINT.search(body[:800]))
            if stats["has_pdf_fallback"] or has_att_carrier or has_att_hint:
                att_res = rules._attachment_stub_residual(title, cleaned, source, att_names)
                if stats["has_pdf_fallback"] and att_res < 25:
                    decision = DROP_ATTACHMENT_STUB
                    reason_codes = ["PDF_VIEWER_FALLBACK_ONLY"]
                    reason = "正文仅为在线 PDF 阅读器回退提示，实质内容在内嵌 PDF"
                elif has_att_carrier and att_res < 25 and not short_fact and not (html_table and att_res >= 10):
                    decision = DROP_ATTACHMENT_STUB
                    reason_codes = ["ATTACHMENT_WRAPPER_ONLY"]
                    if att_readable > 0 and att_missing == 0 and att_needs_ocr == 0:
                        reason = f"附件承载壳（无独立正文），关联 {att_total} 份附件已可读"
                    else:
                        reason = f"附件承载壳（无独立正文），关联 {att_total} 份附件（可读 {att_readable} / 缺原件 {att_missing} / 待OCR {att_needs_ocr}）"
                elif not has_att_carrier and has_att_hint and att_res < 18 and cleaned_chars < 150 and not short_fact and not (html_table and att_res >= 10):
                    decision = DROP_ATTACHMENT_STUB
                    reason_codes = ["ATTACHMENT_STUB_TEXT_ONLY"]
                    reason = "正文仅为附件名或“详见附件”占位提示，无独立正文"

        # 4. 栏目列表页 / 外部论文纯题录卡 / 软件下载壳
        if not decision:
            if rules._is_column_index_page(url, title, cleaned):
                decision = DROP_INDEX_OR_BIB
                reason_codes = ["COLUMN_INDEX_LIST"]
                reason = "栏目列表/索引页误入正文库，非单篇原始文档"
            elif cleaned_chars < 200 and rules._is_bib_citation_card(body) and att_total == 0:
                decision = DROP_INDEX_OR_BIB
                reason_codes = ["BIB_CITATION_CARD"]
                reason = "纯外部论文书目题录卡（仅篇名/作者/来源，无摘要与正文）"
            elif cleaned_chars < 120 and rules._SOFTWARE_TOOL_TITLE.match(title.strip()) and att_total == 0:
                decision = DROP_INDEX_OR_BIB
                reason_codes = ["SOFTWARE_TOOL_STUB"]
                reason = "通用阅读器/软件下载说明壳页"

        # 5. 纯图集 / 摄影署名 / 视频壳页 vs 纯空壳
        if not decision and cleaned_chars < 300:
            credit_res, credit_hits = rules._media_credit_residual(title, cleaned, source)
            is_title_echo = rules._title_echo_only(title, body, cleaned, source)
            if cleaned_chars < 15 and not short_fact and not (html_table and cleaned_chars > 0):
                if html_imgs > 0 or html_video or rules._VIDEO_POINTER.search(title + "\n" + body):
                    decision = DROP_MEDIA_STUB
                    reason_codes = ["IMAGE_OR_VIDEO_ONLY_SHELL"]
                    reason = f"去模板控件后无正文（HTML 含 {html_imgs} 张图/媒体），属纯图集或视频页"
                elif is_title_echo:
                    decision = DROP_INVALID_SHELL
                    reason_codes = ["TITLE_ECHO_ONLY"]
                    reason = "正文仅重复标题，未提供额外正文信息"
                else:
                    decision = DROP_INVALID_SHELL
                    reason_codes = ["EMPTY_AFTER_BOILERPLATE"]
                    reason = "去除标题与页面控件后无有效正文"
            elif credit_hits >= 1 and credit_res < 20 and att_total == 0 and not (html_table and credit_res >= 10):
                decision = DROP_MEDIA_STUB
                reason_codes = ["PHOTO_CREDIT_OR_GALLERY_ONLY"]
                reason = "正文仅含摄影/美编/文字/审核等署名或极短图注，无实质正文"
            elif is_title_echo and att_total == 0 and not short_fact and not (html_table and cleaned_chars > 0):
                decision = DROP_INVALID_SHELL
                reason_codes = ["TITLE_ECHO_ONLY"]
                reason = "正文仅重复标题，未提供额外正文信息"
            elif (html_video or rules._VIDEO_POINTER.search(body)) and cleaned_chars < 85 and att_total == 0 and not html_table and ("戳视频" in body or "观看视频" in body):
                decision = DROP_MEDIA_STUB
                reason_codes = ["VIDEO_WRAPPER_STUB"]
                reason = "视频导语壳页，正文无独立事实内容"

        # 6. 通过前置质量闸门 -> 暂标保留（下一步再做清洗后精确去重）
        if not decision:
            if "INDIVIDUAL_PUBLICITY" in flags:
                decision = KEEP_INDIVIDUAL_REVIEW
                reason_codes = ["INDIVIDUAL_PUBLICITY"]
                reason = "有效网页，但属名单/成绩/拟录取等个体公示，建议与通用问答原页隔离"
            elif flags:
                decision = KEEP_NEEDS_CLEANUP
                reason_codes = list(flags)
                reason = "有效原始网页，保留并标记可修复的质量瑕疵"
            else:
                decision = KEEP_CLEAN
                reason_codes = ["QUALITY_OK"]
                reason = "有效原始网页，无明显低质或模板污染问题"

        decisions.append({
            "url": url,
            "title": title,
            "source": source,
            "published": published,
            "decision": decision,
            "reason_codes": reason_codes,
            "reason": reason,
            "quality_flags": flags,
            "raw_chars": stats["raw_chars"],
            "cleaned_chars": cleaned_chars,
            "att_total": att_total,
            "att_readable": att_readable,
            "att_missing": att_missing,
            "att_needs_ocr": att_needs_ocr,
            "html_img_count": html_imgs,
            "canonical_url": "",
            "target_urls": target_urls,
            "_cleaned_key": stats["cleaned_key"],
            "_title_key": stats["ct_base"],
            "_att_sig": "|".join(sorted(ctx.get("att_urls", att_names))),
            "_archived_article": ctx.get("archived_article", False),
        })

    # 7. 对通过初筛的保留页做“去壳后精确正文去重”（区分差异化附件与超短文）
    groups: dict[bytes, list[dict]] = defaultdict(list)
    for item in decisions:
        if item["decision"] not in KEPT_STATUSES:
            continue
        ck = item["_cleaned_key"]
        if len(ck) < 20:
            continue
        if len(ck) < 40 or item["att_total"]:
            # 短文或带附件的网页不能仅按正文合并，日期、栏目站点或下载地址不同都保留原通知。
            identity = (urlsplit(item["url"]).hostname, item["_title_key"], item["published"])
            sig_str = f"S|{identity}|{ck}|{item['_att_sig']}"
        else:
            sig_str = f"L|{ck}|{item['_att_sig']}"
        digest = hashlib.sha256(sig_str.encode("utf-8")).digest()
        groups[digest].append(item)

    for members in groups.values():
        if len(members) <= 1:
            continue
        members.sort(key=_canonical_rank)
        canonical = members[0]
        for dup in members[1:]:
            dup["decision"] = DROP_EXACT_DUPLICATE
            dup["reason_codes"] = ["EXACT_DUPLICATE_AFTER_CLEANING"]
            dup["reason"] = f"清洗模板噪声后与代表页正文完全重复（保留 {canonical['url']}）"
            dup["canonical_url"] = canonical["url"]

    for item in decisions:
        del item["_cleaned_key"]
        del item["_title_key"]
        del item["_att_sig"]
        del item["_archived_article"]

    return decisions


def summarize(decisions: list[dict]) -> dict:
    """汇总判定分布、过滤原因分布、保留页质量标记分布及重点主机统计。"""
    decision_counts = Counter(item["decision"] for item in decisions)
    filtered_reasons = Counter()
    kept_flags = Counter()
    filtered_hosts = Counter()
    for item in decisions:
        if item["decision"] in FILTERED_STATUSES:
            for code in item["reason_codes"]:
                filtered_reasons[code] += 1
            filtered_hosts[urlsplit(item["url"]).hostname or ""] += 1
        else:
            for flag in item["quality_flags"]:
                kept_flags[flag] += 1

    total = len(decisions)
    filtered_total = sum(decision_counts[s] for s in FILTERED_STATUSES)
    kept_total = sum(decision_counts[s] for s in KEPT_STATUSES)
    general_kept = decision_counts[KEEP_CLEAN] + decision_counts[KEEP_NEEDS_CLEANUP]
    return {
        "total": total,
        "filtered_total": filtered_total,
        "kept_total": kept_total,
        "general_kept_total": general_kept,
        "decision_counts": dict(decision_counts.most_common()),
        "filtered_reason_counts": dict(filtered_reasons.most_common()),
        "kept_flag_counts": dict(kept_flags.most_common()),
        "top_filtered_hosts": dict(filtered_hosts.most_common(20)),
    }
