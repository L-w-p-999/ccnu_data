"""对固定特征执行无监督聚类，生成页面归属及可人工核查的代表样本。"""

from collections import defaultdict

import numpy as np
from sklearn.cluster import MiniBatchKMeans
from sklearn.feature_extraction.text import TfidfVectorizer
from threadpoolctl import threadpool_limits

from .features import feature_text, tokens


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
