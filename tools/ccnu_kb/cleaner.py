"""M1 正文深度清洗、标题/日期修复、HTML 兜底恢复与分页合并。"""

from __future__ import annotations

import hashlib
import html as html_lib
import re
import sqlite3
import unicodedata
from urllib.parse import urlsplit

from ccnu_selection import quality as q

_STRAY_FORM_EDGE = re.compile(r"^(?:窗体顶端|窗体底端)\s*$")
_STYLE_OR_SCRIPT_BLOCK = re.compile(r"<(?:style|script)[^>]*>.*?</(?:style|script)>", re.I | re.S)
_MSO_COMMENT = re.compile(r"<!--\s*\[if[^\]]*\].*?<!\[endif\]\s*-->", re.I | re.S)
_HTML_TAG = re.compile(r"</?(?:span|div|font|p|br|b|strong|i|em|u|o:p|w:\w+|st1:\w+|v:\w+|table|tr|td|th|tbody|thead|a|img)\b[^>]{0,260}>", re.I)
_MSO_INLINE_NOISE = re.compile(r"(?:mso-[a-z-]+:[^;\"'\n]{0,80};?|font-family\s*:[^;\"'\n]{0,80};?)", re.I)
_HEX_EMAIL_BLOB = re.compile(r"\b[0-9a-f]{48,}\b", re.I)
_MULTI_SPACE = re.compile(r"[ \t\u00a0\u3000]{2,}")
_BLANK_LINES = re.compile(r"\n{3,}")
_PAGINATED_RE = re.compile(r"^(.*)_(\d+)\.htm$", re.I)

_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_HTML_HEADING_RE = re.compile(r"<h[123][^>]*>(.*?)</h[123]>", re.I | re.S)
_HTML_STRIP_TAG = re.compile(r"<[^>]+>")
_HTML_EXPLICIT_DATE = re.compile(
    r"(?:发布时间|发布日期|发文时间|发表时间|上传时间|发布于|成文日期|生成日期|时间|日期)\s*[：:]\s*"
    r"((?:199\d|20[0-3]\d)[-年/.]\d{1,2}[-月/.]\d{1,2})"
)
_BODY_EXPLICIT_DATE = re.compile(
    r"(?:发布时间|发布日期|发文时间|生成日期|成文日期|时间|日期)\s*[：:]\s*"
    r"((?:199\d|20[0-3]\d)[-年/.]\d{1,2}[-月/.]\d{1,2})"
)
_BODY_SIGNOFF_DATE = re.compile(r"((?:199\d|20[0-3]\d)\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日)")
_URL_DATE_YMD8 = re.compile(r"/(20[0-2]\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])\d{4,8}(?:[/?#.]|$)")
_URL_DATE_SLASH = re.compile(r"/(20[0-2]\d)[/-](0?[1-9]|1[0-2])[/-](0?[1-9]|[12]\d|3[01])(?:[/?#.]|$)")
_GENERIC_HEADINGS = frozenset((
    "华中师范大学",
    "华中师范大学教育发展基金会",
    "国家语言资源监测与研究网络媒体中心",
    "首页",
    "通知公告",
    "新闻动态",
    "学术动态",
    "学院新闻",
    "综合新闻",
    "下载专区",
    "联系我们",
    "当前位置",
    "网站导航",
    "栏目导航",
    "相关新闻",
    "相关文章",
    "通知标题",
))
_VLAB_INFO_NAME = re.compile(r"^信息名称\s*[：:]\s*\|?\s*(.+)$")
_ATT_EXT_TAIL = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|wps)$", re.I)


def make_webpage_id(url: str) -> str:
    return "DOC-" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def make_attachment_id(attachment_id: str, url: str) -> str:
    if attachment_id:
        return attachment_id
    return "ATT-" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def normalize_date_str(raw: str, as_of: str = "2026-11-25") -> str:
    """将常见中文/斜杠日期规范为 YYYY-MM-DD 并校验合法区间。"""
    if not raw:
        return ""
    m = re.search(r"(\d{4})\s*[-年/.]\s*(\d{1,2})\s*[-月/.]\s*(\d{1,2})", raw)
    if not m:
        return ""
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (1995 <= y <= 2035 and 1 <= mo <= 12 and 1 <= d <= 31):
        return ""
    iso = f"{y:04d}-{mo:02d}-{d:02d}"
    if iso > as_of or iso < "1995-01-01":
        return ""
    return iso


