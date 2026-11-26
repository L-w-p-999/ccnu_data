"""目标台账使用的确定性标识与 URL 规范化工具。"""

from __future__ import annotations

import hashlib
from urllib.parse import urlsplit, urlunsplit


def stable_id(prefix: str, *parts: str) -> str:
    """根据稳定业务字段生成短标识，保证重复运行不会随机换号。"""

    payload = "\x1f".join(part.strip() for part in parts).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()[:16].upper()
    return f"{prefix}-{digest}"


def normalize_url(url: str) -> str:
    """移除片段、统一主机大小写和默认端口，同时保留有效路径与查询串。"""

    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").lower()
    port = parts.port
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{hostname}:{port}"
    else:
        netloc = hostname
    path = parts.path or "/"
    return urlunsplit((scheme, netloc, path, parts.query, ""))

