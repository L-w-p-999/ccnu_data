"""按原文信息完整性筛网页，生成可引用证据的复核候选。"""

import argparse
import csv
import hashlib
import json
import platform
import re
import unicodedata
from collections import Counter, defaultdict, deque
from pathlib import Path
from urllib.parse import urlsplit

from ccnu_app.core.artifacts import code_fingerprints, csv_title, markdown_label, sha256_file
from ccnu_app.topics import snapshot as snapshots


_URL_ONLY = re.compile(r"https?://[^\s]+", re.I)
_METADATA = re.compile(r"^(?:上一篇|下一篇|上一条|下一条|发布时间|发布日期|阅读次数|点击次数|打印本页|关闭窗口|返回列表|版权所有|分享至|收藏|(?:来源|作者|浏览|阅读)\s*[：:])\s*[：:]?")
_INDIVIDUAL = re.compile(r"(?:录取|入围|录用|获奖|评选|考核|推荐|面试|拟聘|拟录取).{0,18}名单|名单.{0,12}公示|(?:处分|退学)决定.{0,8}(?:公告|送达)|对.{1,30}(?:作出?|给予).{0,10}(?:处分|退学|记过)")
_SPACE = re.compile(r"\s+")
_TITLE_CONTEXT = re.compile(r"[\u3400-\u9fffA-Za-z]{2,}")
_NAV_INLINE = re.compile(r"上一篇|下一篇|上一条|下一条|分享至|点击次数|浏览[：:]")
_NEEDS_CONTEXT = re.compile(r"(?:详见|参见|请见|见)\s*(?:附件|下表|附表|下图|附图)|另行通知|具体.{0,8}以.{0,12}通知为准")
_CYCLE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?:\s*[-—至]\s*(?:19|20)\d{2})?\s*(?:年(?:度)?|学年|届|级)")

# 通用证据结构，不包含预设提问或学科词表。每个命中仍需按所给原文复核事实及适用范围。
_PATTERNS = {
    "明确条款": re.compile(r"第[一二三四五六七八九十百零〇\d]+条\s*[^。\n]{3,100}(?:应当|可以|不得|须|由.{2,15}负责|按照|适用于)[^。\n]{9,160}"),
    "办理动作及材料": re.compile(r"(?:须|需|应|请|应当)(?:由.{2,16})?[^。\n]{0,18}(?:提交|携带|附上|填写|上传)[^。\n]{0,44}(?:申请表|证明|证件|原件|复印件|票据|报告|材料清单)[^。\n]{0,70}"),
    "适用条件": re.compile(r"(?:适用范围|适用对象|申请条件|报名条件|受理条件)[：:]?\s*[^：:。\n]{0,70}(?:符合|具有|满足|限于|适用于|均可|可申请)[^。\n]{4,70}"),
    "办理渠道": re.compile(r"(?:办理渠道|办理入口|报名入口|申请入口|受理地点|办理地点)[：:]?\s*(?:[^。\n]{0,35})(?:https?://[^\s）)]+|一网通办|官方网站|微信公众号|[一二三四五六七八九十\d]+(?:楼|室)|办事大厅)[^。\n]{0,45}"),
    "数值或标准": re.compile(r"(?:收费标准|费用标准|发放标准|录取人数|招生人数|资助金额|报销比例|金额为|不超过)[^。\n]{0,35}\d+(?:[.．]\d+)?\s*(?:万元|元|%|％|人|名|个工作日)[^。\n]{0,25}"),
    "可核对日期": re.compile(r"(?:截止时间|报名时间|受理时间|提交时间|活动时间|报告时间|办公时间)[：:]?[^。\n]{0,28}(?:\d{1,2}\s*月\s*\d{1,2}\s*日|\d{1,2}[：:]\d{2})[^。\n]{0,55}"),
    "带时点的具体安排": re.compile(r"(?:兹)?定于\s*(?:20\d{2}年\s*)?\d{1,2}月\s*\d{1,2}日[^。\n]{0,75}(?:召开|举行|办理|开放|举办)[^。\n]{5,100}"),
    "单位及联系方式": re.compile(r"(?:办公电话|咨询电话|联系电话|服务电话)[：:]?\s*(?:[（(]?0\d{2,3}[）)\s-]*)\d{7,8}(?!\d)"),
}
_CORE = frozenset(("明确条款", "办理动作及材料", "适用条件", "办理渠道", "数值或标准"))


