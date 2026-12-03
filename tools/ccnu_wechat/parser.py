"""微信 URL、文章身份和有序图文解析。仅读取页面，不执行脚本。"""
from __future__ import annotations

import html
import re
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

HOST = "mp.weixin.qq.com"
REMOVED = re.compile(r"该内容已被发布者删除|此内容因违规无法查看|该内容暂时无法查看|此内容已被发布者删除")


def normalize_url(url):
    p = urlsplit(html.unescape(url.strip()))
    if (p.scheme != "https" or p.hostname != HOST or p.username or p.password
            or p.port not in (None, 443) or not re.fullmatch(r"/s(?:/[A-Za-z0-9_-]+)?", p.path)):
        raise ValueError("仅接受 HTTPS mp.weixin.qq.com/s 文章链接")
    query = parse_qs(p.query)
    if p.path == "/s" and not all(query.get(k) for k in ("__biz", "mid", "idx")):
        raise ValueError("长链接缺少 __biz/mid/idx")
    keep = {k: query[k][0] for k in ("__biz", "mid", "idx", "sn") if query.get(k)}
    return urlunsplit(("https", HOST, p.path, urlencode(keep) if p.path == "/s" else "", ""))


def article_key(url):
    normalized = normalize_url(url)
    p = urlsplit(normalized)
    q = parse_qs(p.query)
    return "|".join(q[k][0] for k in ("__biz", "mid", "idx")) if p.path == "/s" else p.path


class _Parser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.blocks = []
        self.text = []
        self.fields = {}
        self.metas = {}
        self.links = []

    def flush(self):
        value = "".join(self.text).strip()
        if value:
            self.blocks.append({"kind": "text", "text": value})
        self.text = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            self.metas[a.get("property", a.get("name", ""))] = a.get("content", "")
        active = a.get("id") == "js_content" or any(x[1] for x in self.stack)
        field = {"activity-name": "title", "js_name": "account_name", "publish_time": "published"}.get(a.get("id"))
        skip = tag in {"script", "style", "noscript"} or any(x[3] for x in self.stack)
        if active and not skip:
            if tag == "img":
                source = a.get("data-src") or a.get("src", "")
                if source:
                    self.flush()
                    self.blocks.append({"kind": "image", "url": source, "alt": a.get("alt", "")})
            elif tag == "a" and a.get("href"):
                self.links.append(a["href"])
            elif tag == "tr":
                self.text.append("\n| ")
            elif tag == "br" or tag in {"p", "section", "h1", "h2", "h3"}:
                self.text.append("\n")
        if tag not in {"meta", "img", "br", "hr", "input", "link", "source", "wbr"}:
            self.stack.append((tag, active, field, skip))

    def handle_endtag(self, tag):
        if any(x[1] for x in self.stack) and not any(x[3] for x in self.stack):
            if tag in {"td", "th"}:
                self.text.append(" | ")
            elif tag in {"p", "section", "div", "tr", "table"}:
                self.text.append("\n")
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, value):
        for _, _, field, skip in self.stack:
            if field and not skip:
                self.fields[field] = self.fields.get(field, "") + value
        if any(x[1] for x in self.stack) and not any(x[3] for x in self.stack):
            self.text.append(value)


def _variable(raw, names):
    for name in names:
        m = re.search(r"\b" + re.escape(name) + r'''\s*(?:=|:)\s*["']([^"']*)["']''', raw)
        if m:
            value = re.sub(r"\\x([0-9a-fA-F]{2})|\\u([0-9a-fA-F]{4})",
                           lambda x: chr(int(x.group(1) or x.group(2), 16)), m.group(1))
            return html.unescape(value)
        number = re.search(r"\b" + re.escape(name) + r"\s*(?:=|:)\s*(\d+)\b", raw)
        if number:
            return number.group(1)
    return ""


def parse_article(raw, url):
    raw = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    p = _Parser()
    p.feed(raw)
    p.flush()
    for block in p.blocks:
        if block["kind"] == "text":
            block["text"] = re.sub(r"[ \t]+", " ", block["text"])
            block["text"] = re.sub(r"\n\s*\n+", "\n\n", block["text"]).strip()
        elif block["url"]:
            block["url"] = urljoin(url, html.unescape(block["url"]))
    q = parse_qs(urlsplit(url).query)
    biz = _variable(raw, ("biz", "__biz")) or q.get("__biz", [""])[0]
    mid = _variable(raw, ("mid", "appmsgid")) or q.get("mid", [""])[0]
    idx = _variable(raw, ("idx", "itemidx")) or q.get("idx", [""])[0]
    published = p.fields.get("published", "").strip() or _variable(raw, ("publish_time", "ct"))
    m = re.search(r"(20\d{2})[-年/](\d{1,2})[-月/](\d{1,2})", published)
    if m:
        try:
            published = datetime(*(int(n) for n in m.groups())).date().isoformat()
        except ValueError:
            published = ""
    elif published.isdigit() and len(published) == 10:
        published = datetime.fromtimestamp(int(published), ZoneInfo("Asia/Shanghai")).date().isoformat()
    else:
        published = ""
    return {"title": p.fields.get("title", "").strip() or p.metas.get("og:title", ""),
            "account_name": p.fields.get("account_name", "").strip(), "biz_id": biz, "mid": mid, "idx": idx,
            "wechat_id": _variable(raw, ("user_name", "alias")), "published": published,
            "body": "\n\n".join(b["text"] for b in p.blocks if b["kind"] == "text"),
            "blocks": p.blocks, "links": [urljoin(url, link) for link in p.links],
            "identity": "|".join((biz, mid, idx)) if all((biz, mid, idx)) else article_key(url)}
