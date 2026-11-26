"""把网页标题和正文转换为可读、可回放的文本特征。"""

import re
import unicodedata


_LINK = re.compile(r"https?://\S+", re.IGNORECASE)
_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", re.IGNORECASE)
_IDENTIFIER = re.compile(r"\d{4,}[xX]?")
_WORD = re.compile(r"[\u3400-\u9fff]+|[a-z]{2,}[a-z0-9]*")
_CONTROL = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_SPACE = re.compile(r"\s+")
_PAGE_METADATA = re.compile(r"^(?:上一篇|下一篇|上一条|下一条|发布时间|点击次数|浏览次数|打印本页|关闭窗口)\s*[：:]?")


def _plain(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    text = _CONTROL.sub("", text)
    return _SPACE.sub(" ", text).strip()


def feature_text(row, body_limit):
    """用标题与正文头尾聚类，跳转页和只有控件的页面保留为未分簇。"""
    body = unicodedata.normalize("NFKC", row["body"]).strip()
    if _LINK.fullmatch(body):
        return "", "link_only"

    title = _plain(row["title"])
    source = _plain(row["source"])
    # 只剥离可以和来源字段精确对应的标题尾缀，避免误删含连字符的实际标题。
    if source and title.endswith("-" + source):
        title = title.removesuffix("-" + source).strip()
    lines = (_plain(line) for line in body.splitlines())
    lines = [line for line in lines if line and line != title
             and not (len(line) < 120 and _PAGE_METADATA.match(line))]
    text = " ".join(lines)
    if not _WORD.search(text):
        return "", "no_body_terms"
    if len(text) > body_limit:
        # 末段常出现办理方式或落款，兼顾它并限定特征的字数。
        tail = body_limit // 4
        text = text[:body_limit - tail] + " " + text[-tail:]
    return f"{title} {title} {text}", ""


def tokens(text):
    """中文使用连续字片段，英文保留词形。屏蔽网址、邮箱和长数字。"""
    text = _IDENTIFIER.sub(" ", _EMAIL.sub(" ", _LINK.sub(" ", text)))
    for word in _WORD.findall(text):
        if word[0].isascii():
            yield word
        else:
            for size in (2, 3, 4):
                for start in range(len(word) - size + 1):
                    yield word[start:start + size]