def _compact(text):
    return _SPACE.sub("", unicodedata.normalize("NFKC", text)).casefold()


def _excerpt(body, match):
    """记录可在冻结正文中验证的字符位置。原文位置覆盖命中的事实。"""
    left = max(body.rfind("。", 0, match.start()), body.rfind("\n", 0, match.start()))
    ends = [i + 1 for i in (body.find("。", match.end()), body.find("\n", match.end())) if i >= 0]
    boundary = min(ends, default=len(body))
    start = max(left + 1, match.start() - 120)
    end = min(boundary, max(start + 360, match.end()))
    quote = body[start:end]
    # 被截断的句子或依赖其他载体才完整的片段只能作为回查线索。
    requires_context = start > left + 1 or end < boundary or bool(_NEEDS_CONTEXT.search(quote))
    return dict(start=start, end=end, quote=quote, requires_context=requires_context)


def _features(title, body):
    compact_title = _compact(title)
    body_lines = [line.strip() for line in body.splitlines() if line.strip()]
    skin = [line for line in body_lines if _compact(line) != compact_title
            and not (len(line) <= 120 and _METADATA.match(line))]
    if not skin or (len(skin) == 1 and _compact(skin[0]).startswith(compact_title)
                    and len(skin[0]) < 180 and len(_NAV_INLINE.findall(skin[0])) >= 2):
        return "回查原页", "抽取文本以标题或页面控件为主", {}
    if not _TITLE_CONTEXT.search(title):
        return "回查原页", "标题缺少可识别的来源上下文", {}

    facts = {}
    for name, pattern in _PATTERNS.items():
        for match in pattern.finditer(body):
            evidence = _excerpt(body, match)
            facts.setdefault(name, evidence)
            if not evidence["requires_context"]:
                facts[name] = evidence
                break
    complete = {kind for kind, evidence in facts.items() if not evidence["requires_context"]}
    if (complete & _CORE and len(complete) >= 2) or {"明确条款", "带时点的具体安排"} & complete:
        return "可引用片段候选", "有可定位的具体规则或多个事实要素", facts
    if facts:
        return "单项证据待核", "已有局部事实，需核对对象和限定条件", facts
    return "正文待评估", "现有通用规则未提取到结构化证据", {}


def assess(rows):
    decisions = []
    exact_seen = {}
    for row in rows:
        url, title, body = row["url"], row["title"], row["body"]
        if _URL_ONLY.fullmatch(body.strip()):
            status, reason, facts = "来源页", "正文仅为跳转网址", {}
        elif _INDIVIDUAL.search(title):
            status, reason, facts = "专用资料待核", "名单或个体处理公告", {}
        else:
            status, reason, facts = _features(title, body)
        duplicate_of = ""
        if status == "可引用片段候选":
            # 题名、日期和规范正文都相同才推荐合用证据，保留每个原始网址。
            identity = "\n".join((_compact(title), row["published"], _compact(body)))
            key = hashlib.sha256(identity.encode("utf-8")).digest()
            previous = exact_seen.setdefault(key, url)
            if previous != url:
                status, reason, duplicate_of = "重复出处", "题名、日期和规范正文相同", previous
        decisions.append(dict(url=url, title=title, source=row["source"], published=row["published"],
                              status=status, reason=reason, duplicate_of=duplicate_of, facts=facts))
    return decisions


def priority_sample(decisions, limit, seed):
    """按证据类型轮转，每个主机设样本上限，降低大站和模板对首批的偏置。"""
    eligible = [row for row in decisions if row["status"] == "可引用片段候选"]
    eligible.sort(key=lambda row: (-sum(not fact["requires_context"] for fact in row["facts"].values()),
                                  hashlib.sha256(f"{seed}:{row['url']}".encode()).digest()))
    groups = defaultdict(deque)
    for row in eligible:
        complete = [kind for kind, fact in row["facts"].items() if not fact["requires_context"]]
        main_type = next((kind for kind in complete if kind in _CORE), complete[0])
        groups[main_type].append(row)
    selected = []
    preferred_hosts = Counter()
    sampled_series = set()
    while any(groups.values()) and len(selected) < limit:
        for group in groups.values():
            while group:
                row = group.popleft()
                host = urlsplit(row["url"]).hostname
                # 仅在复核抽样时压缩同标题的年度系列，年度不同的页面仍有各自判定。
                series = _compact(_CYCLE.sub("年度周期", row["title"]))
                if preferred_hosts[host] < 4 and series not in sampled_series:
                    selected.append(row)
                    preferred_hosts[host] += 1
                    sampled_series.add(series)
                    break
            if len(selected) == limit:
                break
    return selected


