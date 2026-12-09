"""M1 机构权威分级、文档类型、时效分类、四池划分、版本链与规则摘要。"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from ccnu_selection import quality as q

# 校级主站与核心职能服务部门主机（即使在 registry.json 中归在“校方网站链接”，仍属校级权威服务口）
_UNIVERSITY_ROOT_HOSTS = frozenset(("www.ccnu.edu.cn", "english.ccnu.edu.cn"))
_FUNCTIONAL_OFFICE_HOSTS = frozenset((
    "jwc.ccnu.edu.cn", "gs.ccnu.edu.cn", "xgb.ccnu.edu.cn", "zizhu.ccnu.edu.cn",
    "zs.ccnu.edu.cn", "cwc.ccnu.edu.cn", "hr.ccnu.edu.cn", "jsgzb.ccnu.edu.cn",
    "houqin.ccnu.edu.cn", "hosp.ccnu.edu.cn", "bwc.ccnu.edu.cn", "nisc.ccnu.edu.cn",
    "archives.ccnu.edu.cn", "zjc.ccnu.edu.cn", "dge.ccnu.edu.cn", "liuxue.ccnu.edu.cn",
    "xlzx.ccnu.edu.cn", "lab.ccnu.edu.cn", "kjc.ccnu.edu.cn", "skc.ccnu.edu.cn",
    "xxb.ccnu.edu.cn", "zb.ccnu.edu.cn", "gzc.ccnu.edu.cn", "sjc.ccnu.edu.cn",
    "dpd.ccnu.edu.cn", "hzc.ccnu.edu.cn", "hzb.ccnu.edu.cn", "jjh.ccnu.edu.cn",
    "occ.ccnu.edu.cn", "plc.ccnu.edu.cn", "zzb.ccnu.edu.cn", "xcb.ccnu.edu.cn",
    "tzb.ccnu.edu.cn", "jwjcc.ccnu.edu.cn", "jgdw.ccnu.edu.cn", "gh.ccnu.edu.cn",
    "youth.ccnu.edu.cn", "lgc.ccnu.edu.cn", "ctld.ccnu.edu.cn", "pxzx.ccnu.edu.cn",
    "zjy.ccnu.edu.cn", "jsjyxy.ccnu.edu.cn", "zcgs.ccnu.edu.cn", "nsc3.ccnu.edu.cn",
    "hbpthw.ccnu.edu.cn", "career.ccnu.edu.cn", "lsh.ccnu.edu.cn",
))
_MEDIA_OR_AFFILIATED_HOSTS = frozenset((
    "news.ccnu.edu.cn", "lilun.ccnu.edu.cn", "fuxiao.ccnu.edu.cn",
    "press.ccnu.edu.cn", "edugroup.ccnu.edu.cn", "tcea.ccnu.edu.cn",
    "tcpa.ccnu.edu.cn", "szdwyj.ccnu.edu.cn", "xuebao.ccnu.edu.cn",
))
_FACULTY_HOSTS = frozenset(("faculty.ccnu.edu.cn",))
_EXTRA_COLLEGE_HOSTS = frozenset(("uowji.ccnu.edu.cn", "physics.ccnu.edu.cn", "fxy.ccnu.edu.cn"))

# 校级高频部门职能描述（注入 sources_catalog.json，帮助 Agent 精准定位查哪几个部门）
_HOST_RESPONSIBILITIES = {
    "www.ccnu.edu.cn": "学校官方主站，发布校级重要通知、学校概况与重大公告",
    "jwc.ccnu.edu.cn": "本科生院，主管本科教学、学籍、选课、考试、转专业、毕业学位",
    "gs.ccnu.edu.cn": "研究生院，主管硕博招生、培养、学位授予与学籍管理",
    "xgb.ccnu.edu.cn": "党委学生工作部（研工部），主管学生思想教育、学生管理细则、评优与宿管统筹",
    "zizhu.ccnu.edu.cn": "学生资助中心，主管奖学金、助学金、国家助学贷款、勤工助学与学费减免",
    "zs.ccnu.edu.cn": "本科招生网，发布本科招生简章、历年录取分数线与招生政策",
    "cwc.ccnu.edu.cn": "财务处，主管学费缴纳、财务报销、收费目录与预算财务制度",
    "hr.ccnu.edu.cn": "人事处/人才办，主管教职工招聘、职称评定、博士后与人事政策",
    "houqin.ccnu.edu.cn": "后勤保障部，主管食堂、宿舍物业、水电报修、校车与校园生活服务",
    "hosp.ccnu.edu.cn": "校医院，主管校园医疗、医保报销、体检与传染病防控",
    "bwc.ccnu.edu.cn": "保卫处，主管校园安保、户籍档案、门禁通行与校园交通安全",
    "nisc.ccnu.edu.cn": "信息化办公室，主管校园网、统一身份认证、校园卡（一卡通）与信息系统",
    "archives.ccnu.edu.cn": "档案馆（校史馆），主管毕业生档案转递、成绩单/学籍证明查档服务",
    "zjc.ccnu.edu.cn": "就业工作处，主管毕业生就业手续、公费师范生履约、双选会与职业指导",
    "dge.ccnu.edu.cn": "国际合作部/港澳台办，主管出国境交流、交换生项目、因公出国与港澳台事务",
    "liuxue.ccnu.edu.cn": "出国留学服务中心，主管公派留学、联合培养与留学咨询服务",
    "xlzx.ccnu.edu.cn": "心理健康教育中心，主管心理咨询预约、心理危机干预与科普活动",
    "lab.ccnu.edu.cn": "实验室与设备管理处，主管实验室安全、危化品管理与大型仪器设备共享",
    "kjc.ccnu.edu.cn": "科技处，主管自然科学科研项目申报、成果转化与科研管理",
    "skc.ccnu.edu.cn": "社科处，主管人文社科基金申报、学术成果与社科基地管理",
    "xxb.ccnu.edu.cn": "学校办公室，主管信息公开、学校公文、用印与重要校务",
    "zb.ccnu.edu.cn": "招标管理办公室，主管政府采购、招标流程与供应商手册",
    "gzc.ccnu.edu.cn": "国有资产管理处，主管公房管理、资产处置与固定资产制度",
    "youth.ccnu.edu.cn": "校团委，主管共青团工作、社团活动、社会实践、志愿服务与创新创业竞赛",
    "jsjyxy.ccnu.edu.cn": "教师教育学院，主管师范生技能训练、教育实习与教师资格培养",
    "pxzx.ccnu.edu.cn": "培训中心（职业与继续教育学院），主管继续教育、非学历培训与自学考试",
    "faculty.ccnu.edu.cn": "教师个人主页平台，提供全校教师简介、研究方向与学术成果",
    "news.ccnu.edu.cn": "华大在线新闻网，发布校园新闻报道与媒体资讯",
}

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


def load_registry_host_map(registry_path: Path | None) -> dict[str, dict]:
    """从 registry.json 构建 host -> (org_group, authority_tier, official_name) 映射。"""
    host_map: dict[str, dict] = {}
    if registry_path and registry_path.exists():
        data = json.loads(registry_path.read_text(encoding="utf-8"))
        for row in data.get("rows", []):
            u = row.get("suggested_url") or row.get("original_url") or ""
            host = (urlsplit(u).hostname or "").lower()
            if not host or host in host_map:
                continue
            durl = row.get("directory_url", "")
            org_group = _infer_org_group(host, durl)
            host_map[host] = {
                "official_name": row.get("owner") or row.get("name") or host,
                "org_group": org_group,
                "authority_tier": _org_group_to_tier(org_group),
                "directory_url": durl,
                "responsibility": _HOST_RESPONSIBILITIES.get(host, ""),
            }
    return host_map


def _infer_org_group(host: str, directory_url: str = "") -> str:
    h = host.lower()
    if h in _UNIVERSITY_ROOT_HOSTS:
        return "university_root"
    if h in _FACULTY_HOSTS:
        return "faculty_portal"
    if h in _MEDIA_OR_AFFILIATED_HOSTS:
        return "affiliated_or_media"
    if h in _FUNCTIONAL_OFFICE_HOSTS:
        return "functional_office"
    if h in _EXTRA_COLLEGE_HOSTS or "xbxy_s_zx_.htm" in directory_url:
        return "college"
    if "kyjg1.htm" in directory_url:
        return "research_center"
    if "jgjzfsdw.htm" in directory_url:
        return "functional_office"
    return "research_center"


def _org_group_to_tier(org_group: str) -> int:
    if org_group in ("university_root", "functional_office"):
        return 1
    if org_group in ("college", "research_center", "faculty_portal"):
        return 2
    return 3


def resolve_host_info(host: str, source: str, registry_map: dict[str, dict]) -> dict:
    h = (host or "").lower()
    if h in registry_map:
        return registry_map[h]
    org_group = _infer_org_group(h)
    return {
        "official_name": source or h,
        "org_group": org_group,
        "authority_tier": _org_group_to_tier(org_group),
        "directory_url": "",
        "responsibility": _HOST_RESPONSIBILITIES.get(h, ""),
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


def assign_version_series(docs: list[dict]) -> None:
    """对同主机跨年/多批次重复发布的政策、指南、通知构建版本链，标记最新版本。"""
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
        if len(norm) < 8:
            continue
        groups[(doc["host"], norm)].append(doc)

    for (host, norm), members in groups.items():
        if len(members) <= 1 or len(members) > 25:
            continue
        members.sort(key=lambda d: (d["published_date"] or "0000-00-00", d["url"]))
        latest = members[-1]
        latest_year = (latest["published_date"] or "")[:4]
        sid = "SER-" + hashlib.sha256(f"{host}|{norm}".encode("utf-8")).hexdigest()[:12]
        for m in members:
            m["series_id"] = sid
            m["series_size"] = len(members)
            m_year = (m["published_date"] or "")[:4]
            m["is_latest_in_series"] = (m["doc_id"] == latest["doc_id"]) or (bool(latest_year) and m_year == latest_year)
            m["latest_in_series_doc_id"] = latest["doc_id"]


def assign_knowledge_pools(docs: list[dict], as_of: str = "2026-11-25") -> None:
    """将全库文档划分为 core / academic / news_archive / publicity 四个检索池（零丢弃，全量可查）。"""
    as_of_year = int(as_of[:4])
    recent_tier1_cutoff = f"{as_of_year - 3:04d}-01-01"   # 2023-01-01
    recent_tier2_cutoff = f"{as_of_year - 2:04d}-01-01"   # 2024-01-01
    ephemeral_cutoff = f"{as_of_year - 1:04d}-01-01"      # 2025-01-01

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
            # 长期制度、办事指南与部门联系方式：除非被更新版本取代且超过 4 年，否则全部进 core
            if doc["series_size"] > 1 and not is_latest and pub and pub < recent_tier1_cutoff:
                doc["knowledge_pool"] = "news_archive"
            else:
                doc["knowledge_pool"] = "core"
        elif dt == "notice":
            has_active_series = doc["series_size"] > 1 and is_latest and (not pub or pub >= "2020-01-01")
            if temp == "ephemeral":
                # 一次性短时通知（值班、断网、单次招采/招聘）：仅保留近 1-2 年在 core，历史归档
                if pub and pub >= ephemeral_cutoff and tier <= 2:
                    doc["knowledge_pool"] = "core"
                else:
                    doc["knowledge_pool"] = "news_archive"
            else:
                # 年度/常规事务通知：校级近 3 年或真正跨年系列最新版进 core；学院近 2 年或跨年系列最新版进 core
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
