"""M1 语义边界切块与上下文头注入（支持网页条款、PDF 页码、Excel 工作表与 Markdown 表格）。"""

from __future__ import annotations

import re
from typing import Iterator

from ccnu_app.processing.classifier import DOC_TYPE_ZH

_SECTION_HEADING = re.compile(
    r"^(?:"
    r"#{1,4}\s+\S|"
    r"第[一二三四五六七八九十百零\d]+[章节编部分]\s*|"
    r"[一二三四五六七八九十]+、\S|"
    r"（[一二三四五六七八九十]+）\S|"
    r"\*\*(?:第[一二三四五六七八九十百\d]+[章节条]|[一二三四五六七八九十]+、)[^*]{1,40}\*\*|"
    r"\[工作表\s+[^\]]+\]|"
    r"\[第\s*\d+\s*页\]"
    r")"
)
_ARTICLE_START = re.compile(r"^第[一二三四五六七八九十百零\d]+条(?:\s|$)")
_SENTENCE_SPLIT = re.compile(r"(?<=[。！？；\n])")


def _clean_heading_label(line: str) -> str:
    label = re.sub(r"^[#*\s]+|[*\s]+$", "", line).strip()
    return label[:60]


def _split_long_block(text: str, base_offset: int, max_chars: int, overlap: int) -> list[tuple[str, int, int]]:
    """仅当单个自然段落超过 max_chars 时，按句子边界切分并保留少量重叠。"""
    if len(text) <= max_chars:
        return [(text, base_offset, base_offset + len(text))]
    # 对 Markdown 表格行，按行切分且在后续块复现表头（前两行），同时兜底硬切超长单行
    lines = text.splitlines()
    if len(lines) >= 4 and sum(1 for l in lines[:4] if l.strip().startswith("|")) >= 2:
        header_lines = lines[:2] if "---" in lines[1] else lines[:1]
        header_str = "\n".join(header_lines)
        if len(header_str) <= max_chars // 2:
            out: list[tuple[str, int, int]] = []
            cur = list(header_lines)
            cur_len = len(header_str)
            chunk_start = base_offset
            pos = base_offset + len(header_str) + 1
            for line in lines[len(header_lines):]:
                if len(header_str) + 1 + len(line) > max_chars:
                    if len(cur) > len(header_lines) or not out:
                        out.append(("\n".join(cur), chunk_start, min(base_offset + len(text), pos)))
                        cur = list(header_lines)
                        cur_len = len(header_str)
                    step = max_chars - overlap
                    for s_pos in range(0, max(1, len(line) - overlap), step):
                        piece = line[s_pos : s_pos + max_chars].strip()
                        if piece:
                            out.append((piece, pos + s_pos, min(base_offset + len(text), pos + s_pos + len(piece))))
                    pos += len(line) + 1
                    chunk_start = pos
                    continue
                add_len = len(line) + 1
                if cur_len + add_len > max_chars and len(cur) > len(header_lines):
                    chunk_text = "\n".join(cur)
                    out.append((chunk_text, chunk_start, min(base_offset + len(text), pos)))
                    cur = list(header_lines) + [line]
                    cur_len = len(header_str) + add_len
                    chunk_start = max(base_offset, pos - 1)
                else:
                    cur.append(line)
                    cur_len += add_len
                pos += add_len
            if len(cur) > len(header_lines) or not out:
                out.append(("\n".join(cur), chunk_start, base_offset + len(text)))
            return out

    sentences = [s for s in _SENTENCE_SPLIT.split(text) if s]
    out = []
    cur_parts: list[str] = []
    cur_len = 0
    cursor = 0
    chunk_start = 0

    for sent in sentences:
        if len(sent) > max_chars:
            if cur_parts:
                body = "".join(cur_parts).strip()
                if body:
                    out.append((body, base_offset + chunk_start, base_offset + cursor))
                cur_parts = []
                cur_len = 0
            # 硬切超长无标点串（如密集数据表或长英文串）
            step = max_chars - overlap
            # 上一片已覆盖句尾时不再额外生成只含重叠部分的碎片。
            for s_pos in range(0, len(sent) - overlap, step):
                piece = sent[s_pos : s_pos + max_chars].strip()
                if piece:
                    out.append((piece, base_offset + cursor + s_pos, base_offset + cursor + min(len(sent), s_pos + max_chars)))
            cursor += len(sent)
            chunk_start = cursor
            continue

        if cur_len + len(sent) > max_chars and cur_parts:
            body = "".join(cur_parts).strip()
            if body:
                out.append((body, base_offset + chunk_start, base_offset + cursor))
            # 保留最后一句作为重叠上下文（不超过 overlap）
            tail = cur_parts[-1] if len(cur_parts[-1]) <= overlap else ""
            if tail and len(tail) + len(sent) <= max_chars:
                cur_parts = [tail, sent]
                cur_len = len(tail) + len(sent)
                chunk_start = max(0, cursor - len(tail))
            else:
                cur_parts = [sent]
                cur_len = len(sent)
                chunk_start = cursor
        else:
            if not cur_parts:
                chunk_start = cursor
            cur_parts.append(sent)
            cur_len += len(sent)
        cursor += len(sent)

    if cur_parts:
        body = "".join(cur_parts).strip()
        if body:
            out.append((body, base_offset + chunk_start, base_offset + cursor))
    return out


