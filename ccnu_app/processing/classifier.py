"""M1 机构权威分级、文档类型、时效分类、四池划分、版本链与规则摘要。"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from urllib.parse import urlsplit

from ccnu_app.selection import rules as q

from ccnu_app.config import Knowledge
from datetime import date

DOC_TYPE_ZH = {
    "policy": "制度办法",
    "guide": "办事指南",
    "notice": "事务通知",
    "contact": "机构与联系",
    "faculty": "师资简介",
    "seminar": "学术讲座",
    "news": "校园动态",
    "publicity": "名单公示",
    "attachment": "关联附件",
}

# 文档类型识别正则（优先排除“新闻报道口吻”误判成制度/通知）
_NEWS_EVENT_PHRASE = re.compile(
    r"喜报|祝贺|荣获|获奖|斩获|夺得|揭晓|圆满落幕|顺利完成|顺利召开|顺利举行|成功举办|成功召开|成功举行|"
    r"隆重召开|隆重举行|开展.{0,12}(?:活动|调研|走访|学习|主题党日|志愿|实践|慰问|交流|座谈|培训会)|"
    r"赴.{1,16}(?:调研|走访|参观|交流|实习|支教|实践|考察|参会)|来(?:我校|我院|校|院)(?:调研|交流|考察|访问|指导)|"
    r"召开.{0,18}(?:会议|大会|座谈会|工作会|动员会|部署会|推进会|专题会|学习会|表彰会|总结会)|"
    r"大事记|风采|专访|人物|故事|晚会|运动会|音乐会|摄影展|画展|毕业典礼|开学典礼|军训|联欢|慰问|悼念|追忆|缅怀"
)
_POLICY_TITLE = re.compile(
    r"(?:管理办法|实施办法|管理细则|实施细则|暂行办法|试行办法|管理规定|暂行规定|工作规定|"
    r"条例|章程|管理制度|考核办法|评选办法|评审办法|评定办法|资助办法|奖励办法|收费标准|标准体系|"
    r"工作规程|议事规则|安全守则|行为规范|学位授予工作细则|学籍管理)"
)
_GUIDE_TITLE = re.compile(
    r"(?:办事指南|服务指南|使用指南|操作指南|申报指南|申请指南|报销指南|缴费指南|入学指南|报到指南|离校指南|"
    r"操作手册|用户手册|使用手册|学生手册|须知|办理流程|审批流程|报销流程|开票流程|流程图|常见问题|FAQ|指引|攻略)"
)
_CONTACT_TITLE = re.compile(
    r"(?:联系我们|联系方式|办公电话|值班电话|联系电话|服务热线|咨询电话|部门简介|机构简介|学院简介|中心简介|"
    r"单位简介|部门职责|岗位职责|机构设置|现任领导|领导班子|内设机构|办公地点|交通路线|校园地图)"
)
_CONTACT_URL = re.compile(r"(?:lxwm|contact|jgsz|xyjj|bmjj|zxgk|xrld|ldbz)", re.I)
_SEMINAR_TITLE = re.compile(
    r"(?:讲座|学术报告|报告会|论坛|讲坛|沙龙|学术研讨会|国际会议|学术年会|工作坊|Workshop|Colloquium|Seminar|Lecture|Forum|Talk)",
    re.I,
)
_NOTICE_TITLE = re.compile(
    r"(?:^关于|通知$|通知[（(]|公告$|公告[（(]|启事|招生简章|招生目录|招生方案|推免|转专业|复试(?:工作)?(?:方案|安排|通知|细则)|"
    r"调剂(?:工作)?(?:公告|通知|办法)|奖学金|助学金|助学贷款|勤工助学|选课|补考|缓考|重修|退学|休学|复学|毕业|答辩|"
    r"招聘(?:启事|公告|方案)|招标|采购|询价|竞价|申报|征集|选拔|报名|体检|接种|放假|值班|停水|停电|断网|维修|施工|交通管制|开放时间|寒假|暑假)"
)
_EPHEMERAL_NOTICE = re.compile(
    r"(?:停水|停电|断网|网络维护|网络升级|系统维护|系统升级|临时关闭|暂停开放|暂停服务|施工公告|交通管制|"
    r"值班安排|寒假|暑假|放假安排|清明|五一|端午|中秋|国庆|元旦|春节|开馆时间调整|闭馆通知|"
    r"招标公告|中标公告|采购公告|询价公告|竞价公告|成交公告|废标|流标|单一来源|"
    r"招聘启事|招聘公告|诚聘|拟聘|笔试通知|面试通知|考察通知|体检通知|答辩安排|考试安排|座次表|入群通知)"
)
_ANNUAL_NOTICE = re.compile(
    r"(?:20\d{2}\s*[-—年届]|年度|学年|学期|春季|秋季|招生简章|招生目录|推免|转专业|复试|调剂|奖学金|助学金|助学贷款|评优|毕业|学位|考核|申报|立项|结题)"
)
_FACULTY_TITLE = re.compile(r"教师主页|个人主页|导师简介|教授简介|师资队伍")
_EXTRA_PUBLICITY_TITLE = re.compile(
    r"(?:转专业|推免|复试|录取|调剂|考评|评优|获奖|评选|评审|考核|认定|竞聘|招聘|奖学金|助学金|现金奖励|专利权转让).{0,16}"
    r"(?:结果的?公示|公示结果的?通告|拟录取通知|拟录用通知|获奖名单|入选名单)"
)

# 版本链标题归一化：剔除年份/学年/批次/期号，聚类同单位跨年同名文档
_SERIES_STRIP = re.compile(
    r"(?:20\d{2}\s*[-—至]\s*20\d{2}\s*(?:学年度|学年|年度)|20\d{2}\s*(?:学年度|学年|年度|年|届|级)|"
    r"[二〇零一三四五六七八九]{4}\s*(?:年|届)|"
    r"第\s*[\d一二三四五六七八九十百]+\s*(?:批|次|期|届|轮)|"
    r"[（(]\s*(?:第?[\d一二三四五六七八九十]+批?|春季|秋季|上半年|下半年|试行|修订|修订版|最新|补录|续)\s*[）)]|"
    r"(?:春季|秋季|上半年|下半年))",
    re.I,
)
_SERIES_NON_WORD = re.compile(r"[\W_]+")
_CCNU_URL_IN_BODY = re.compile(r"https?://[a-z0-9.-]+\.ccnu\.edu\.cn/[^\s<>\"'）)】\]，。；,;]+", re.I)


def source_host_map(web_sources, rules: Knowledge) -> dict[str, dict]:
    """多栏目共用域名时，以清单里第一个入口的所属机构为准，栏目名称仍保留在原文中。"""
    host_map = {}
    for row in web_sources:
        host = urlsplit(row["url"]).hostname
        if host and host not in host_map:
            host_map[host] = resolve_host_info(host, row.get("owner") or row["name"], {}, rules)
    return host_map


def resolve_host_info(host: str, source: str, host_map: dict, rules: Knowledge) -> dict:
    """正文、附件和目录统一使用 knowledge.host_groups 分组，不依赖机构名录的页面路径。"""
    h = (host or "").lower()
    if h in host_map:
        return host_map[h]
    group = rules.host_groups.get(h, "research_center")
    return {
        "official_name": source or h, "org_group": group,
        "authority_tier": rules.tier_by_group.get(group, 2),
        "responsibility": rules.host_responsibilities.get(h, ""),
    }


def classify_webpage_type(
    url: str,
    title_clean: str,
    body_clean: str,
    quality_decision: str,
    org_group: str,
) -> tuple[str, str]:
    """返回 (doc_type, temporal_type)。"""
    if quality_decision == q.KEEP_INDIVIDUAL_REVIEW or _EXTRA_PUBLICITY_TITLE.search(title_clean):
        return "publicity", "ephemeral"

    if org_group == "faculty_portal" or _FACULTY_TITLE.search(title_clean):
        return "faculty", "evergreen"

    if org_group == "affiliated_or_media":
        host = (urlsplit(url).hostname or "").lower()
        if host in ("news.ccnu.edu.cn", "lilun.ccnu.edu.cn"):
            return "news", "ephemeral"

    is_news_tone = bool(_NEWS_EVENT_PHRASE.search(title_clean))

    if _CONTACT_TITLE.search(title_clean) or _CONTACT_URL.search(urlsplit(url).path):
        if not is_news_tone and len(body_clean) <= 4500:
            return "contact", "evergreen"

    if _POLICY_TITLE.search(title_clean) and not is_news_tone:
        return "policy", "evergreen"

    if _GUIDE_TITLE.search(title_clean) and not is_news_tone:
        return "guide", "evergreen"

    if _SEMINAR_TITLE.search(title_clean):
        return "seminar", "ephemeral"

    if _NOTICE_TITLE.search(title_clean) and not is_news_tone:
        if _EPHEMERAL_NOTICE.search(title_clean):
            return "notice", "ephemeral"
        if _ANNUAL_NOTICE.search(title_clean):
            return "notice", "annual"
        return "notice", "annual"

    # 正文开头为标准公文结构（如“第一章 总则”“校内各单位：...通知如下”）的兜底识别
    head = body_clean[:260]
    if not is_news_tone:
        if re.search(r"第一章\s*总\s*则|第一条\s*为", head):
            return "policy", "evergreen"
        if re.search(r"^(?:校内各(?:相关)?单位|各(?:学院|单位|部门|培养单位)|各位(?:老师|同学|考生))\s*[：:]", head):
            if _EPHEMERAL_NOTICE.search(title_clean + "\n" + head):
                return "notice", "ephemeral"
            return "notice", "annual"

    return "news", "ephemeral"


def classify_attachment_semantics(title_clean: str, parent_title: str, parent_doc_type: str | None) -> tuple[str, str]:
    """为附件推断业务语义分类（doc_type 固定为 attachment，额外给出 semantic_type 和 temporal_type）。"""
    combined = f"{title_clean} {parent_title}".strip()
    if parent_doc_type == "publicity" or q._INDIVIDUAL_TITLE.search(combined):
        return "publicity", "ephemeral"
    if _POLICY_TITLE.search(combined):
        return "policy", "evergreen"
    if _GUIDE_TITLE.search(combined):
        return "guide", "evergreen"
    if _NOTICE_TITLE.search(combined) or parent_doc_type == "notice":
        if _EPHEMERAL_NOTICE.search(combined):
            return "notice", "ephemeral"
        return "notice", "annual"
    if parent_doc_type in ("policy", "guide", "contact", "faculty", "seminar"):
        return parent_doc_type, "evergreen" if parent_doc_type in ("policy", "guide", "contact", "faculty") else "ephemeral"
    return "notice", "annual"


def assign_version_series(docs: list[dict], rules: Knowledge | None = None) -> None:
    """对同主机跨年/多批次重复发布的政策、指南、通知构建版本链，标记最新版本。"""
    rules = rules or Knowledge()
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for doc in docs:
        doc["series_id"] = ""
        doc["series_size"] = 1
        doc["is_latest_in_series"] = True
        doc["latest_in_series_doc_id"] = ""
        if not doc.get("retrieval_enabled", True) or doc["doc_type"] not in ("policy", "guide", "notice"):
            continue
        norm = _SERIES_STRIP.sub("", doc["title_clean"])
        norm = _SERIES_NON_WORD.sub("", norm).casefold()
        if len(norm) < rules.series_min_title_chars:
            continue
        groups[(doc["host"], norm)].append(doc)

    for (host, norm), members in groups.items():
        if len(members) <= 1 or len(members) > rules.series_max_size:
            continue
        members.sort(key=lambda d: (d["published_date"] or "0000-00-00", d["url"]))
        latest = members[-1]
        sid = "SER-" + hashlib.sha256(f"{host}|{norm}".encode("utf-8")).hexdigest()[:12]
        for m in members:
            m["series_id"] = sid
            m["series_size"] = len(members)
            # 按完整日期和稳定 URL 排序后只保留一个最新版本，标志与跳转 ID 必须一致。
            m["is_latest_in_series"] = m["doc_id"] == latest["doc_id"]
            m["latest_in_series_doc_id"] = latest["doc_id"]


def assign_knowledge_pools(docs: list[dict], as_of: str = "", rules: Knowledge | None = None) -> None:
    """将全库文档划分为 core / academic / news_archive / publicity 四个检索池（零丢弃，全量可查）。"""
    rules = rules or Knowledge()
    as_of_year = date.fromisoformat(as_of).year if as_of else date.today().year
    recent_tier1_cutoff = f"{as_of_year - rules.tier1_years:04d}-01-01"
    recent_tier2_cutoff = f"{as_of_year - rules.tier2_years:04d}-01-01"
    ephemeral_cutoff = f"{as_of_year - rules.ephemeral_years:04d}-01-01"

    doc_by_id = {d["doc_id"]: d for d in docs}

    # 先为网页分池
    for doc in docs:
        if doc["doc_type"] == "attachment":
            continue
        dt = doc["doc_type"]
        og = doc["org_group"]
        tier = doc["authority_tier"]
        pub = doc["published_date"]
        temp = doc["temporal_type"]
        is_latest = doc["is_latest_in_series"]

        if dt == "publicity":
            doc["knowledge_pool"] = "publicity"
        elif dt in ("faculty", "seminar"):
            doc["knowledge_pool"] = "academic"
        elif og == "affiliated_or_media":
            doc["knowledge_pool"] = "news_archive"
        elif dt in ("policy", "guide", "contact"):
            # 长期制度、办事指南与部门联系方式：除非被更新版本取代且早于校级年限，否则全部进 core
            if doc["series_size"] > 1 and not is_latest and pub and pub < recent_tier1_cutoff:
                doc["knowledge_pool"] = "news_archive"
            else:
                doc["knowledge_pool"] = "core"
        elif dt == "notice":
            has_active_series = doc["series_size"] > 1 and is_latest and (not pub or pub >= rules.active_series_since)
            if temp == "ephemeral":
                # 一次性短时通知（值班、断网、单次招采/招聘）：按短时通知窗口保留在 core，历史归档
                if pub and pub >= ephemeral_cutoff and tier <= 2:
                    doc["knowledge_pool"] = "core"
                else:
                    doc["knowledge_pool"] = "news_archive"
            else:
                # 年度/常规事务通知：校级和院级分别按配置的自然年窗口判定，符合条件的系列最新版例外
                if tier == 1 and (not pub or pub >= recent_tier1_cutoff or has_active_series):
                    doc["knowledge_pool"] = "core"
                elif tier == 2 and ((pub and pub >= recent_tier2_cutoff) or has_active_series):
                    doc["knowledge_pool"] = "core"
                else:
                    doc["knowledge_pool"] = "news_archive"
        else:
            # news：科研基地的非新闻学术研究仍放 academic，其余新闻放 news_archive
            doc["knowledge_pool"] = "news_archive"

    # 再为附件分池（优先继承父网页池；父页被过滤为附件壳或缺失时，按附件自身语义分池）
    for doc in docs:
        if doc["doc_type"] != "attachment":
            continue
        parent = doc_by_id.get(doc.get("parent_doc_id") or "")
        sem_type = doc.get("semantic_type", "notice")
        pub = doc["published_date"]
        if sem_type == "publicity":
            doc["knowledge_pool"] = "publicity"
            # 继承为项目内可见的原件不能放宽范围。公开名单附件与同类网页遵循相同的隔离规则。
            if doc.get("visibility") == "public":
                doc["visibility"] = "public_isolated"
        elif parent is not None and parent.get("retrieval_enabled", True):
            doc["knowledge_pool"] = parent["knowledge_pool"]
        else:
            if doc["org_group"] == "affiliated_or_media":
                doc["knowledge_pool"] = "news_archive"
            elif sem_type in ("policy", "guide", "contact"):
                doc["knowledge_pool"] = "core"
            elif sem_type in ("faculty", "seminar"):
                doc["knowledge_pool"] = "academic"
            elif not pub or pub >= recent_tier1_cutoff:
                doc["knowledge_pool"] = "core"
            else:
                doc["knowledge_pool"] = "news_archive"


def build_rule_summary(doc: dict) -> str:
    """零成本规则基线摘要（80-140字），保证全库每条文档在 M1 阶段均有干净可读简介。"""
    source = doc["source"]
    dt_zh = DOC_TYPE_ZH.get(doc["doc_type"], "文档")
    pub = doc["published_date"]
    date_part = f"{pub}发布，" if pub else ""

    if doc["doc_type"] == "publicity":
        att_cnt = len(doc.get("attachments", []))
        att_part = f"（含 {att_cnt} 份关联附件）" if att_cnt else ""
        return f"{source}{date_part}{dt_zh}：《{doc['title_clean']}》{att_part}。"

    if doc["doc_type"] == "attachment":
        parent_t = doc.get("parent_title") or ""
        prefix = f"{source}{date_part}《{parent_t}》关联的 {doc.get('file_kind', '文件').upper()} 附件。" if parent_t else f"{source}{date_part}{doc.get('file_kind', '文件').upper()} 附件。"
        snippet = _first_meaningful_snippet(doc["body_clean"], doc["title_clean"], max_len=90)
        return (prefix + snippet)[:160]

    snippet = _first_meaningful_snippet(doc["body_clean"], doc["title_clean"], max_len=115)
    att_cnt = len(doc.get("attachments", []))
    att_note = f"（附 {att_cnt} 份材料）" if att_cnt else ""
    if snippet:
        return f"[{source}{'·' + pub if pub else ''}] {snippet}{att_note}"
    return f"{source}{date_part}{dt_zh}：《{doc['title_clean']}》{att_note}。"


def _first_meaningful_snippet(body_clean: str, title_clean: str, max_len: int = 115) -> str:
    """跳过称呼/页码/表格分隔线，抽取最具信息量的首段摘要。"""
    ct = q.compact(title_clean)
    parts: list[str] = []
    total = 0
    for raw_line in body_clean.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.match(r"^(?:\[第\s*\d+\s*页\]|\[工作表\s+[^\]]+\]|合并单元格|\|?\s*---)", line):
            continue
        if re.fullmatch(r"(?:校内各(?:相关)?单位|各(?:学院|单位|部门|培养单位)|各位(?:老师|同学|考生|师生)|全体(?:师生|同学|教职工))\s*[：:]?", line):
            continue
        cl = q.compact(line)
        if not cl or cl == ct:
            continue
        # 去掉 Markdown 粗体/标题符号，让简介更自然可读
        clean_line = re.sub(r"[#*_`]+", "", line).strip()
        if not clean_line:
            continue
        parts.append(clean_line)
        total += len(clean_line)
        if total >= max_len:
            break
    joined = " ".join(parts)
    if len(joined) > max_len:
        # 优先在句号/分号处截断
        cut = joined[:max_len]
        for sep in ("。", "；", "！", "？", "."):
            idx = cut.rfind(sep)
            if idx >= max_len // 2:
                return cut[: idx + 1]
        return cut.rstrip("，、,:： ") + "…"
    return joined


def extract_outbound_links(docs: list[dict]) -> None:
    """解析正文内引用的校内网页链接，建立跨文档 outbound_doc_ids 关系边。"""
    url_to_id = {d["url"]: d["doc_id"] for d in docs if d["doc_type"] != "attachment"}
    # 同时兼容 http/https 写法差异
    alt_to_id: dict[str, str] = {}
    for u, did in url_to_id.items():
        if u.startswith("https://"):
            alt_to_id["http://" + u[8:]] = did
        elif u.startswith("http://"):
            alt_to_id["https://" + u[7:]] = did

    for doc in docs:
        body = doc["body_clean"]
        if "ccnu.edu.cn" not in body:
            doc["outbound_doc_ids"] = []
            continue
        found: list[str] = []
        seen: set[str] = {doc["doc_id"]}
        for raw_u in _CCNU_URL_IN_BODY.findall(body):
            u = raw_u.rstrip(".,;:!?)]}）)】")
            target = url_to_id.get(u) or alt_to_id.get(u)
            if target and target not in seen:
                seen.add(target)
                found.append(target)
                if len(found) >= 12:
                    break
        doc["outbound_doc_ids"] = found
