"""按实际校园问题判定网页是否有足够证据进入标注候选。"""

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlsplit


_TITLE_EXCLUDED = re.compile(
    r"名单|结果公示|录用公示|处分决定|送达公告|座谈会|顺利召开|圆满举行|工作会议|桂子问政|工作简报|宣传片|招聘|校外调研"
)
_LEAD_CONTEXT = 65
_MAX_EVIDENCE = 260


@dataclass(frozen=True)
class Question:
    key: str
    text: str
    title: re.Pattern
    preferred_hosts: tuple[str, ...]
    checks: dict[str, re.Pattern]

    @classmethod
    def load(cls, value):
        # 每个问题声明必需证据。所有规则使用统一匹配器，新增事项只需添加配置。
        if not value["required"]:
            raise ValueError(f"问题缺少证据条件：{value['id']}")
        return cls(value["id"], value["question"], re.compile(value["title"]),
                   tuple(value["original_hosts"]), {key: re.compile(pattern) for key, pattern in value["required"].items()})


def _evidence(body, role, match):
    """保留准确的原始正文字符偏移，尽量带上所在句子的前后文。"""
    left_break = max(body.rfind("\n", 0, match.start()), body.rfind("。", 0, match.start()))
    start = max(left_break + 1, match.start() - _LEAD_CONTEXT)
    boundaries = (body.find("\n", match.end()), body.find("。", match.end()))
    end = min((position + 1 for position in boundaries if position >= 0), default=len(body))
    end = min(end, max(start + _MAX_EVIDENCE, match.end()))
    return dict(role=role, start=start, end=end, quote=body[start:end])


def _evidence_digest(items):
    compact = "\n".join(re.sub(r"\s+", "", item["quote"]) for item in items)
    return hashlib.sha256(compact.encode("utf-8")).hexdigest()


def _order(item):
    # 优先展示主责单位的结果；日期用于同组排序，历史制度的法律效力仍需核对原文。
    date_order = int(item["published"].replace("-", "")) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", item["published"]) else 0
    return (not item["preferred_source"], -date_order, item["url"])


def select(rows, policy):
    questions = [Question.load(question) for question in policy["questions"]]
    keys = [question.key for question in questions]
    if len(keys) != len(set(keys)) or policy["max_per_question"] < 1:
        raise ValueError("问题编号须唯一，每题预算须为正数")
    decisions = []
    summary = []
    for question in questions:
        matches = []
        for row in rows:
            title = unicodedata.normalize("NFKC", row["title"])
            if not question.title.search(title):
                continue
            item = {key: row[key] for key in ("url", "title", "published", "source")}
            host = urlsplit(row["url"]).hostname
            item.update(question_id=question.key, question=question.text, preferred_source=host in question.preferred_hosts,
                        evidence=[], missing_roles=[], status="", duplicate_of="")
            if _TITLE_EXCLUDED.search(title):
                item["status"] = "噪声或专用页"
            else:
                for role, pattern in question.checks.items():
                    match = pattern.search(row["body"])
                    if match:
                        item["evidence"].append(_evidence(row["body"], role, match))
                    else:
                        item["missing_roles"].append(role)
                item["status"] = "证据待补" if item["missing_roles"] else "规则通过"
            matches.append(item)

        ready = sorted((item for item in matches if item["status"] == "规则通过"), key=_order)
        representatives = {}
        admitted = 0
        for item in ready:
            digest = _evidence_digest(item["evidence"])
            if digest in representatives:
                item.update(status="重复证据", duplicate_of=representatives[digest])
            else:
                representatives[digest] = item["url"]
                admitted += 1
                item["status"] = "打标候选" if admitted <= policy["max_per_question"] else "预算外候选"
        selected = [item for item in ready if item["status"] == "打标候选"]
        decisions.extend(sorted(matches, key=lambda item: item["url"]))
        summary.append(dict(question_id=question.key, question=question.text, matched=len(matches),
                            selected=selected, evidence_missing=sum(item["status"] == "证据待补" for item in matches),
                            duplicates=sum(item["status"] == "重复证据" for item in matches)))
    return decisions, summary
