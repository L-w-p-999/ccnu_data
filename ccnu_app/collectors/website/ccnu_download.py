"""华中师范大学研究生院附件下载客户端。环境配置由业务入口显式加载。"""
from __future__ import annotations

import re
import time
import uuid
from email.message import Message
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import requests

from ccnu_app.processing.ocr import (
    DashScopeOCRClient,
)

from .attachment_formats import (
    detect_supported_extension,
    max_bytes_for_extension,
)


def _looks_like_html(response, content: bytes) -> bool:
    """判断响应是否为 HTML 页面。"""
    head = content.lstrip()[:256].lower()

    if head.startswith((
        b"<!doctype html",
        b"<html",
        b"<script",
        b"<div",
    )):
        return True

    content_type = response.headers.get(
        "Content-Type", ""
    ).lower()

    disposition = response.headers.get(
        "Content-Disposition", ""
    ).lower()

    return "html" in content_type and "attachment" not in disposition


_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def _clean_filename(filename: str) -> str:
    """清理文件名，防止路径穿越并剔除 Windows 非法路径字符。"""
    filename = unquote(filename).replace("\\", "/")
    name = Path(filename).name.strip()
    name = _INVALID_FILENAME_CHARS.sub("_", name).strip().rstrip(". ")
    return name


def _resolve_non_conflicting_path(
    target_dir: Path,
    filename: str,
    url: str,
) -> Path:
    """独立落盘遇到重名时附加 wbfileid 或短标识，避免静默覆盖已有文件。"""
    candidate = target_dir / filename
    if not candidate.exists():
        return candidate

    params = parse_qs(urlparse(url).query)
    raw_id = params.get("wbfileid", [""])[0].strip()
    tag = _INVALID_FILENAME_CHARS.sub("_", raw_id)[:16] or uuid.uuid4().hex[:8]
    stem, suffix = candidate.stem, candidate.suffix

    disambiguated = target_dir / f"{stem}_{tag}{suffix}"
    if not disambiguated.exists():
        return disambiguated

    index = 2
    while True:
        numbered = target_dir / f"{stem}_{tag}_{index}{suffix}"
        if not numbered.exists():
            return numbered
        index += 1


# ============================================================
# CCNU Download Client
# ============================================================