def deep_clean_body(title: str, body: str, source: str = "", url: str = "") -> tuple[str, dict]:
    """在质量初筛清洗基础上，进一步清除残余 HTML/MSO 标签、窗体标记、加密 hex 邮箱和乱码字符。"""
    cleaned, stats = q.clean_body(title, body, source)
    text = cleaned

    removed_html_mso = False
    removed_hex = False
    removed_replacement = False
    removed_form_edge = False

    if stats["has_html_leak"] or "<" in text or "mso-" in text:
        before = text
        text = _STYLE_OR_SCRIPT_BLOCK.sub(" ", text)
        text = _MSO_COMMENT.sub(" ", text)
        text = _HTML_TAG.sub("", text)
        text = _MSO_INLINE_NOISE.sub("", text)
        removed_html_mso = text != before

    if "\ufffd" in text:
        text = text.replace("\ufffd", "")
        removed_replacement = True

    if stats["has_hex_blob"]:
        is_faculty = urlsplit(url).hostname == "faculty.ccnu.edu.cn"
        before = text
        text = _HEX_EMAIL_BLOB.sub("" if is_faculty else "", text)
        removed_hex = text != before

    if "&" in text and ";" in text:
        text = html_lib.unescape(text)

    out_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _STRAY_FORM_EDGE.match(line):
            removed_form_edge = True
            continue
        # 保留 Markdown 表格管道线结构，仅压缩普通连续空格
        if "|" in line and line.startswith("|"):
            out_lines.append(line)
        else:
            line = _MULTI_SPACE.sub(" ", line).strip()
            if line:
                out_lines.append(line)

    final_text = _BLANK_LINES.sub("\n\n", "\n".join(out_lines)).strip()
    meta = {
        "raw_chars": stats["raw_chars"],
        "cleaned_chars": len(q.compact(final_text)),
        "removed_boilerplate": bool(stats["has_boilerplate"] or stats["has_pdf_fallback"] or removed_form_edge),
        "removed_html_mso": removed_html_mso,
        "removed_hex": removed_hex,
        "removed_replacement": removed_replacement,
        "removed_zero_width": bool(stats["has_zero_width"]),
    }
    return final_text, meta


def clean_attachment_body(body: str) -> str:
    """清理附件提取文本中的零宽字符、乱码与多余空行，保留 [第 X 页]/[工作表] 与 Markdown 表格。"""
    text = unicodedata.normalize("NFKC", body or "")
    text = q._ZERO_WIDTH.sub("", text).replace("\ufffd", "")
    lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            if lines and lines[-1] != "":
                lines.append("")
            continue
        lines.append(line)
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()


def _strip_html_fragment(fragment: str) -> str:
    txt = html_lib.unescape(_HTML_STRIP_TAG.sub(" ", fragment))
    txt = q._ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", txt))
    return re.sub(r"\s+", " ", txt).strip()


def extract_html_title_and_date(raw_html: str, source: str = "", as_of: str = "2026-11-25") -> dict:
    """从存档 HTML 提取正文标题候选和显式发布日期，用于修复坏标题与错位日期。"""
    heading_title = ""
    src_key = q.compact(source)
    for m in _HTML_HEADING_RE.finditer(raw_html):
        cand = _strip_html_fragment(m.group(1))
        if not (4 <= len(cand) <= 140):
            continue
        if cand in _GENERIC_HEADINGS or q.compact(cand) == src_key:
            continue
        if cand.startswith(("欢迎", "当前位置", "友情链接", "Copyright", "版权所有")):
            continue
        heading_title = cand
        break

    page_title = ""
    tm = _HTML_TITLE_RE.search(raw_html)
    if tm:
        cand = _strip_html_fragment(tm.group(1))
        if 4 <= len(cand) <= 160 and cand not in _GENERIC_HEADINGS:
            page_title = cand

    # 优先从正文区域及紧邻头部提取日期，避开侧边栏推荐列表
    recovered_date = ""
    for m in _HTML_EXPLICIT_DATE.finditer(raw_html):
        iso = normalize_date_str(m.group(1), as_of=as_of)
        if iso:
            recovered_date = iso
            break

    return {
        "html_heading": heading_title,
        "html_title": page_title,
        "html_date": recovered_date,
    }


