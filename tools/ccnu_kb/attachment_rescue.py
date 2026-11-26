"""附件补救解析与云端视觉 OCR 模块（只读主库 SQLite，按 sha256 持久化缓存，无缝汇入 M1/M2 流水线）。

覆盖范围：
1. 压缩包递归解析：.zip（自动修正 Windows GB18030 中文文件名）与 .rar（调用 Windows 内置 bsdtar）
2. 扫描版 PDF 与图片附件：pymupdf 文本优先 + 150 DPI 渲染 + 阿里云百炼 qwen-vl-ocr 并发识别
3. 异常/旧格式抢救：pypdf 报错 PDF（pymupdf 容错）、旧版 .ppt（OLE2 TextCharsAtom 流提取）、
   无字 .doc（提取内嵌扫描图片走 OCR）、损坏 .docx（XML 段落降级提取）
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import sqlite3
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from pathlib import Path
from zipfile import BadZipFile, ZipFile

_TOOLS_DIR = Path(__file__).resolve().parents[1]
import sys

if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from ccnu_pilot import attachment_formats as af  # noqa: E402

DEFAULT_OCR_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_OCR_MODEL = "qwen-vl-ocr"
_OCR_PROMPT = "Read all the text in the image. Preserve tables in Markdown format. Output text only."

_SKIP_ARCHIVE_EXTS = {".mp4", ".wmv", ".avi", ".mov", ".mpg", ".mp3", ".wav", ".exe", ".msi", ".dll", ".apk", ".ds_store"}
_LATEX_TEXT_WRAP = re.compile(r"\$\s*\\text\s*\{\s*([^}]*?)\s*\}\s*\$")
_MD_FENCE = re.compile(r"^```(?:markdown|md|text)?\s*\n(.*?)\n```\s*$", re.S | re.I)
_EMPTY_IMG_MD = re.compile(r"^!\[[^\]]*\]\([^)]*\)$")
_JPEG_SIG = re.compile(rb"\xff\xd8\xff.{10000,}?\xff\xd9", re.S)
_PNG_SIG = re.compile(rb"\x89PNG\r\n\x1a\n.{10000,}?IEND\xaeB`\x82", re.S)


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
                    detail = exc.read().decode("utf-8", errors="replace")[:200]
                    raise RuntimeError(f"OCR HTTP 400: {detail}")
                if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                    wait_s = min(25.0, 2.0 * (2**attempt))
                    time.sleep(wait_s)
                    continue
                detail = exc.read().decode("utf-8", errors="replace")[:200]
                raise RuntimeError(f"OCR HTTP {exc.code}: {detail}")
            except (urllib.error.URLError, TimeoutError, KeyError, IndexError, json.JSONDecodeError) as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(min(15.0, 2.0 * (attempt + 1)))
        raise RuntimeError(f"OCR 重试 {retries} 次后失败：{last_err}")


def extract_ppt_ole_text(data: bytes) -> str:
    """从旧版二进制 .ppt（OLE2 PowerPoint Document 流）提取全部 UTF-16LE / ASCII 幻灯片文字。"""
    import olefile

    if not olefile.isOleFile(io.BytesIO(data)):
        return ""
    texts: list[str] = []
    seen: set[str] = set()
    with olefile.OleFileIO(io.BytesIO(data)) as ole:
        if not ole.exists("PowerPoint Document"):
            return ""
        stream = ole.openstream("PowerPoint Document").read()

    pos = 0
    n = len(stream)
    while pos + 8 <= n:
        ver_inst, rec_type, rec_len = struct.unpack_from("<HHI", stream, pos)
        pos += 8
        if rec_len > n - pos:
            break
        rec_ver = ver_inst & 0x0F
        if rec_ver == 0x0F:
            # 容器记录，继续深入内部子记录
            continue
        if rec_type == 0x0FA0:  # TextCharsAtom (UTF-16LE)
            chunk = stream[pos : pos + rec_len].decode("utf-16le", errors="ignore").replace("\r", "\n").strip()
            if chunk and chunk not in seen:
                seen.add(chunk)
                texts.append(chunk)
        elif rec_type == 0x0FA8:  # TextBytesAtom (Latin-1 / CP1252)
            chunk = stream[pos : pos + rec_len].decode("latin1", errors="ignore").replace("\r", "\n").strip()
            if chunk and chunk not in seen:
                seen.add(chunk)
                texts.append(chunk)
        pos += rec_len
    return "\n\n".join(texts).strip()


def extract_docx_xml_fallback(data: bytes) -> str:
    """当 markitdown 解析异常时，直接从 DOCX ZIP 的 word/document.xml 降级抽取段落文字。"""
    try:
        with ZipFile(io.BytesIO(data)) as zf:
            xml_bytes = zf.read("word/document.xml")
    except Exception:
        return ""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return ""
    paras: list[str] = []
    for p in root.iter():
        if p.tag.endswith("}p"):
            txt = "".join(t.text for t in p.iter() if t.tag.endswith("}t") and t.text).strip()
            if txt:
                paras.append(txt)
    return "\n".join(paras).strip()


def extract_embedded_images_from_doc(data: bytes, *, max_images: int = 8) -> list[bytes]:
    """从无纯文本的旧版 .doc 二进制流中提取内嵌扫描图片（JPEG/PNG）供 OCR 识别。"""
    imgs: list[bytes] = []
    for m in _JPEG_SIG.finditer(data):
        jpg = _normalize_image_to_jpeg(m.group(0))
        if jpg:
            imgs.append(jpg)
            if len(imgs) >= max_images:
                return imgs
    for m in _PNG_SIG.finditer(data):
        jpg = _normalize_image_to_jpeg(m.group(0))
        if jpg:
            imgs.append(jpg)
            if len(imgs) >= max_images:
                return imgs
    return imgs


def _decode_zip_member_name(info) -> str:
    """修正 Windows 打包的 GB18030 中文 ZIP 文件名乱码。"""
    raw = info.filename
    if info.flag_bits & 0x800:
        return raw
    try:
        return raw.encode("cp437").decode("gb18030")
    except Exception:
        return raw


def _ocr_pdf_bytes(
    data: bytes,
    ocr_client: DashScopeOCRClient | None,
    *,
    max_pages: int = 120,
    dpi: int = 150,
    page_workers: int = 6,
) -> tuple[str, str, int]:
    """先用 pymupdf 尝试提取内嵌文字层，缺失文字的页面渲染为 JPEG 并并发调用视觉 OCR。"""
    import pymupdf

    doc = pymupdf.open(stream=data, filetype="pdf")
    total_pages = len(doc)
    limit = min(total_pages, max_pages)

    page_texts: dict[int, str] = {}
    to_ocr: list[tuple[int, bytes]] = []
    for i in range(limit):
        pg = doc[i]
        direct = (pg.get_text("text") or "").strip()
        if len(direct) >= 25:
            page_texts[i] = direct
        elif ocr_client is not None:
            pix = pg.get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB)
            jpg = _normalize_image_to_jpeg(pix.tobytes("jpeg", jpg_quality=82))
            if jpg:
                to_ocr.append((i, jpg))
    doc.close()

    ocr_pages_done = 0
    if to_ocr and ocr_client is not None:
        if page_workers <= 1 or len(to_ocr) == 1:
            for idx, jpg in to_ocr:
                try:
                    txt = ocr_client.ocr_jpeg(jpg)
                    if txt:
                        page_texts[idx] = txt
                        ocr_pages_done += 1
                except Exception:
                    continue
        else:
            with ThreadPoolExecutor(max_workers=min(page_workers, len(to_ocr))) as pool:
                fut_map = {pool.submit(ocr_client.ocr_jpeg, jpg): idx for idx, jpg in to_ocr}
                for fut in as_completed(fut_map):
                    idx = fut_map[fut]
                    try:
                        txt = fut.result()
                        if txt:
                            page_texts[idx] = txt
                            ocr_pages_done += 1
                    except Exception:
                        continue

    parts = [f"[第 {i + 1} 页]\n{page_texts[i]}" for i in sorted(page_texts) if page_texts[i]]
    if total_pages > limit and parts:
        parts.append(f"[注：原 PDF 共 {total_pages} 页，已提取前 {limit} 页]")
    method = "pymupdf_text" if ocr_pages_done == 0 and parts else ("qwen_vl_ocr_pdf" if parts else "empty")
    return "\n\n".join(parts).strip(), method, ocr_pages_done


def _extract_single_file_bytes(
    name: str,
    data: bytes,
    ocr_client: DashScopeOCRClient | None,
    *,
    depth: int = 0,
    max_archive_ocr_pages: int = 15,
    page_workers: int = 4,
) -> tuple[str, str, int]:
    """通用单文件正文提取（用于压缩包内子文件递归提取）。"""
    ext = Path(name).suffix.lower()
    if ext in _SKIP_ARCHIVE_EXTS or not data:
        return "", "skipped", 0

    if ext in (".txt", ".csv", ".md"):
        for enc in ("utf-8-sig", "gb18030", "utf-16"):
            try:
                txt = data.decode(enc).strip()
                if txt:
                    return txt, f"plain:{ext}", 0
            except UnicodeError:
                continue
        return "", "empty", 0

    if ext == ".pdf":
        return _ocr_pdf_bytes(data, ocr_client, max_pages=max_archive_ocr_pages, page_workers=page_workers)

    if ext in (".jpg", ".jpeg", ".png", ".bmp", ".webp"):
        if ocr_client is None or len(data) < 12000:
            return "", "skipped_small_img", 0
        jpg = _normalize_image_to_jpeg(data)
        if not jpg:
            return "", "bad_img", 0
        try:
            txt = ocr_client.ocr_jpeg(jpg)
            return txt, "qwen_vl_ocr_img" if txt else "empty", 1 if txt else 0
        except Exception:
            return "", "ocr_err", 0

    if ext == ".ppt":
        txt = extract_ppt_ole_text(data)
        return txt, "ppt_ole" if txt else "empty", 0

    if ext in (".zip", ".rar") and depth < 1:
        return _extract_archive_bytes(ext.lstrip("."), data, ocr_client, depth=depth + 1, page_workers=page_workers)

    if ext in (".docx", ".doc", ".xlsx", ".xls", ".pptx", ".wps"):
        res = af.extract_attachment(ext, data)
        if res.body and res.body.strip():
            return res.body.strip(), f"office:{ext}", 0
        if ext == ".docx":
            fb = extract_docx_xml_fallback(data)
            if fb:
                return fb, "docx_xml_fallback", 0
        if ext == ".doc" and ocr_client is not None:
            imgs = extract_embedded_images_from_doc(data, max_images=4)
            ocr_parts = []
            ocr_cnt = 0
            for j in imgs:
                try:
                    t = ocr_client.ocr_jpeg(j)
                    if t:
                        ocr_parts.append(t)
                        ocr_cnt += 1
                except Exception:
                    continue
            if ocr_parts:
                return "\n\n".join(ocr_parts), "doc_embedded_ocr", ocr_cnt
    return "", "unsupported", 0


def _extract_archive_bytes(
    kind: str,
    data: bytes,
    ocr_client: DashScopeOCRClient | None,
    *,
    depth: int = 0,
    max_total_bytes: int = 256 * 1024 * 1024,
    max_files: int = 40,
    page_workers: int = 4,
) -> tuple[str, str, int]:
    """安全解压 .zip 或 .rar，递归提取包内全部办公文档/PDF/图片正文并按文件名分段合并。"""
    entries: list[tuple[str, bytes]] = []
    total_sz = 0

    if kind == "zip":
        try:
            with ZipFile(io.BytesIO(data)) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    fname = _decode_zip_member_name(info).replace("\\", "/").lstrip("/")
                    if "__MACOSX/" in fname or Path(fname).name.startswith("._"):
                        continue
                    if info.file_size <= 0 or info.file_size > 64 * 1024 * 1024:
                        continue
                    if total_sz + info.file_size > max_total_bytes:
                        break
                    try:
                        blob = zf.read(info)
                    except Exception:
                        continue
                    total_sz += len(blob)
                    entries.append((fname, blob))
                    if len(entries) >= max_files:
                        break
        except BadZipFile:
            return "", "bad_zip", 0
    elif kind == "rar":
        with tempfile.TemporaryDirectory(prefix="ccnu-rar-") as tmp:
            rar_path = Path(tmp) / "archive.rar"
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            rar_path.write_bytes(data)
            proc = subprocess.run(
                ["tar", "-xf", str(rar_path), "-C", str(out_dir)],
                capture_output=True,
                timeout=45,
                check=False,
            )
            if proc.returncode != 0 and not any(out_dir.rglob("*")):
                return "", "rar_extract_failed", 0
            for fp in sorted(out_dir.rglob("*")):
                if not fp.is_file():
                    continue
                rel = fp.relative_to(out_dir).as_posix()
                if "__MACOSX/" in rel or fp.name.startswith("._"):
                    continue
                sz = fp.stat().st_size
                if sz <= 0 or sz > 64 * 1024 * 1024 or total_sz + sz > max_total_bytes:
                    continue
                total_sz += sz
                entries.append((rel, fp.read_bytes()))
                if len(entries) >= max_files:
                    break

    sections: list[str] = []
    ocr_pages = 0
    for fname, blob in entries:
        txt, _, p_cnt = _extract_single_file_bytes(fname, blob, ocr_client, depth=depth, page_workers=page_workers)
        ocr_pages += p_cnt
        if txt and len(txt.strip()) >= 10:
            sections.append(f"[压缩包内文件：{fname}]\n{txt.strip()}")

    if not sections:
        return "", f"{kind}_no_readable_content", ocr_pages
    return "\n\n".join(sections), f"archive_{kind}_extracted", ocr_pages


def rescue_one_blob(
    kind: str,
    parse_status: str,
    data: bytes,
    ocr_client: DashScopeOCRClient | None,
    *,
    max_pdf_pages: int = 120,
    page_workers: int = 6,
) -> tuple[str, str, int]:
    """针对单份已保存在 SQLite 中的非可读原件执行补救提取，返回 (body, method, ocr_pages)。"""
    kd = (kind or "").lower().lstrip(".")
    if kd in ("zip", "rar"):
        return _extract_archive_bytes(kd, data, ocr_client, page_workers=min(4, page_workers))
    if kd == "pdf":
        return _ocr_pdf_bytes(data, ocr_client, max_pages=max_pdf_pages, page_workers=page_workers)
    if kd in ("jpg", "jpeg", "png"):
        if ocr_client is None:
            return "", "ocr_disabled", 0
        jpg = _normalize_image_to_jpeg(data)
        if not jpg:
            return "", "bad_image", 0
        txt = ocr_client.ocr_jpeg(jpg)
        return txt, "qwen_vl_ocr_img" if txt else "empty_image", 1 if txt else 0
    if kd == "ppt":
        txt = extract_ppt_ole_text(data)
        return txt, "ppt_ole" if txt else "ppt_empty", 0
    if kd == "docx":
        txt = extract_docx_xml_fallback(data)
        return txt, "docx_xml_fallback" if txt else "docx_empty", 0
    if kd == "doc":
        if ocr_client is not None:
            imgs = extract_embedded_images_from_doc(data, max_images=8)
            parts = []
            cnt = 0
            for jpg in imgs:
                try:
                    t = ocr_client.ocr_jpeg(jpg)
                    if t:
                        parts.append(t)
                        cnt += 1
                except Exception:
                    continue
            if parts:
                return "\n\n".join(parts), "doc_embedded_ocr", cnt
        return "", "doc_no_text_or_img", 0
    return "", f"unsupported:{kd}", 0


def load_rescued_cache(cache_path: Path) -> dict[str, dict]:
    """按 sha256 加载已补救附件缓存（含成功与已确认无正文条目，支持增量跳过）。"""
    by_sha: dict[str, dict] = {}
    if not cache_path.exists():
        return by_sha
    with cache_path.open(encoding="utf-8") as handle:
        for line in handle:
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except json.JSONDecodeError:
                continue
            sha = rec.get("sha256", "")
            if sha:
                by_sha[sha] = rec
    return by_sha


def run_attachment_rescue(
    database: Path,
    cache_path: Path,
    *,
    api_key: str = "",
    ocr_model: str = DEFAULT_OCR_MODEL,
    ocr_base_url: str = DEFAULT_OCR_BASE_URL,
    enable_ocr: bool = True,
    file_workers: int = 4,
    page_workers: int = 4,
    max_pdf_pages: int = 120,
    retry_failed: bool = False,
) -> dict:
    """扫描只读 SQLite 中所有原件已保存但未提正文的附件，按 sha256 去重补救并增量落盘。"""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache = load_rescued_cache(cache_path)

    ocr_client = None
    if enable_ocr and api_key:
        ocr_client = DashScopeOCRClient(api_key=api_key, model=ocr_model, api_base=ocr_base_url)

    # 只读提取待补救清单（按 sha256 去重，避免重复处理同一原件）
    pending_items: list[dict] = []
    cached_ok = 0
    cached_empty = 0
    total_target_versions = 0
    seen_sha: set[str] = set()

    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """
            SELECT v.attachment_id, v.sha256, v.kind, v.parse_status, v.title
            FROM attachment_versions v
            WHERE v.version = (SELECT MAX(v2.version) FROM attachment_versions v2 WHERE v2.attachment_id = v.attachment_id)
              AND (v.body IS NULL OR trim(v.body) = '')
              AND v.parse_status NOT IN ('可读', '部分可读')
            ORDER BY v.kind, v.sha256
            """
        ).fetchall()
        for r in rows:
            total_target_versions += 1
            sha = r["sha256"]
            if sha in seen_sha:
                continue
            seen_sha.add(sha)
            existing = cache.get(sha)
            if existing is not None:
                if existing.get("body"):
                    cached_ok += 1
                    continue
                if not retry_failed and not existing.get("error"):
                    cached_empty += 1
                    continue
            pending_items.append(dict(r))

    print(
        f"[Rescue] SQLite 非可读原件共 {total_target_versions} 条（唯一 sha256={len(seen_sha)}） | "
        f"缓存已救回 {cached_ok} | 缓存无正文 {cached_empty} | 本次待处理 {len(pending_items)}",
        flush=True,
    )

    lock = threading.Lock()
    stats_method: Counter = Counter()
    rescued_now = 0
    empty_now = 0
    errors_now = 0
    total_ocr_pages = 0
    t0 = time.perf_counter()

    def process_one(item: dict) -> dict:
        sha = item["sha256"]
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as c:
            row = c.execute("SELECT data FROM attachment_originals WHERE sha256 = ?", (sha,)).fetchone()
        if row is None or not row[0]:
            return {"sha256": sha, "kind": item["kind"], "title": item["title"], "body": "", "method": "missing_blob", "ocr_pages": 0, "error": ""}
        try:
            body, method, p_cnt = rescue_one_blob(
                item["kind"],
                item["parse_status"],
                row[0],
                ocr_client,
                max_pdf_pages=max_pdf_pages,
                page_workers=page_workers,
            )
            return {
                "sha256": sha,
                "kind": item["kind"],
                "title": item["title"],
                "body": body,
                "method": method,
                "ocr_pages": p_cnt,
                "error": "",
            }
        except Exception as exc:
            return {
                "sha256": sha,
                "kind": item["kind"],
                "title": item["title"],
                "body": "",
                "method": "error",
                "ocr_pages": 0,
                "error": str(exc)[:240],
            }

    done_cnt = 0
    if pending_items:
        with cache_path.open("a", encoding="utf-8", newline="\n") as out_f:
            with ThreadPoolExecutor(max_workers=max(1, file_workers)) as pool:
                fut_map = {pool.submit(process_one, it): it for it in pending_items}
                for fut in as_completed(fut_map):
                    rec = fut.result()
                    with lock:
                        done_cnt += 1
                        stats_method[rec["method"]] += 1
                        total_ocr_pages += rec["ocr_pages"]
                        if rec["error"]:
                            errors_now += 1
                        elif rec["body"]:
                            rescued_now += 1
                        else:
                            empty_now += 1
                        out_f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
                        out_f.flush()
                        if done_cnt % 25 == 0 or done_cnt == len(pending_items):
                            elapsed = time.perf_counter() - t0
                            print(
                                f"[Rescue] 进度 {done_cnt}/{len(pending_items)} | 成功救回 {rescued_now} | "
                                f"无文字/跳过 {empty_now} | 错误 {errors_now} | OCR页数 {total_ocr_pages} | 耗时 {elapsed:.0f}s",
                                flush=True,
                            )

    ocr_in = ocr_client.total_prompt_tokens if ocr_client else 0
    ocr_out = ocr_client.total_completion_tokens if ocr_client else 0
    ocr_cost = round(ocr_in / 1e6 * 0.36 + ocr_out / 1e6 * 0.60, 3)

    final_cache = load_rescued_cache(cache_path)
    total_readable_sha = sum(1 for r in final_cache.values() if r.get("body"))
    return {
        "total_nonreadable_versions": total_target_versions,
        "unique_sha256": len(seen_sha),
        "cached_ok_before": cached_ok,
        "processed_now": len(pending_items),
        "rescued_now": rescued_now,
        "empty_now": empty_now,
        "errors_now": errors_now,
        "total_rescued_sha256_in_cache": total_readable_sha,
        "methods": dict(stats_method.most_common()),
        "ocr_pages_now": total_ocr_pages,
        "ocr_prompt_tokens": ocr_in,
        "ocr_completion_tokens": ocr_out,
        "ocr_est_cost_rmb": ocr_cost,
        "wall_seconds": round(time.perf_counter() - t0, 1),
    }
