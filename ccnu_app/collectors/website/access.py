"""官网 HTTP 访问。先读取 robots.txt 约束，再限速请求并识别需要暂停的响应。"""

from __future__ import annotations

import http.client
import re
import time
from collections import Counter
from dataclasses import dataclass
from functools import partial
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

USER_AGENT = "CCNU-Knowledge-Pilot/1.0"
MAX_BYTES = 1_000_000
PAUSE_REASONS = {"HTTP 401", "HTTP 403", "HTTP 429", "验证码", "需要登录", "访问受限"}


def _normalize(value: str) -> str:
    # ASCII 保留字符中的百分号编码与原路径有不同语义，只解码非保留字符。
    def unreserved(match):
        char = unquote(match[0])
        return char if re.fullmatch(r"[a-zA-Z0-9._~-]", char) else match[0].upper()

    return quote(re.sub(r"%[0-9a-fA-F]{2}", unreserved, value), safe="/?&=:$*%+;@!,()~'-")


class Robots:
    """合并匹配的用户组，并用最具体的路径规则决定是否允许访问。"""

    def __init__(self, text):
        groups = []
        names, rules = [], []
        self.sitemaps = []
        for line in text.lstrip("\ufeff").splitlines():
            key, _, value = line.split("#", 1)[0].partition(":")
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                if rules:
                    groups.append((names, rules))
                    names, rules = [], []
                names.append(value.lower())
            elif names and key in {"allow", "disallow", "crawl-delay", "request-rate"}:
                rules.append((key, value))
            elif key == "sitemap" and value:
                self.sitemaps.append(value)
        groups.append((names, rules))

        preferred = [rules for names, rules in groups if "ccnu-knowledge-pilot" in names]
        selected = preferred or [rules for names, rules in groups if "*" in names]
        self.paths = []
        self.delay = 0.0
        for group in selected:
            for key, value in group:
                if key in {"allow", "disallow"} and value:
                    raw = _normalize(value)
                    ending = raw.endswith("$")
                    raw = raw.removesuffix("$")
                    pattern = re.escape(raw).replace(r"\*", ".*") + ("$" if ending else "")
                    self.paths.append((len(raw.replace("*", "")), key == "allow", re.compile(pattern)))
                elif key == "crawl-delay" and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
                    self.delay = max(self.delay, float(value))
                elif key == "request-rate" and re.fullmatch(r"[1-9][0-9]*/[0-9]+", value):
                    requests, seconds = map(int, value.split("/"))
                    self.delay = max(self.delay, seconds / requests)

    def allows(self, path):
        matching = [(length, allow) for length, allow, rule in self.paths if rule.match(_normalize(path))]
        return max(matching, default=(0, True))[1]


def _disposition_filename(header: str) -> str:
    if not header:
        return ""
    match = re.search(r"""filename\*\s*=\s*(?:utf-8''|UTF-8'')?([^;\r\n]+)""", header)
    if match:
        return unquote(match.group(1).strip().strip("\"'"))
    match = re.search(r"""filename\s*=\s*(?:"([^"]+)"|'([^']+)'|([^;\r\n]+))""", header)
    if match:
        raw = next(part for part in match.groups() if part is not None).strip()
        return unquote(raw)
    return ""


@dataclass(frozen=True)
class Response:
    """保存有限的响应正文，供页面判型和原文归档使用。"""

    code: int | None
    content_type: str
    body: bytes
    retry_after: str = ""
    charset: str | None = None
    location: str = ""
    filename: str = ""

    @property
    def text(self) -> str:
        for encoding in dict.fromkeys((self.charset, "utf-8-sig", "gb18030")):
            if encoding:
                try:
                    return self.body.decode(encoding)
                except (UnicodeError, LookupError):
                    continue
        return self.body.decode("utf-8", errors="replace")