def load_html_repairs(database, urls: list[str], source_by_url: dict[str, str], as_of: str) -> dict[str, dict]:
    """仅对需要修复标题/日期或无正文记录的父页批量读取只读 SQLite HTML。"""
    repairs: dict[str, dict] = {}
    if not urls or database is None:
        return repairs
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as db:
        batch_size = 300
        unique_urls = sorted(set(urls))
        for start in range(0, len(unique_urls), batch_size):
            batch = unique_urls[start : start + batch_size]
            placeholders = ",".join("?" for _ in batch)
            for url, raw_blob in db.execute(f"SELECT url, html FROM pages WHERE url IN ({placeholders})", batch):
                raw_html = raw_blob.decode("utf-8", errors="replace") if isinstance(raw_blob, bytes) else str(raw_blob)
                repairs[url] = extract_html_title_and_date(raw_html, source_by_url.get(url, ""), as_of=as_of)
    return repairs


def _is_generic_title(title: str, source: str) -> bool:
    t = q._ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", title or "")).strip()
    if not t:
        return True
    if t in q._GENERIC_TITLES or t in _GENERIC_HEADINGS:
        return True
    if source and q.compact(t) == q.compact(source):
        return True
    return False


def _body_first_title_candidate(body_clean: str, source: str) -> str:
    """从清洗正文首行提取可靠标题候选（如 nlp、vlab、jjh 简介/章程）。"""
    lines = [l.strip() for l in body_clean.splitlines() if l.strip()]
    if not lines:
        return ""
    first = lines[0]
    m_vlab = _VLAB_INFO_NAME.match(first)
    if m_vlab:
        cand = m_vlab.group(1).strip()
        if 4 <= len(cand) <= 120:
            return cand
    if 4 <= len(first) <= 90 and not first.startswith(("各", "校内各", "根据", "为", "经", "兹定于", "一、", "1.", "1、", "第一章")):
        # 避免把一整句长段落当标题
        if "。" not in first[:-1] and "，" not in first[:12]:
            if not _is_generic_title(first, source):
                return first.rstrip("：:")
    if len(lines) >= 2 and lines[0].startswith("第一章") and "章程" in body_clean[:200]:
        return f"{source}章程" if source else "章程"
    return ""


def repair_title(
    title_raw: str,
    body_clean: str,
    source: str,
    url: str,
    html_info: dict | None = None,
) -> tuple[str, str, bool]:
    """返回 (title_clean, title_repair_source, needs_llm_title)。"""
    raw = q._ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", title_raw or "")).strip()
    cleaned = q._TRAILING_DASH_TITLE.sub("", raw).strip()
    repaired_from = "raw"

    if cleaned != raw:
        repaired_from = "stripped_trailing_dash"

    # 剥离冗长站点名尾缀（如 "-华中师范保卫处"、"-学生资助中心"、"-心理与行为教育部重点实验室"）
    base = q.base_title(cleaned, source)
    if base != cleaned and len(base) >= 5 and not _is_generic_title(base, source):
        cleaned = base
        repaired_from = "stripped_site_suffix"

    if _is_generic_title(cleaned, source):
        # 1. 优先用存档 HTML 的 <h1>/<h2>/<h3>
        if html_info and html_info.get("html_heading"):
            cand = q.base_title(html_info["html_heading"], source)
            if not _is_generic_title(cand, source):
                return cand, "html_heading", False
        # 2. 次选用清洗正文首行（nlp / vlab / jjh 等）
        cand_body = _body_first_title_candidate(body_clean, source)
        if cand_body:
            return cand_body, "body_first_line", False
        # 3. 仍无法规则恢复：保留原值并标记供 M2 Ollama 补全
        return cleaned or raw, "unresolved_generic", True

    # 标题极短（<5字）或含糊（如仅“通知”“公告”“简章”“关于...的通知”无主体）标记可选 M2 补全
    needs_llm = len(q.compact(cleaned)) < 5
    return cleaned, repaired_from, needs_llm


