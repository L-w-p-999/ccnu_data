"""核对附件文件格式，并提取可定位的正文。"""

from dataclasses import dataclass
from datetime import datetime
import email
from html.parser import HTMLParser
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
from subprocess import SubprocessError, run
from urllib.parse import unquote, urlsplit
from zipfile import BadZipFile, ZipFile

MAX_ATTACHMENT_BYTES = 32 * 1024 * 1024
MAX_DOCUMENT_BYTES = 128 * 1024 * 1024
_COMPOUND_HEADER = bytes.fromhex("D0 CF 11 E0 A1 B1 1A E1")
_RTF_HEADER = b"{\\rtf"
_PNG_HEADER = b"\x89PNG\r\n\x1a\n"
_JPEG_HEADER = b"\xff\xd8\xff"
_OPEN_XML = {".docx": "word/document.xml", ".xlsx": "xl/workbook.xml", ".pptx": "ppt/presentation.xml"}
_ARCHIVES = {".zip", ".rar"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}
DOCUMENT_EXTENSIONS = set(_OPEN_XML) | {".pdf", ".doc", ".wps", ".xls", ".ppt"}
_FORMAT_FAMILIES = (
    {".doc", ".docx", ".wps"},
    {".xls", ".xlsx"},
    {".ppt", ".pptx"},
    {".jpg", ".jpeg"},
)
SUPPORTED_EXTENSIONS = DOCUMENT_EXTENSIONS | IMAGE_EXTENSIONS | _ARCHIVES
_NON_DOC_HINT = re.compile(r"\.(?:zip|rar|7z|wav|mp3|mp4|m4v|wmv|avi|mov|exe|msi|apk)(?:$|\s|（|\()", re.I)
_TRAILING_DOWNLOAD_NOTE = re.compile(r"[\s（(]*(?:\d*\s*次下载|点击下载)[\s）)]*$")


def file_extension(name):
    cleaned = _TRAILING_DOWNLOAD_NOTE.sub("", str(name or "").strip())
    return PurePosixPath(cleaned).suffix.lower()


def max_bytes_for_extension(extension):
    """文档类附件上限放宽至 128 MiB，压缩包与图片仍保持 32 MiB 预算。"""

    return MAX_DOCUMENT_BYTES if extension in DOCUMENT_EXTENSIONS else MAX_ATTACHMENT_BYTES


def infer_item_extension(name, url=""):
    """优先从附件名称提取真实后缀，次选 URL 静态路径后缀。"""

    ext = file_extension(name)
    if ext in SUPPORTED_EXTENSIONS:
        return ext
    if url:
        path_name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        url_ext = file_extension(path_name)
        if url_ext in SUPPORTED_EXTENSIONS:
            return url_ext
    return ext


def looks_like_document_item(name, url=""):
    """判断附件是否属于可放宽至 128 MiB 的文档类条目，排除音视频和客户端安装包。"""

    ext = infer_item_extension(name, url)
    if ext in DOCUMENT_EXTENSIONS:
        return True
    if ext in IMAGE_EXTENSIONS or ext in _ARCHIVES:
        return False
    combined = f"{name or ''} {unquote(urlsplit(url).path) if url else ''}"
    return not _NON_DOC_HINT.search(combined)


@dataclass(frozen=True)
class Extracted:
    body: str | None
    status: str
    detail: str | None = None


def _is_pdf(data):
    head = data[:1024]
    idx = head.find(b"%PDF-")
    if idx < 0:
        return False
    prefix = head[:idx].lstrip(b"\xef\xbb\xbf \t\r\n\x00")
    return not prefix


def _is_rtf(data):
    return data[:64].lstrip(b"\xef\xbb\xbf \t\r\n").startswith(_RTF_HEADER)


def _is_mhtml_doc(data):
    head = data[:2048].lstrip(b"\xef\xbb\xbf \t\r\n").decode("latin1", errors="ignore")
    return bool(
        re.search(r"^mime-version\s*:", head, re.I | re.M)
        and re.search(r"^content-type\s*:\s*multipart/related\b", head, re.I | re.M)
    )


def _match_open_xml(data):
    if not data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return None
    try:
        with ZipFile(BytesIO(data)) as container:
            members = container.infolist()
            if sum(item.file_size for item in members) > 256 * 1024 * 1024:
                raise ValueError("Office 容器解压后超过 256 MiB")
            names = set(container.namelist())
            for ext, marker in _OPEN_XML.items():
                if marker in names:
                    return ext
    except BadZipFile:
        return None
    return ".zip"


