"""导出可审计的页面归属、主题词和主题样本。"""

import csv
from collections import Counter

from .snapshot import write_json


def _md(text):
    return " ".join(text.split()).replace("&", "&amp;").replace("<", "&lt;").replace("|", "&#124;")


def write_outputs(stage, assignments, topics):
    with (stage / "assignments.csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=("url", "topic_id", "reason", "distance", "margin"))
        writer.writeheader()
        writer.writerows(assignments)
    topics = sorted(topics, key=lambda item: (-item["count"], item["topic_id"]))
    write_json(stage / "topics.json", topics)

    counts = Counter(row["reason"] for row in assignments)
    lines = [
        "# 华师网页无监督主题聚类",
        "",
        f"共 {len(assignments):,} 篇网页，{counts['clustered']:,} 篇归入 {len(topics)} 个主题簇。",
        f"未分簇网页中，纯链接 {counts['link_only']:,} 篇、无正文词项 {counts['no_body_terms']:,} 篇、"
        f"词项低于词表覆盖范围 {counts['outside_vocabulary']:,} 篇。",
        "",
        "主题词来自簇中心的文字特征。每簇展示最接近中心的不同题名，JSON 另保留一条边界样本。"
        "查明簇内容是否能回答校园问题后，再决定打标优先级。",
        "",
        "| 簇 | 网页数 | 高频区分词 | 代表题名 |",
        "| --- | ---: | --- | --- |",
    ]
    for topic in topics:
        examples = [f"[{_md(sample['title'])[:96].replace('[', '&#91;').replace(']', '&#93;')}](<{sample['url']}>)"
                    for sample in topic["representatives"]]
        lines.append(f"| {topic['topic_id']} | {topic['count']:,} | {'、'.join(topic['keywords'])} | "
                     f"{'<br>'.join(examples[:3])} |")
    (stage / "topics.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