def repair_attachment_title(att_title: str, parent_title: str) -> str:
    """清理附件文件名后缀与空白，若文件名过泛（如 附件1.docx）则结合父通知标题补全上下文。"""
    t = q._ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", att_title or "")).strip()
    stem = _ATT_EXT_TAIL.sub("", t).strip()
    if not stem or re.fullmatch(r"(?:附件|附表|表格|文件|通知|名单)\s*[\d一二三四五六七八九十\-_]*", stem):
        if parent_title:
            return f"{parent_title}（{stem or '附件'}）"
    return stem or t or (f"{parent_title}（附件）" if parent_title else "未命名附件")


def repair_date(
    published_raw: str,
    body_raw: str,
    url: str,
    host: str,
    as_of: str = "2026-11-25",
    html_info: dict | None = None,
) -> tuple[str, str]:
    """返回 (published_date, date_repair_source)。"""
    raw = (published_raw or "").strip()
    is_suspect = (
        not raw
        or raw > as_of
        or raw < "1995-01-01"
        or (host, raw) in q._SUSPECT_HOST_DATES
    )
    if not is_suspect:
        iso = normalize_date_str(raw, as_of=as_of)
        if iso:
            return iso, "raw"

    # 1. 从存档 HTML 显式发布时间恢复（重点修复 kjc 267 篇、jjh 213 篇、空日期页）
    if html_info and html_info.get("html_date"):
        return html_info["html_date"], "html_meta"

    # 2. 从原始正文显式发布时间行恢复（如 nlp 正文第 2 行、houqin 头部）
    m_hdr = _BODY_EXPLICIT_DATE.search((body_raw or "")[:600])
    if m_hdr:
        iso = normalize_date_str(m_hdr.group(1), as_of=as_of)
        if iso:
            return iso, "body_header"

    # 3. 从 URL 路径日期恢复（如 vlab /20160929105723）
    m_url8 = _URL_DATE_YMD8.search(url)
    if m_url8:
        iso = normalize_date_str(f"{m_url8.group(1)}-{m_url8.group(2)}-{m_url8.group(3)}", as_of=as_of)
        if iso:
            return iso, "url_path"
    m_urls = _URL_DATE_SLASH.search(url)
    if m_urls:
        iso = normalize_date_str(f"{m_urls.group(1)}-{m_urls.group(2)}-{m_urls.group(3)}", as_of=as_of)
        if iso:
            return iso, "url_path"

    # 4. 从正文末尾落款日期恢复（仅限末尾 160 字内出现落款日期）
    tail = (body_raw or "")[-180:]
    signoffs = _BODY_SIGNOFF_DATE.findall(tail)
    if signoffs:
        iso = normalize_date_str(signoffs[-1], as_of=as_of)
        if iso:
            return iso, "body_signoff"

    return "", "unresolved"


def merge_paginated_records(records: list[dict]) -> tuple[list[dict], dict[str, str]]:
    """将 *_1.htm / *_2.htm 等分页拆篇网页合并到主页面，返回 (合并后文档列表, 子页URL->主URL映射)。"""
    by_url = {r["url"]: r for r in records}
    parts_by_base: dict[str, list[tuple[int, dict]]] = {}
    absorbed: dict[str, str] = {}

    for rec in records:
        m = _PAGINATED_RE.match(rec["url"])
        if not m:
            continue
        base_url = m.group(1) + ".htm"
        page_num = int(m.group(2))
        if base_url in by_url and page_num >= 1:
            parts_by_base.setdefault(base_url, []).append((page_num, rec))
            absorbed[rec["url"]] = base_url

    merged: list[dict] = []
    for rec in records:
        url = rec["url"]
        if url in absorbed:
            continue
        parts = parts_by_base.get(url)
        if not parts:
            rec["merged_part_urls"] = []
            merged.append(rec)
            continue
        parts.sort(key=lambda pair: (pair[0], pair[1]["url"]))
        body_segments = [rec["body_clean"]] if rec["body_clean"] else []
        seen_keys = {q.compact(rec["body_clean"])} if rec["body_clean"] else set()
        part_urls: list[str] = []
        for _, part in parts:
            part_urls.append(part["url"])
            pb = part["body_clean"]
            pk = q.compact(pb)
            if pb and pk not in seen_keys:
                body_segments.append(pb)
                seen_keys.add(pk)
        rec["body_clean"] = "\n\n".join(body_segments).strip()
        rec["cleaned_chars"] = len(q.compact(rec["body_clean"]))
        rec["merged_part_urls"] = part_urls
        merged.append(rec)
    return merged, absorbed
