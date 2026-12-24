"""OCR 客户端、结果清洗及逐页恢复。采集和附件补救共用同一实现。"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import threading
import time
import urllib.error
import urllib.request
from threading import Lock

from ccnu_app.config import PipelineConfig

# 直接构造 OCR 客户端时也沿用百炼默认值，实际构建优先使用本次加载的 YAML。
DEFAULT_OCR_BASE_URL = PipelineConfig.dashscope_url
DEFAULT_OCR_MODEL = PipelineConfig.ocr_model
_OCR_PROMPT = "Read all the text in the image. Preserve tables in Markdown format. Output text only."

_LATEX_TEXT_WRAP = re.compile(r"\$\s*\\text\s*\{\s*([^}]*?)\s*\}\s*\$")
_MD_FENCE = re.compile(r"^```(?:markdown|md|text)?\s*\n(.*?)\n```\s*$", re.S | re.I)
_EMPTY_IMG_MD = re.compile(r"^!\[[^\]]*\]\([^)]*\)$")


def _clean_ocr_text(raw: str) -> str:
    """清理视觉 OCR 偶发的 Markdown 围栏、空白图占位符与 LaTeX \\text{} 包装。"""
    s = (raw or "").strip()
    m = _MD_FENCE.match(s)
    if m:
        s = m.group(1).strip()
    s = _LATEX_TEXT_WRAP.sub(r"\1", s)
    lines = []
    for line in s.splitlines():
        st = line.strip()
        if not st or _EMPTY_IMG_MD.match(st):
            continue
        lines.append(line.rstrip())
    return "\n".join(lines).strip()


def _normalize_image_to_jpeg(img_bytes: bytes, *, max_side: int = 1800, quality: int = 82) -> bytes | None:
    """使用 PIL 统一转为 RGB JPEG 并限制最大边长，避免大图超限或 CMYK/透明通道报错。"""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            if im.width < 40 or im.height < 40:
                return None
            if im.mode != "RGB":
                if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                    bg = Image.new("RGB", im.size, (255, 255, 255))
                    rgba = im.convert("RGBA")
                    bg.paste(rgba, mask=rgba.split()[-1])
                    im = bg
                else:
                    im = im.convert("RGB")
            if max(im.width, im.height) > max_side:
                im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=quality, optimize=True)
            return buf.getvalue()
    except Exception:
        return None


class DashScopeOCRClient:
    """纯标准库阿里云百炼 qwen-vl-ocr 视觉文字识别客户端（含 429/5xx 指数退避与 token 统计）。"""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_OCR_MODEL,
        api_base: str = DEFAULT_OCR_BASE_URL,
        timeout: int = 75,
        max_tokens: int = 2048,
    ) -> None:
        self._api_key = api_key
        self.model = model
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self.max_tokens = max_tokens
        self._lock = threading.Lock()
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.total_calls = 0

    def ocr_jpeg(self, jpeg_bytes: bytes, *, retries: int = 4) -> str:
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        payload = {
            "model": self.model,
            "temperature": 0.0,
            "max_tokens": self.max_tokens,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                            "min_pixels": 28 * 28 * 4,
                            "max_pixels": 28 * 28 * 1280,
                        },
                        {"type": "text", "text": _OCR_PROMPT},
                    ],
                }
            ],
        }
        raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        endpoint = self.api_base if self.api_base.endswith("/chat/completions") else f"{self.api_base}/chat/completions"
        last_err: Exception | None = None

        for attempt in range(retries + 1):
            try:
                req = urllib.request.Request(
                    endpoint,
                    data=raw_bytes,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {self._api_key}",
                    },
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                usage = res.get("usage") or {}
                with self._lock:
                    self.total_prompt_tokens += int(usage.get("prompt_tokens") or 0)
                    self.total_completion_tokens += int(usage.get("completion_tokens") or 0)
                    self.total_calls += 1
                return _clean_ocr_text(res["choices"][0]["message"]["content"])
            except urllib.error.HTTPError as exc:
                last_err = exc
                if exc.code == 400:
                    # 内容安全拦截或坏图不可重试
                    detail = exc.read().decode("utf-8", errors="replace").replace(self._api_key, "***")[:200]
                    raise RuntimeError(f"OCR HTTP 400: {detail}")
                if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                    wait_s = min(25.0, 2.0 * (2**attempt))
                    time.sleep(wait_s)
                    continue
                detail = exc.read().decode("utf-8", errors="replace").replace(self._api_key, "***")[:200]
                raise RuntimeError(f"OCR HTTP {exc.code}: {detail}")
            except (urllib.error.URLError, TimeoutError, KeyError, IndexError, json.JSONDecodeError) as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(min(15.0, 2.0 * (attempt + 1)))
        raise RuntimeError(f"OCR 重试 {retries} 次后失败：{last_err}")


def should_process(previous: dict | None, *, enabled: bool, retry_failed: bool) -> bool:
    """区分未执行、可重试失败、已完成空结果和已经有完整正文四种状态。"""
    if previous is None:
        return True
    if previous.get("error"):
        return True
    # 写入时已记录是否还有待识别的页面。部分成功的附件也可能有正文，
    # 只有启用 OCR 时才继续补页，避免本地重跑覆盖已有进度。
    if previous["needs_ocr"]:
        return enabled
    return retry_failed and not previous.get("body")


class OCRProgress:
    """为一个附件拦截所有 OCR 调用，按实际渲染图像复用已经识别的页面。"""

    def __init__(self, client, previous: dict | None):
        self.client = client
        self.pages = dict((previous or {}).get("ocr_results", {}))
        self.failed = 0
        self.succeeded = 0
        self.lock = Lock()

    def ocr_jpeg(self, data: bytes) -> str:
        # PDF 页、Word 图片和压缩包子文件共用此接口。仅保留失败附件的分页缓存。
        key = hashlib.sha256(data).hexdigest()
        with self.lock:
            if key in self.pages:
                return self.pages[key]
        try:
            text = self.client.ocr_jpeg(data)
        except Exception:
            # 上层允许返回其余页的可用正文，因此必须在此处单独记录失败状态。
            with self.lock:
                self.failed += 1
            raise
        with self.lock:
            self.pages[key] = text
            self.succeeded += bool(text)
        return text
