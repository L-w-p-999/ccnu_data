"""小规模目标核验所需的 HTTP 客户端。

该模块只使用 Python 标准库，便于在没有预装第三方依赖的环境中复现。它保留
最终跳转地址、状态码、响应类型和错误信息；这些字段后续会进入目标台账，而不
会把 403、验证码或登录页面误记成成功获取。
"""

from __future__ import annotations

import re
import socket
import ssl
import urllib.error
import urllib.request
from email.message import Message

from .models import FetchResult


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36 "
    "CCNU-Target-Registry/1.0"
)


def _detect_charset(headers: Message, body: bytes) -> str:
    """按响应头、HTML 声明和常见中文编码顺序判断字符集。"""

    header_charset = headers.get_content_charset()
    if header_charset:
        return header_charset

    head = body[:4096].decode("ascii", errors="ignore")
    match = re.search(
        r"charset\s*=\s*['\"]?([a-zA-Z0-9._-]+)", head, flags=re.IGNORECASE
    )
    if match:
        return match.group(1)
    return "utf-8"


def _decode_body(headers: Message, body: bytes) -> str:
    """解码响应正文，并为历史中文站点提供 GB18030 回退。"""

    preferred = _detect_charset(headers, body)
    attempted: set[str] = set()
    for charset in (preferred, "utf-8", "gb18030"):
        normalized = charset.lower()
        if normalized in attempted:
            continue
        attempted.add(normalized)
        try:
            return body.decode(charset)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", errors="replace")


def _read_limited(response, max_bytes: int) -> tuple[bytes, bool]:
    """限制单页读取量，避免异常大响应耗尽内存。"""

    body = response.read(max_bytes + 1)
    return body[:max_bytes], len(body) > max_bytes


def fetch_url(url: str, timeout: float = 20.0, max_bytes: int = 2_000_000) -> FetchResult:
    """获取一个 URL，并将 HTTP 错误也转换为可落表的结果。

    TLS 校验保持开启。若某个旧站证书异常，应在台账中进入待协调状态，而不是
    通过关闭证书验证掩盖来源风险。
    """

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.5",
            "Connection": "close",
        },
    )
    context = ssl.create_default_context()

    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            body, truncated = _read_limited(response, max_bytes)
            content_type = response.headers.get_content_type() or ""
            text = _decode_body(response.headers, body) if _is_text(content_type) else ""
            return FetchResult(
                requested_url=url,
                final_url=response.geturl(),
                status_code=response.status,
                content_type=content_type,
                body=body,
                text=text,
                truncated=truncated,
            )
    except urllib.error.HTTPError as exc:
        body, truncated = _read_limited(exc, max_bytes)
        content_type = exc.headers.get_content_type() if exc.headers else ""
        text = _decode_body(exc.headers, body) if exc.headers and _is_text(content_type) else ""
        return FetchResult(
            requested_url=url,
            final_url=exc.geturl(),
            status_code=exc.code,
            content_type=content_type,
            body=body,
            text=text,
            truncated=truncated,
            error=f"HTTP {exc.code}: {exc.reason}",
        )
    except (urllib.error.URLError, socket.timeout, TimeoutError, ssl.SSLError) as exc:
        return FetchResult(
            requested_url=url,
            final_url=url,
            status_code=None,
            content_type="",
            body=b"",
            text="",
            truncated=False,
            error=f"{type(exc).__name__}: {exc}",
        )


def _is_text(content_type: str) -> bool:
    """判断响应是否适合按文本解码。"""

    return (
        content_type.startswith("text/")
        or content_type in {"application/xhtml+xml", "application/xml", "application/json"}
        or not content_type
    )

