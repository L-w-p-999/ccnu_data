"""从网页提取文本特征并按主题聚类，输出页面归属及可人工核查的代表样本。"""

import re
import unicodedata
from collections import defaultdict

import numpy as np
from sklearn.cluster import MiniBatchKMeans
from sklearn.feature_extraction.text import TfidfVectorizer
from threadpoolctl import threadpool_limits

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


def _keywords(center, names, maximum=8):
    terms = []
    for index in np.argsort(-center, kind="stable"):
        if center[index] <= 0:
            break
        term = str(names[index])
        if all(term not in kept and kept not in term for kept in terms):
            terms.append(term)
            if len(terms) == maximum:
                break
    return terms


def cluster(rows, config):
    texts = {}
    assignments = []
    for index, row in enumerate(rows):
        text, reason = feature_text(row, config["body_chars"])
        assignments.append(dict(url=row["url"], topic_id="", reason=reason, distance=None, margin=None))
        if text:
            # 相同有效输入只训练一次，归属仍逐页记录。原件与业务版本的去重另行判断。
            texts.setdefault(text, []).append(index)

    vectorizer = TfidfVectorizer(analyzer=tokens, min_df=config["min_df"], max_df=config["max_df"],
                                 max_features=config["max_features"], sublinear_tf=True, dtype=np.float32)
    matrix = vectorizer.fit_transform(texts)
    usable = np.flatnonzero(np.diff(matrix.indptr))
    if usable.size < config["clusters"]:
        raise ValueError(f"有效不同文本为 {usable.size}，不足以生成 {config['clusters']} 个簇")

    with threadpool_limits(limits=1):
        model = MiniBatchKMeans(n_clusters=config["clusters"], random_state=config["seed"],
                                batch_size=config["batch_size"], n_init=config["initializations"],
                                max_iter=config["max_iterations"], max_no_improvement=config["patience"])
        distances = model.fit(matrix[usable]).transform(matrix[usable])
    labels = distances.argmin(axis=1)
    closest = np.partition(distances, 1, axis=1)[:, :2]
    groups = defaultdict(list)
    by_text = list(texts.values())
    for index, members in enumerate(by_text):
        for member in members:
            assignments[member]["reason"] = "outside_vocabulary"
    for position, index in enumerate(usable):
        label = int(labels[position])
        distance = float(closest[position, 0])
        margin = float(closest[position, 1] - closest[position, 0])
        groups[label].extend((member, distance, margin) for member in by_text[index])

    # 用排序后的代表 URL 编号，消除模型内部簇标签任意排列造成的差异。
    ranked = {label: sorted(members, key=lambda item: (item[1], rows[item[0]]["url"]))
              for label, members in groups.items()}
    topics = []
    names = vectorizer.get_feature_names_out()
    for topic_index, label in enumerate(sorted(ranked, key=lambda key: rows[ranked[key][0][0]]["url"]), 1):
        topic_id = f"T{topic_index:03d}"
        members = ranked[label]
        for member, distance, margin in members:
            assignments[member].update(topic_id=topic_id, reason="clustered",
                                       distance=round(distance, 6), margin=round(margin, 6))

        # 最接近簇中心的不同题名便于看主题，低分差样本可用于检查主题边界。
        examples = {}
        for member, _, _ in members:
            row = rows[member]
            examples.setdefault(row["title"], dict(url=row["url"], title=row["title"]))
            if len(examples) >= 4:
                break
        boundary = min(members, key=lambda item: (item[2], rows[item[0]]["url"]))[0]
        topics.append(dict(topic_id=topic_id, count=len(members), keywords=_keywords(model.cluster_centers_[label], names),
                           representatives=list(examples.values()),
                           boundary=dict(url=rows[boundary]["url"], title=rows[boundary]["title"])))
    return assignments, topics, len(usable)
