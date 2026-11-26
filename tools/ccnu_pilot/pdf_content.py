"""从已获准取得的 PDF 提取全文并保留父通知与原件。"""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

from .access import Access, StopHost, classify
from .parse import parse_article


def extract_pdf(data):
    """先验证文件头，再按页提取文字。试点将纯扫描件留给 OCR。"""

    if not data.startswith(b"%PDF-"):
        raise ValueError("响应不是 PDF 文件")
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ValueError("需要安装 pypdf 才能提取 PDF 文字") from exc
    reader = PdfReader(BytesIO(data))
    pages = [page.extract_text().strip() for page in reader.pages]
    if not any(pages):
        raise ValueError("PDF 没有可提取文字，需要 OCR")
    return "\n\n".join(f"[第 {index} 页]\n{text}" for index, text in enumerate(pages, 1) if text)


def _index_pdf(store, item, data):
    """先完整解析，再原子更新索引与附件状态，防止失败后覆盖已有结果。"""

    body = extract_pdf(data)
    parent, url = item["parent_url"], item["url"]
    row = store.db.execute(
        "SELECT p.html,j.source FROM pages p JOIN jobs j USING(url) WHERE p.url=?", (parent,)
    ).fetchone()
    parent_doc = parse_article(bytes(row["html"]).decode("utf-8", errors="replace"), parent)
    title = parent_doc.title if item["name"] == "页面内嵌 PDF" else item["name"]
    with store.db:
        store.db.execute("""
            INSERT OR REPLACE INTO pdf_documents(url,parent_url,title,published,body,source,sha256,original)
            VALUES(?,?,?,?,?,?,?,?)
        """, (url, parent, title, parent_doc.published, body, row["source"], sha256(data).hexdigest(), data))
        store.db.execute("DELETE FROM fulltext WHERE url=?", (url,))
        store.db.execute("INSERT INTO fulltext VALUES(?,?,?)", (url, title, body))
        store.db.execute("UPDATE attachment_links SET status=? WHERE parent_url=? AND url=?",
                         ("PDF 已入库", parent, url))
    return title, len(body)


def import_pdf(store, parent, supplied_file=None):
    """读取本地获准文件，或单独验证通知正文中明示的公开内嵌 PDF。"""

    items = [item for item in store.attachments() if item["parent_url"] == parent]
    if supplied_file:
        file = Path(supplied_file)
        candidates = [item for item in items if item["name"] == file.name or
                      (len(items) == 1 and item["name"] == "页面内嵌 PDF")]
        if len(candidates) != 1:
            raise ValueError("请使用附件清单中与父通知对应的文件名")
        return _index_pdf(store, candidates[0], file.read_bytes())

    embedded = [item for item in items if item["name"] == "页面内嵌 PDF"]
    if len(embedded) != 1:
        raise ValueError("父通知须包含一个已登记的内嵌 PDF")
    item = embedded[0]
    indexed = store.db.execute("SELECT title,length(body) FROM pdf_documents WHERE url=?",
                               (item["url"],)).fetchone()
    if indexed:
        return tuple(indexed)
    parts = urlsplit(parent)
    try:
        response = Access(store, per_host=2, total=2).fetch(item["url"], f"{parts.scheme}://{parts.netloc}")
    except StopHost as exc:
        raise ValueError(f"内嵌 PDF 暂不可访问（{exc}）") from exc
    status = classify(response)
    if status != "正常" or response.content_type != "application/pdf":
        raise ValueError(f"未取得可用 PDF（{status}，{response.content_type}）")
    return _index_pdf(store, item, response.body)