def build_contextual_header(doc: dict, section_heading: str = "") -> str:
    """生成注入每个 chunk 顶部的精炼上下文头，防止长文切块丢失来源/日期/标题。"""
    dt_zh = DOC_TYPE_ZH.get(doc["doc_type"], "文档")
    pub = doc["published_date"] or "未知日期"
    title = doc.get("title_normalized") or doc["title_clean"] or doc["title_raw"]
    parts = [f"来源：{doc['source']}", f"类型：{dt_zh}", f"日期：{pub}", f"标题：{title}"]
    if doc["doc_type"] == "attachment" and doc.get("parent_title"):
        parts.append(f"所属通知：{doc['parent_title']}")
    if section_heading:
        parts.append(f"章节：{section_heading}")
    return "[" + " | ".join(parts) + "]"


def chunk_document(
    doc: dict,
    *,
    target_chars: int = 550,
    max_chars: int = 750,
    overlap_chars: int = 80,
    hard_limit: int | None = None,
) -> Iterator[dict]:
    """将单篇文档按结构边界切成带上下文头的 chunks，保留精确字符偏移与路由字段。"""
    # 正常切块长度允许短尾合并。硬上限同时约束表格、尾块和语义加工后的二次切块。
    if hard_limit is None:
        hard_limit = max_chars + 120
    if not 0 <= overlap_chars < max_chars or max_chars > hard_limit:
        raise ValueError("切块长度或重叠范围不合法")
    # 溯源父页只参与关系跳转，即使将来有提示正文也不会被切块索引。
    if not doc.get("retrieval_enabled", True):
        return
    body = doc.get("body_clean") or ""
    if not body.strip():
        return

    # 切出带精确起止偏移的非空自然块（按空行，若整篇单换行则按行聚合）
    blocks: list[tuple[str, int, int, bool, str]] = []  # (text, start, end, is_heading, heading_label)
    pos = 0
    lines = body.splitlines(keepends=True)
    cur_buf: list[str] = []
    cur_start = 0

    def flush_buf(end_pos: int) -> None:
        if not cur_buf:
            return
        raw_blk = "".join(cur_buf)
        stripped = raw_blk.strip()
        if stripped:
            lead_trim = len(raw_blk) - len(raw_blk.lstrip())
            trail_trim = len(raw_blk) - len(raw_blk.rstrip())
            blocks.append((stripped, cur_start + lead_trim, end_pos - trail_trim, False, ""))
        cur_buf.clear()

    for line in lines:
        s = line.strip()
        if not s:
            flush_buf(pos)
            pos += len(line)
            continue
        is_table_line = s.startswith("|")
        is_heading = (
            (not is_table_line)
            and len(s) <= 45
            and not s.endswith(("。", "，", ",", "；", ";"))
            and bool(_SECTION_HEADING.match(s))
        )
        is_article = (not is_table_line) and bool(_ARTICLE_START.match(s))
        if is_heading:
            flush_buf(pos)
            lead_trim = len(line) - len(line.lstrip())
            trail_trim = len(line) - len(line.rstrip())
            blocks.append((s, pos + lead_trim, pos + len(line) - trail_trim, True, _clean_heading_label(s)))
            pos += len(line)
            continue
        if is_article and cur_buf:
            flush_buf(pos)
        if not cur_buf:
            cur_start = pos
        cur_buf.append(line)
        # 普通非表格行若已形成完整段落且非表格延续，按段落边界拆开，便于精准合并
        if not is_table_line and s.endswith(("。", "！", "？", "；", "：", ":")):
            flush_buf(pos + len(line))
        pos += len(line)
    flush_buf(pos)

    # 打包成 target_chars ~ max_chars 的语义块，遇到新章节标题时若当前块已有足够内容则切分
    current_section = ""
    chunk_items: list[tuple[str, int, int, str]] = []  # (text, start, end, section)
    acc_texts: list[str] = []
    acc_start = 0
    acc_end = 0
    acc_len = 0
    acc_section = ""

    def emit_acc() -> None:
        nonlocal acc_len
        if acc_texts:
            chunk_items.append(("\n".join(acc_texts), acc_start, acc_end, acc_section))
            acc_texts.clear()
            acc_len = 0

    for blk_text, blk_start, blk_end, is_heading, heading_label in blocks:
        if is_heading and len(blk_text) <= max_chars:
            if acc_len >= 160 or acc_len + len(blk_text) + 1 > max_chars:
                emit_acc()
            current_section = heading_label
            if not acc_texts:
                acc_start = blk_start
                acc_section = current_section
            acc_texts.append(blk_text)
            acc_end = blk_end
            acc_len += len(blk_text) + 1
            continue

        if len(blk_text) > max_chars:
            if acc_len >= 120:
                emit_acc()
            pieces = _split_long_block(blk_text, blk_start, max_chars, overlap_chars)
            for p_text, p_start, p_end in pieces:
                if acc_texts and acc_len + len(p_text) + 1 <= max_chars:
                    acc_texts.append(p_text)
                    acc_end = p_end
                    acc_len += len(p_text) + 1
                else:
                    emit_acc()
                    acc_texts.append(p_text)
                    acc_start = p_start
                    acc_end = p_end
                    acc_len = len(p_text)
                    acc_section = current_section
                    if acc_len >= target_chars:
                        emit_acc()
            continue

        if acc_texts and (acc_len + len(blk_text) + 1 > max_chars or (acc_len >= target_chars and _ARTICLE_START.match(blk_text))):
            emit_acc()

        if not acc_texts:
            acc_start = blk_start
            acc_section = current_section
        acc_texts.append(blk_text)
        acc_end = blk_end
        acc_len += len(blk_text) + 1

    emit_acc()

    # 若最后一块极短（<80字）且与前一块合并后不超 max_chars + 120，则并入前一块减少碎块
    if len(chunk_items) >= 2 and len(chunk_items[-1][0]) < 80:
        prev_t, prev_s, _, prev_sec = chunk_items[-2]
        last_t, _, last_e, _ = chunk_items[-1]
        if len(prev_t) + len(last_t) + 1 <= min(max_chars + 120, hard_limit):
            chunk_items[-2] = (prev_t + "\n" + last_t, prev_s, last_e, prev_sec)
            chunk_items.pop()

    total_chunks = len(chunk_items)
    for idx, (c_text, c_start, c_end, c_section) in enumerate(chunk_items):
        header = build_contextual_header(doc, c_section)
        yield {
            "chunk_id": f"{doc['doc_id']}#C{idx:03d}",
            "doc_id": doc["doc_id"],
            "chunk_index": idx,
            "chunk_total": total_chunks,
            "url": doc["url"],
            "parent_doc_id": doc.get("parent_doc_id", ""),
            "host": doc["host"],
            "source": doc["source"],
            "title_normalized": doc.get("title_normalized") or doc["title_clean"],
            "section_heading": c_section,
            "knowledge_pool": doc["knowledge_pool"],
            "doc_type": doc["doc_type"],
            "authority_tier": doc["authority_tier"],
            "published_date": doc["published_date"],
            "temporal_type": doc["temporal_type"],
            "is_latest_in_series": doc["is_latest_in_series"],
            "visibility": doc["visibility"],
            "char_start": c_start,
            "char_end": c_end,
            "text": c_text,
            "embed_text": f"{header}\n{c_text}",
        }