def _match_compound(data):
    if not data.startswith(_COMPOUND_HEADER):
        return None
    from olefile import OleFileIO

    try:
        with OleFileIO(BytesIO(data)) as container:
            for ext, streams in (
                (".doc", ("WordDocument",)),
                (".xls", ("Workbook", "Book")),
                (".ppt", ("PowerPoint Document",)),
                (".wps", ("WpsCustomData", "Contents")),
            ):
                if any(container.exists(stream) for stream in streams):
                    return ext
    except (OSError, ValueError):
        return None
    return None


def detect_supported_extension(data):
    """根据文件魔数识别支持的文档与图片格式，HTML 或验证码页返回 None。"""

    if not data:
        return None
    if _is_pdf(data):
        return ".pdf"
    if _is_rtf(data) or _is_mhtml_doc(data):
        return ".doc"
    if data.startswith(_PNG_HEADER):
        return ".png"
    if data.startswith(_JPEG_HEADER):
        return ".jpg"
    if data.startswith((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00")):
        return ".rar"
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return _match_open_xml(data)
    if data.startswith(_COMPOUND_HEADER):
        return _match_compound(data)
    return None


def _same_format_family(first, second):
    return any(first in family and second in family for family in _FORMAT_FAMILIES)


def validate_file(name, data, *, fallback_name=None):
    """先判断类型再存原件，避免把 200 状态的验证码 HTML 当成 Office 文件。"""

    if not data:
        raise ValueError("官网返回空文件")
    if len(data) > MAX_DOCUMENT_BYTES:
        raise ValueError("文件大小超过 128 MiB")
    extension = file_extension(name)
    fallback = file_extension(fallback_name) if fallback_name else ""
    detected = detect_supported_extension(data)
    if extension not in SUPPORTED_EXTENSIONS:
        if fallback in SUPPORTED_EXTENSIONS:
            extension = fallback
        else:
            raise ValueError(f"暂不支持的文件类型 {extension or '未知'}")
    matched = None
    if detected == extension:
        matched = detected
    elif detected and (
        _same_format_family(extension, detected)
        or (fallback and (fallback == detected or _same_format_family(fallback, detected)))
    ):
        matched = detected
    if not matched:
        raise ValueError(f"文件类型与附件名不符（需要 {extension}）")
    limit = max_bytes_for_extension(matched)
    if len(data) > limit:
        raise ValueError(f"文件大小超过 {limit // (1024 * 1024)} MiB")
    return matched


def _extract_rtf_text(data):
    """提取以 .doc 扩展名保存的 RTF 文档正文，支持中文 ANSI 编码与 Unicode 转义。"""

    raw = data.decode("latin1", errors="ignore")
    cp_match = re.search(r"\\ansicpg(\d+)", raw[:2048])
    encoding = f"cp{cp_match.group(1)}" if cp_match else "gb18030"
    if encoding.lower() == "cp936":
        encoding = "gb18030"
    skip_destinations = {
        "fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "themedata",
        "colorschememapping", "datastore", "latentstyles", "listtable", "listoverridetable",
        "revtbl", "rsidtbl", "generator", "xmlnstbl", "mmathPr", "fldinst",
    }
    tokens = re.compile(
        r"\\([a-z]{1,32})(-?\d+)?[ ]?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|([\r\n]+)|([^\\{}\r\n]+)"
    )
    stack = []
    ignorable = False
    uc_skip = 1
    skip_chars = 0
    out = []
    hex_buf = bytearray()

    def flush_hex():
        if hex_buf:
            try:
                out.append(hex_buf.decode(encoding, errors="replace"))
            except LookupError:
                out.append(hex_buf.decode("gb18030", errors="replace"))
            hex_buf.clear()

    for match in tokens.finditer(raw):
        word, arg, hex_byte, escaped, brace, newline, text = match.groups()
        if brace == "{":
            flush_hex()
            stack.append((uc_skip, ignorable))
        elif brace == "}":
            flush_hex()
            if stack:
                uc_skip, ignorable = stack.pop()
        elif escaped:
            if ignorable:
                continue
            if escaped == "*":
                flush_hex()
                ignorable = True
            elif escaped == "~":
                flush_hex()
                out.append(" ")
            elif escaped in {"\\", "{", "}"}:
                flush_hex()
                if skip_chars:
                    skip_chars -= 1
                else:
                    out.append(escaped)
            elif escaped in {"\r", "\n"}:
                flush_hex()
                out.append("\n")
        elif hex_byte:
            if ignorable:
                continue
            if skip_chars:
                skip_chars -= 1
                continue
            hex_buf.append(int(hex_byte, 16))
        elif word:
            flush_hex()
            if word in skip_destinations:
                ignorable = True
            elif ignorable:
                continue
            elif word == "uc" and arg is not None:
                uc_skip = max(0, int(arg))
            elif word == "u" and arg is not None:
                code = int(arg)
                if code < 0:
                    code += 65536
                if 0 <= code <= 0x10FFFF and not (0xD800 <= code <= 0xDFFF):
                    out.append(chr(code))
                skip_chars = uc_skip
            elif word in {"par", "line", "row"}:
                out.append("\n")
            elif word == "tab":
                out.append("\t")
            elif word == "cell":
                out.append(" | ")
        elif text and not ignorable:
            flush_hex()
            if skip_chars:
                if len(text) <= skip_chars:
                    skip_chars -= len(text)
                    continue
                text = text[skip_chars:]
                skip_chars = 0
            out.append(text)
    flush_hex()
    lines = [line.strip(" |\t") for line in "".join(out).splitlines()]
    return "\n".join(line for line in lines if line)


def _location_rows(name, rows, merged):
    # 每个非空值保留 Excel 坐标。合并区域单列出来，跨行或跨列的表头可回查原表。
    from openpyxl.utils import get_column_letter

    header = [f"[工作表 {name}]"]
    if merged:
        header.append("合并单元格 " + "、".join(merged))
    for row_number, row in enumerate(rows, 1):
        values = []
        for index, value in enumerate(row, 1):
            if value is not None and str(value).strip():
                text = value.isoformat() if isinstance(value, datetime) else str(value)
                values.append(f"{get_column_letter(index)}{row_number} {text}")
        if values:
            header.append(" | ".join(values))
    return "\n".join(header), len(header) > (2 if merged else 1)


def _workbook_text(extension, data):
    if extension == ".xlsx":
        from openpyxl import load_workbook

        book = load_workbook(BytesIO(data), data_only=True, keep_links=False)
        try:
            return [_location_rows(sheet.title, sheet.values, [str(r) for r in sheet.merged_cells.ranges])
                    for sheet in book.worksheets]
        finally:
            book.close()
    import xlrd
    from openpyxl.utils.cell import get_column_letter

    book = xlrd.open_workbook(file_contents=data, formatting_info=True)
    try:
        sheets = []
        for sheet in book.sheets():
            merges = [f"{get_column_letter(c1+1)}{r1+1}:{get_column_letter(c2)}{r2}"
                      for r1, r2, c1, c2 in sheet.merged_cells]
            rows = (
                [xlrd.xldate_as_datetime(cell.value, book.datemode)
                 if cell.ctype == xlrd.XL_CELL_DATE else cell.value for cell in sheet.row(index)]
                for index in range(sheet.nrows)
            )
            sheets.append(_location_rows(sheet.name, rows, merges))
        return sheets
    finally:
        book.release_resources()


class _HtmlTextExtractor(HTMLParser):
    """从 Word 另存为 MHTML (.doc) 的 HTML 主体提取段落和表格文本。"""

    _SKIP = {"style", "script", "title", "head", "xml", "o:p"}
    _BLOCK = {"p", "div", "br", "li", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        name = tag.lower()
        if name in {"style", "script", "head", "title", "xml"}:
            self.skip_depth += 1
        elif not self.skip_depth and name in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        name = tag.lower()
        if name in {"style", "script", "head", "title", "xml"} and self.skip_depth:
            self.skip_depth -= 1
        elif not self.skip_depth:
            if name in {"td", "th"}:
                self.parts.append(" | ")
            elif name in self._BLOCK:
                self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip_depth:
            self.parts.append(re.sub(r"\s+", " ", data))


def _extract_mhtml_text(data):
    """提取 Word/WPS 导出为单个网页档案 (MHTML) 但以 .doc 命名的文档正文。"""

    message = email.message_from_bytes(data)
    chunks = []
    for part in message.walk():
        if part.get_content_type() != "text/html":
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        charset = part.get_content_charset()
        if not charset:
            m = re.search(rb"charset\s*=\s*['\"]?([a-zA-Z0-9_-]+)", payload[:2048], re.I)
            charset = m.group(1).decode("ascii", errors="ignore") if m else None
        text = None
        for encoding in dict.fromkeys((charset, "utf-8-sig", "gb18030")):
            if encoding:
                try:
                    text = payload.decode(encoding)
                    break
                except (UnicodeError, LookupError):
                    continue
        if text is None:
            text = payload.decode("utf-8", errors="replace")
        # 清除 Word 条件注释块（如 <!--[if gte mso 9]>...<![endif]-->）。
        text = re.sub(r"<!--\[if\b[\s\S]*?<!\[endif\]-->", " ", text, flags=re.I)
        parser = _HtmlTextExtractor()
        parser.feed(text)
        parser.close()
        lines = [line.strip(" |\t\u00a0") for line in "".join(parser.parts).splitlines()]
        cleaned = "\n".join(line for line in lines if line)
        if cleaned:
            chunks.append(cleaned)
    return "\n\n".join(chunks)


def is_legacy_binary_doc(extension, data):
    """判断是否为需交由 Node word-extractor 解析的旧版二进制 Word 97–2003 文档。"""

    return extension == ".doc" and not _is_rtf(data) and not _is_mhtml_doc(data)


def extract_legacy_word_batch(entries):
    """单次启动 Node 进程批量提取多份旧版 .doc 正文，失败时返回空字典由单文件逻辑兜底。"""

    if not entries:
        return {}
    reader = Path(__file__).with_name("extract_legacy_word.cjs")
    payload = json.dumps([{"key": key, "path": str(path)} for key, path in entries], ensure_ascii=False)
    try:
        result = run(
            ["node", str(reader), "--batch"],
            input=payload.encode("utf-8"),
            capture_output=True,
            timeout=max(30, len(entries) * 10),
            check=False,
        )
    except (OSError, SubprocessError):
        return {}
    if result.returncode or not result.stdout:
        return {}
    try:
        parsed = json.loads(result.stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    outcomes = {}
    for key, _ in entries:
        item = parsed.get(key)
        if not isinstance(item, dict):
            continue
        if item.get("ok"):
            body = str(item.get("text") or "").strip()
            outcomes[key] = Extracted(body, "可读") if body else Extracted(None, "待复核", "文件未提取到可索引正文")
        else:
            outcomes[key] = Extracted(None, "待转换", str(item.get("error") or "旧版 Word 解析失败")[:300])
    return outcomes


def extract_attachment(extension, data):
    """保留空白或失败的解析状态，原件由调用方独立入库。"""

    try:
        if extension in IMAGE_EXTENSIONS:
            return Extracted(None, "待 OCR", "图片附件已保留原件，待 OCR 识别")
        if extension in _ARCHIVES or extension == ".ppt":
            return Extracted(None, "待解析", "该格式已保留原件，暂未提取正文")
        if extension == ".wps":
            return Extracted(None, "待转换", "WPS 专用格式已保留原件，暂未提取正文")
        if extension == ".doc":
            if _is_rtf(data):
                body = _extract_rtf_text(data)
            elif _is_mhtml_doc(data):
                body = _extract_mhtml_text(data)
            else:
                try:
                    reader = Path(__file__).with_name("extract_legacy_word.cjs")
                    result = run(["node", str(reader)], input=data, capture_output=True, timeout=20, check=False)
                except (OSError, SubprocessError) as exc:
                    return Extracted(None, "待转换", f"旧版 Word 解析程序无法运行。{exc}"[:300])
                if result.returncode:
                    return Extracted(None, "待转换", result.stderr.decode("utf-8", errors="replace")[:300])
                body = result.stdout.decode("utf-8").strip()
        elif extension == ".pdf":
            from pypdf import PdfReader

            pages = [page.extract_text().strip() for page in PdfReader(BytesIO(data)).pages]
            if not any(pages):
                return Extracted(None, "待 OCR", "PDF 未提取到文字")
            body = "\n\n".join(f"[第 {number} 页]\n{text}" for number, text in enumerate(pages, 1) if text)
            missing = [str(i) for i, text in enumerate(pages, 1) if not text]
            if missing:
                return Extracted(body, "部分可读", "未提取到文字的页 " + "、".join(missing))
        elif extension in {".xlsx", ".xls"}:
            sheets = _workbook_text(extension, data)
            body = "\n\n".join(text for text, _ in sheets) if any(valid for _, valid in sheets) else ""
        else:
            from markitdown import MarkItDown

            body = MarkItDown(enable_plugins=False).convert_stream(BytesIO(data), file_extension=extension).text_content
        if body and body.strip():
            return Extracted(body, "可读")
        return Extracted(None, "待复核", "文件未提取到可索引正文")
    except Exception as exc:
        # 解析器分别使用第三方格式库。这里把错误写进版本记录，保留原件供后续复跑。
        return Extracted(None, "解析失败", f"{type(exc).__name__}: {str(exc)[:300]}")
