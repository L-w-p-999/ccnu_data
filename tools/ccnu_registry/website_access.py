"""核验公开官网入口，保留协议变化、跳转和访问异常。"""

from __future__ import annotations

import http.client
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from .html_extractors import parse_page
from .http_client import fetch_url
from .models import ParsedPage


@dataclass
class WebsiteAccess:
    """一条入口的访问观测，以及供来源核证使用的页面结构。"""

    final_url: str
    status: str
    http_status: int | None
    page: ParsedPage


def link_key(url: str) -> tuple[str, str, str, str]:
    """匹配证据链接时容许 HTTP/HTTPS 和末尾斜杠差异，保留应用路由。"""

    parts = urlsplit(url)
    return parts.netloc.lower(), parts.path.rstrip("/"), parts.query, parts.fragment


def read_website(url: str) -> WebsiteAccess:
    """普通 HTTP GET 核验一次入口页，并识别常见拦截页和登录页。"""

    try:
        result = fetch_url(url, timeout=7, max_bytes=1_000_000)
    except (OSError, http.client.HTTPException, ValueError):
        return WebsiteAccess(url, "连接异常", None, ParsedPage("", [], [], ""))

    page = parse_page(result.text, result.final_url)
    parts = urlsplit(result.final_url)
    title = page.title
    final_url = result.final_url
    # 认证跳转的查询参数可含一次性状态参数。保留可识别的认证入口即可。
    login_path = re.search(r"(?:^|/)(?:login|[a-z_]*login|authserver)(?:[./]|$)", parts.path, re.I)
    login_page = bool(
        parts.hostname == "account.ccnu.edu.cn"
        or login_path
        or re.search(r"登录|Authentication Service|Sign in|Log in", title, re.I)
    )
    captcha_page = "captcha" in parts.path.lower() or title in {"安全验证", "访问验证", "人机验证"}

    status = result.status_code
    if captcha_page:
        access = "访问验证"
    elif status == 401 or (result.succeeded and login_page):
        access = "需要登录"
    elif status is None:
        access = "连接异常"
    elif not result.succeeded:
        access = f"HTTP {status}"
    elif title in {"404错误提示", "页面不存在", "找不到页面"}:
        access = "页面失效"
    elif title in {"403 Forbidden", "访问被拒绝"}:
        access = "访问受限"
    elif "html" not in result.content_type or not result.text:
        access = "未返回网页"
    elif not page.anchors and page.visible_text.strip() == title.strip() and "<script" in result.text.lower():
        # 有些平台先返回空白应用壳。保留网址，但仅凭普通 HTTP 响应无法确认正文。
        access = "需页面渲染"
    else:
        access = "入口可打开"

    if login_page or captcha_page:
        final_url = parts._replace(query="", fragment="").geturl()
    return WebsiteAccess(final_url, access, status, page)


def probe_website(url: str) -> WebsiteAccess:
    """优先试同一入口的 HTTPS，再核对校方原始 HTTP 地址。"""

    parts = urlsplit(url)
    if parts.scheme != "http":
        return read_website(url)
    https_url = parts._replace(scheme="https").geturl()
    secure = read_website(https_url)
    if secure.status in {"入口可打开", "需页面渲染", "需要登录", "访问验证"}:
        return secure
    return read_website(url)