# 快照导出和回放共用上面的判定函数，防止命令行与业务调用选出不同的样本。
def _selection_rows(folder, decisions, chosen):
    picked = {item["url"] for item in chosen}
    cols = ("网址", "库内标题", "来源", "库内日期", "状态", "原因", "证据类型", "需补上下文的证据", "相同出处", "进入首轮复核")
    with (folder / "triage.csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(cols)
        for item in decisions:
            title = csv_title(item["title"])
            incomplete = [kind for kind, fact in item["facts"].items() if fact["requires_context"]]
            writer.writerow((item["url"], title, item["source"], item["published"], item["status"], item["reason"],
                             "、".join(item["facts"]), "、".join(incomplete), item["duplicate_of"], item["url"] in picked))
    with (folder / "review.jsonl").open("w", encoding="utf-8", newline="\n") as file:
        for item in chosen:
            file.write(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n")


def _report(folder, counts, chosen):
    lines = ["# 网页原文证据筛选", "",
             "规则检查原文中的可定位条款、办理动作、材料、条件、数值和精确时间。"
             "可引用片段候选进入人工核验，复核时检查该片段能否说明对象、事实和限定条件。",
             "", "| 初筛状态 | 页数 |", "| --- | ---: |"]
    for status, count in counts.most_common():
        lines.append(f"| {status} | {count:,} |")
    lines.extend(("", "## 首轮复核样本", "", f"共 {len(chosen)} 篇，样本按证据类型和来源轮转。", ""))
    for item in chosen:
        lines.append(f"- [{markdown_label(item['title'])}](<{item['url']}>)")
        for kind, fact in item["facts"].items():
            label = kind + "（需补上下文）" if fact["requires_context"] else kind
            lines.append(f"  - **{label}**　{markdown_label(fact['quote'])}")
    (folder / "review.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def run(snapshot_path, output, limit, seed, original=None):
    if limit < 1:
        raise ValueError("样本上限必须为正数")
    manifest, rows = snapshots.read_snapshot(snapshot_path)
    identity = dict(documents_sha256=manifest["documents_sha256"], python=platform.python_version(),
                    sample_limit=limit, seed=seed,
                    code_sha256=code_fingerprints(__file__, snapshots.__file__))
    if original and any(original.get(field) != value for field, value in identity.items()):
        raise ValueError("快照、代码、配置或 Python 版本已经变化")
    decisions = assess(rows)
    counts = Counter(item["status"] for item in decisions)
    chosen = priority_sample(decisions, limit, seed)
    with snapshots.staged_directory(output) as folder:
        _selection_rows(folder, decisions, chosen)
        _report(folder, counts, chosen)
        hashes = {name: sha256_file(folder / name) for name in ("triage.csv", "review.jsonl", "review.md")}
        if original and hashes != original.get("output_sha256"):
            raise ValueError("回放后的判定或样本摘要发生变化")
        identity.update(snapshot_directory=str(snapshot_path.resolve()), counts=counts,
                        review_pages=len(chosen), output_sha256=hashes)
        snapshots.write_json(folder / "run.json", identity)
    print(json.dumps({"counts": counts, "review_pages": len(chosen)}, ensure_ascii=False), flush=True)
    if original:
        print("全库初筛、复核样本和证据报告的 SHA-256 均一致。", flush=True)


def main(argv=None, *, settings=None):
    from ccnu_app.config import Settings
    cfg = (settings or Settings.load()).pipeline
    parser = argparse.ArgumentParser(prog="python -m ccnu_app admin screen", description=__doc__)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--sample-limit", type=int, default=60)
    parser.add_argument("--seed", type=int, default=cfg.seed)
    parser.add_argument("--replay", type=Path, help="已有筛选运行的目录")
    args = parser.parse_args(argv)
    try:
        if args.replay:
            original = json.loads((args.replay / "run.json").read_text(encoding="utf-8"))
            snapshot_path = args.snapshot or Path(original["snapshot_directory"])
            run(snapshot_path, args.out, original["sample_limit"], original["seed"], original)
        elif args.snapshot:
            run(args.snapshot, args.out, args.sample_limit, args.seed)
        else:
            parser.error("需要指定 --snapshot 或 --replay")
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(2, f"{exc}\n")