class _NoRedirect(HTTPRedirectHandler):
    """自动跳转会绕过域名、robots 检查和预算，因此将 3xx 交给任务报告。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def send_http(url: str, *, max_bytes=MAX_BYTES) -> Response:
    """发出一次明确标识用途的 GET，请求失败时保留服务器状态。"""

    try:
        # 站点链接有时直接写出中文文件名。发请求时编码路径和查询值，
        # 保留既有百分号转义及参数分隔符，台账仍保存官网原始 URL。
        parts = urlsplit(url)
        address = parts._replace(
            path=quote(parts.path, safe="/%:@!$&'()*+,;="),
            query=quote(parts.query, safe="/?%:@!$&'()*+,;="),
            fragment="",
        ).geturl()
        request = Request(address, headers={"User-Agent": USER_AGENT, "Connection": "close"})
        timeout = 20 if max_bytes > MAX_BYTES else 10
        with build_opener(_NoRedirect()).open(request, timeout=timeout) as reply:
            return Response(reply.status, reply.headers.get_content_type(),
                            reply.read(max_bytes + 1), reply.headers.get("Retry-After", ""),
                            reply.headers.get_content_charset(),
                            filename=_disposition_filename(reply.headers.get("Content-Disposition", "")))
    except HTTPError as exc:
        with exc:
            return Response(exc.code, exc.headers.get_content_type(), b"",
                            exc.headers.get("Retry-After", ""), location=exc.headers.get("Location", ""))
    except (URLError, OSError, http.client.HTTPException, ValueError):
        return Response(None, "", b"")


def classify(response: Response, *, max_bytes=MAX_BYTES) -> str:
    """根据响应内容核对访问状态，包括使用 HTTP 200 返回的验证页面。"""

    if response.code is None:
        return "连接异常"
    if response.code != 200:
        return f"HTTP {response.code}"
    if len(response.body) > max_bytes:
        return "响应超出大小预算"
    if "html" in response.content_type:
        sample = response.text[:50_000]
        title = re.search(r"<title\b[^>]*>(.*?)</title>", sample, flags=re.I | re.S)
        heading = title.group(1).strip() if title else ""
        has_article = bool(re.search(
            r'\b(?:vsb_content|vsb_content_2|v_news_content|vsbcontent-table-container)\b', sample, re.I
        ))
        # 栏目页或公告可能引用外链 URL，去除 href 属性后再检查验证页标记，避免将正常栏目误判为验证码。
        non_href = re.sub(r"""\bhref\s*=\s*(?:"[^"]*"|'[^']*')""", "", sample, flags=re.I)
        if re.search(r"请输入(?:图形)?验证码|人机验证|安全验证|wappoc_appmsgcaptcha", heading, re.I) or (
            re.search(r"请输入(?:图形)?验证码(?:下载附件|后继续)|wappoc_appmsgcaptcha", non_href, re.I)
            and not has_article
        ):
            return "验证码"
        if not has_article and (
            re.search(
                r"^(?:统一身份认证(?:服务|平台|系统|登录)?(?:\s*$|[- _（(])|用户登录|请登录|登录系统|登录[- ]|sign in|log in)",
                heading, re.I,
            )
            or re.search(r"""<input\b[^>]*\btype\s*=\s*["']?password\b""", sample, re.I)
        ):
            return "需要登录"
        if not has_article and re.search(r"^(?:403|访问受限|访问被拒绝|请求被拦截|Access Denied)", heading, re.I):
            return "访问受限"
    return "正常"


class StopHost(Exception):
    """当前主机无法继续时携带可落入台账的原因。"""


class Access:
    """单进程内串行执行，每次都经过 robots、间隔和请求次数检查。"""

    def __init__(self, store, send=None, *, interval=2.0, per_host=16, total=None, max_bytes=MAX_BYTES):
        self.store = store
        self.send = send or partial(send_http, max_bytes=max_bytes)
        self.max_bytes = max_bytes
        self.interval = interval
        self.per_host = per_host
        self.total = total
        self.counts = Counter()
        self.robots: dict[str, Robots] = {}

    def _request(self, url: str, host: str, delay=0.0) -> Response:
        if self.counts[host] >= self.per_host or (
            self.total is not None and self.counts.total() >= self.total
        ):
            raise StopHost("本轮请求预算已用完")
        # 数据库保存上一次请求的发出时间。立即重启时仍遵守请求间隔。
        wait = max(self.store.last_request() + self.interval,
                   self.store.last_request(host) + delay) - time.time()
        if wait > 60:
            raise StopHost("robots 间隔超过本轮等待预算")
        if wait > 0:
            time.sleep(wait)
        stamp = self.store.record_request(host, url)
        self.counts[host] += 1
        result = self.send(url)
        reason = classify(result, max_bytes=self.max_bytes)
        pause = (host, url, reason, result.retry_after) if reason in PAUSE_REASONS else None
        self.store.record_response(stamp, result.code, reason, pause)
        if reason in PAUSE_REASONS:
            raise StopHost(reason)
        return result

    def fetch(self, url: str, origin: str, *, allow_http: bool = False) -> Response:
        parts = urlsplit(url)
        allowed_schemes = {"http", "https"} if allow_http else {"https"}
        if f"{parts.scheme}://{parts.netloc}" != origin or parts.scheme not in allowed_schemes:
            raise ValueError("网址超出已配置的 HTTPS 来源")
        host = parts.hostname
        if self.store.is_paused(host):
            raise StopHost("网站已暂停")
        if origin not in self.robots:
            response = self._request(origin + "/robots.txt", host)
            if response.code in {404, 410}:
                self.robots[origin] = Robots("")
            elif classify(response) == "正常" and response.code == 200 and "html" not in response.content_type:
                self.robots[origin] = Robots(response.text)
            else:
                raise StopHost(f"robots 未取得（{classify(response)}）")
        rules = self.robots[origin]
        if not rules.allows(parts.path + (f"?{parts.query}" if parts.query else "")):
            raise StopHost("robots 禁止")
        return self._request(url, host, rules.delay)