class CCNUDownloadClient:
    """华中师范大学研究生院附件下载客户端。"""

    BASE_URL = "https://gs.ccnu.edu.cn"

    DOWNLOAD_PATH = "/system/_content/download.jsp"

    CAPTCHA_PATH = (
        "/system/resource/js/filedownload/createimage.jsp"
    )

    REQUIRED_PARAMS = {
        "urltype": "news.DownloadAttachUrl",
        "owner": "1925099496",
    }

    def __init__(
        self,
        api_key: str | None = None,
        timeout: int = 30,
        *,
        session: requests.Session | None = None,
        input_fn=None,
    ):
        self.timeout = timeout

        self._owns_session = session is None
        self.session = session if session is not None else requests.Session()

        self._input_fn = input_fn
        self.last_filename: str | None = None

        # 允许调用方显式注入密钥。默认在需要验证时读取流水线配置。
        self.api_key = api_key

        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/130.0.0.0 Safari/537.36"
            ),
            "Accept": (
                "text/html,application/xhtml+xml,"
                "application/xml;q=0.9,image/avif,"
                "image/webp,*/*;q=0.8"
            ),
        })

    # --------------------------------------------------------
    # Lifecycle
    # --------------------------------------------------------

    def close(self):
        if self._owns_session:
            self.session.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    # --------------------------------------------------------
    # URL validation
    # --------------------------------------------------------

    @staticmethod
    def is_target_url(url: str) -> bool:
        """专用下载仅接收已约定的研究生院 HTTPS 地址，其他站点沿用通用调度。"""
        try:
            parsed = urlparse(url)
            if parsed.scheme != "https" or parsed.hostname != "gs.ccnu.edu.cn" or parsed.port not in (None, 443):
                return False

            # 精确匹配下载路径
            if parsed.path != CCNUDownloadClient.DOWNLOAD_PATH:
                return False

            # 同一个参数有多个值时不进行专用分流。
            params = parse_qs(parsed.query)

            for key, expected in CCNUDownloadClient.REQUIRED_PARAMS.items():
                if params.get(key) != [expected]:
                    return False

            return len(params.get("wbfileid", [])) == 1

        except (ValueError, TypeError):
            return False

    # --------------------------------------------------------
    # CAPTCHA
    # --------------------------------------------------------

    def _get_captcha(self, referer: str) -> bytes:
        """获取图片。"""
        response = self.session.get(
            self.BASE_URL + self.CAPTCHA_PATH,
            params={"randnum": int(time.time() * 1000)},
            headers={"Referer": referer},
            timeout=self.timeout,
        )

        response.raise_for_status()

        if not response.headers.get(
            "Content-Type", ""
        ).lower().startswith("image/"):
            raise RuntimeError("接口没有返回图片")

        return response.content

    # --------------------------------------------------------
    # OCR helpers
    # --------------------------------------------------------

    def _recognize_captcha(self, image_bytes: bytes) -> str:
        """使用项目共用的 Qwen OCR 客户端识别下载。"""
        # 下载客户端不再自行打开项目配置文件。外部服务凭据必须由调用方显式传入，
        # 避免从另一套工作区或语义模型配置读取不属于本次任务的密钥。
        if not self.api_key:
            raise ValueError("该下载需人工核验，未提供独立的下载凭据")
        ocr_client = DashScopeOCRClient(api_key=self.api_key)

        from PIL import Image

        # 网站可能返回 PNG 或 GIF。转换为共用客户端所需的 JPEG，
        # 保留原始尺寸和字符细节。
        with Image.open(BytesIO(image_bytes)) as image, BytesIO() as jpeg:
            image.convert("RGB").save(jpeg, format="JPEG", quality=95)
            text = ocr_client.ocr_jpeg(jpeg.getvalue())

        # 去掉模型可能插入的空白，保留字符顺序和大小写。
        code = "".join(text.split())
        if not code:
            raise RuntimeError("Qwen OCR 未识别出")
        return code

    # --------------------------------------------------------
    # File detection
    # --------------------------------------------------------

    @staticmethod
    def _detect_extension(content: bytes) -> str:
        """识别附件格式。"""
        detected = detect_supported_extension(content)

        if detected:
            return detected

        signatures = [
            (b"%PDF-", ".pdf"),
            (b"\x89PNG\r\n\x1a\n", ".png"),
            (b"\xff\xd8\xff", ".jpg"),
            (b"GIF87a", ".gif"),
            (b"GIF89a", ".gif"),
            (b"PK\x03\x04", ".zip"),
            (b"\x1f\x8b", ".gz"),
            (b"Rar!\x1a\x07", ".rar"),
        ]

        for magic, ext in signatures:
            if content.startswith(magic):
                return ext

        return ".bin"

    @staticmethod
    def _get_filename(response, content: bytes) -> str:
        """解析 Content-Disposition 文件名。"""
        disposition = response.headers.get(
            "Content-Disposition", ""
        )

        message = Message()
        message["Content-Disposition"] = disposition

        filename = message.get_filename()

        if isinstance(filename, tuple):
            charset, _, raw_name = filename

            if isinstance(raw_name, bytes):
                filename = raw_name.decode(
                    charset or "utf-8",
                    errors="replace",
                )
            else:
                filename = str(raw_name)

        if filename:
            filename = _clean_filename(filename)

            if filename and not Path(filename).suffix:
                filename += CCNUDownloadClient._detect_extension(
                    content
                )

            if filename:
                return filename

        return (
            "download"
            + CCNUDownloadClient._detect_extension(content)
        )

    # --------------------------------------------------------
    # Download
    # --------------------------------------------------------

    def download(
        self,
        url: str,
        output_dir: str | Path,
        *,
        staged_name: str | None = None,
    ) -> Path:
        """下载附件，遇到时使用 Qwen OCR 识别。"""

        if not self.is_target_url(url):
            raise ValueError("不支持的下载 URL")

        # 由附件处理流程明确提供暂存目录，原件入库后由调用方统一清理。
        # 只有调用方显式指定导出位置时，才会在临时目录外保留文件。
        target_dir = Path(output_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

        # 1. 获取下载页面
        page = self.session.get(
            url,
            timeout=self.timeout,
        )
        page.raise_for_status()

        if "请输入下载附件" in page.text:
            # 2. 获取图片
            captcha = self._get_captcha(page.url)
            code = self._recognize_captcha(captcha)

            # 按照网页 JavaScript 的 GET 参数格式提交。
            parsed = urlparse(url)
            params = parse_qs(parsed.query)

            query = {
                key: values[0]
                for key, values in params.items()
            }

            query["codeValue"] = code

            response = self.session.get(
                self.BASE_URL + self.DOWNLOAD_PATH,
                params=query,
                headers={"Referer": url},
                timeout=self.timeout,
            )
            response.raise_for_status()

        elif (
            not _looks_like_html(page, page.content)
            and detect_supported_extension(page.content)
        ):
            response = page

        else:
            raise RuntimeError("未获取到预期的附件响应")

        # 5. 检查文件
        content = response.content

        if not content:
            raise RuntimeError("服务器返回空文件")

        if _looks_like_html(response, content):
            raise RuntimeError(
                "服务器返回 HTML 页面，而不是附件文件"
            )

        extension = self._detect_extension(content)

        if extension == ".bin":
            raise RuntimeError("无法识别附件文件格式")

        size_limit = max_bytes_for_extension(extension)
        if len(content) > size_limit:
            raise RuntimeError(f"下载文件超过 {size_limit // (1024 * 1024)} MiB 上限")

        # 6. 获取文件名（入库暂存模式用 attachment_id 落盘，原始名记在 last_filename；独立保存避免重名覆盖）
        filename = self._get_filename(response, content)
        self.last_filename = filename
        if staged_name:
            safe_stage = _clean_filename(staged_name)
            if not safe_stage:
                raise ValueError("无效的暂存文件名")
            filepath = target_dir / safe_stage
        else:
            filepath = _resolve_non_conflicting_path(target_dir, filename, url)

        # 7. 原子写入，避免下载中断留下半成品
        temp_path = filepath.with_name(
            f".{filepath.name}.{uuid.uuid4().hex}.tmp"
        )

        try:
            temp_path.write_bytes(content)
            temp_path.replace(filepath)
        finally:
            if temp_path.exists():
                temp_path.unlink()

        print(f"下载成功：{filepath.resolve()}", flush=True)
        print(f"文件大小：{len(content)} bytes", flush=True)
        print(f"文件格式：{extension}", flush=True)

        return filepath
