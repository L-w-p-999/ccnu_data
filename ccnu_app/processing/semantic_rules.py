"""M2 提示词、输入摘录和生成结果校验。此模块无网络或数据库依赖。"""

from __future__ import annotations

import re

from ccnu_app.selection import rules as q

VALID_REFINED_TYPES = frozenset(("policy", "guide", "notice", "contact", "publicity", "news", "seminar"))
VALID_AUDIENCES = ("全校通用", "本科生", "研究生", "教职工", "院系单位", "校外考生")

SYSTEM_PROMPT = (
    "你是华中师范大学知识库的数据层语义标注专家。输出将直接供搜索引擎和 AI Agent 检索与规划使用。\n"
    "请全部使用简体中文填写值（专有名词/网址除外），仅输出符合 JSON Schema 的 JSON，严禁编造原文未出现的年份、数字、电话、网址或有效期：\n"
    "1. title_normalized（10-48字）：清晰易检索的中文规范标题；原标题已完整时保留原意去冗余后缀；原标题泛化（如“部门简介”“办事指南”“申报表”）时补全机构、年份与具体事项；保留原文或父通知中的关键年份与活动名。\n"
    "2. summary（75-120字，1-2句话）：客观具体地写清“适用对象 + 核心规则/办事要点或结论”，原文有具体金额、名额、截止日期或办理渠道时尽量写入；禁止空洞套话，禁止逐项罗列空表字段名，禁止把发布日期误写成有效期，禁止用“本文主要介绍”开头；若细则在附件中须点明。\n"
    "3. doc_type_refined（按正文实际性质独立判断，7选1）：\n"
    "   - policy：规章制度、管理办法、实施细则、条例、章程、收费/评定标准；\n"
    "   - guide：办事指南、操作手册、使用指南、办理流程、须知、空白申请表/登记表/审批表模板；\n"
    "   - notice：具体时间节点的事务通知、项目申报、招生/推免/调剂/考核/招聘/采购公告；\n"
    "   - contact：机构简介、领导分工、办公电话、交通路线、联系我们；\n"
    "   - publicity：已产生具体人名、名单、成绩、拟录取、获奖或考评结果的公示；\n"
    "   - seminar：学术讲座、学术报告、学术论坛、学术沙龙、学位论文答辩会；\n"
    "   - news：校园新闻、喜报、党建学习、民主生活会、述职大会、宣讲会、走访调研与活动总结。\n"
    "4. audience（1-3项）：严格从枚举中选择最直接的受众；面向全校师生或未限定特定群体时选“全校通用”。\n"
    "5. topic_tags（2-4个）：简短规范的简体中文主题词（2-6字，禁止英文词）。\n"
    "6. key_facts（0-3条）：原文中明确出现的最关键可核查事实（截止时间、金额、名额、电话、网址、地点或核心条件），没有则返回空数组。\n\n"
    "格式参考示例：\n"
    '{"title_normalized":"华中师范大学全日制普通本科学生学籍管理细则（含休学与复学）",'
    '"summary":"党委学生工作部发布的全日制本科生学籍管理细则，明确入学注册与休复学规定。学生因病或特殊原因可申请休学，一般以一学年为期且累计不超过两学年；休学期间保留学籍，期满前两周须向所在学院提交复学申请。",'
    '"doc_type_refined":"policy","audience":["本科生"],"topic_tags":["学籍管理","休学复学","本科生管理"],'
    '"key_facts":["休学一般以一学年为期，累计不超过两学年","复学须在休学期满前两周向所在学院提交申请"]}'
)

_YEAR_RE = re.compile(r"\b(?:199\d|20[0-3]\d)\b|(?:199\d|20[0-3]\d)(?=[年届级\-—/])")
_PHONE_RE = re.compile(r"(?:0\d{2,3}[-\s]?\d{7,8}|6786\d{4}|1[3-9]\d{9})")
_ROBOTIC_PREFIX = re.compile(
    r"^(?:本文(?:主要)?(?:介绍了|阐述了|规定了|说明了|通知了|发布了|概述了)|"
    r"该(?:文档|通知|文件|办法|指南|附件)(?:主要)?(?:介绍了|规定了|说明了|发布了|用于)|"
    r"根据(?:提供的|上述)?(?:材料|文本|内容)[，,:：]\s*)"
)
_HEADING_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百零\d]+[章节编部分]\s*\S*|[一二三四五六七八九十]+、\S{1,30}|#{1,3}\s+\S{1,35}|\[工作表\s+[^\]]+\])"
)


def build_doc_excerpt(doc: dict, *, max_body_chars: int = 2100) -> str:
    """为长文档构造高信息密度输入摘录：保留头部 + 章节目录 + 尾部（含联系方式/截止日期）。"""
    body = (doc.get("body_clean") or "").strip()
    if len(body) <= max_body_chars:
        body_view = body
    else:
        headings: list[str] = []
        for raw_line in body.splitlines():
            s = raw_line.strip()
            if 2 <= len(s) <= 45 and _HEADING_RE.match(s):
                headings.append(s)
                if len(headings) >= 18:
                    break
        head = body[:1400].rstrip()
        tail = body[-520:].lstrip()
        if headings:
            toc = " / ".join(headings)
            body_view = f"{head}\n\n[长文章节目录：{toc}]\n\n[正文尾部摘录]\n{tail}"
        else:
            body_view = f"{head}\n\n[...中间已省略 {len(body) - 1920} 字...]\n\n{tail}"

    att_names = [a.get("name", "") for a in doc.get("attachments", []) if a.get("name")]
    att_str = "、".join(att_names[:6]) if att_names else "无"
    lines = [
        f"来源机构：{doc.get('source', '')}（主机：{doc.get('host', '')}）",
        f"发布日期：{doc.get('published_date') or '未知'}",
        f"初始类型：{doc.get('doc_type', '')}" + (f"（文件格式：{doc.get('file_kind')}）" if doc.get("file_kind") else ""),
        f"当前标题：{doc.get('title_clean') or doc.get('title_raw', '')}",
    ]
    if doc.get("parent_title"):
        lines.append(f"所属父通知：{doc['parent_title']}")
    if doc.get("doc_type") != "attachment":
        lines.append(f"关联附件（共 {len(doc.get('attachments', []))} 份）：{att_str}")
    lines.append("正文内容：")
    lines.append(body_view)
    return "\n".join(lines)


def build_messages(doc: dict, *, max_body_chars: int = 2100) -> list[dict]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": build_doc_excerpt(doc, max_body_chars=max_body_chars)},
    ]


_FENCED_JSON_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S | re.I)


def validate_enrichment(doc: dict, raw_out: dict) -> tuple[dict, list[str]]:
    """对模型输出执行确定性防幻觉与格式护栏校验，返回 (清洗后结果, 护栏告警列表)。"""
    flags: list[str] = []
    title_clean = doc.get("title_clean") or doc.get("title_raw") or ""
    rule_summary = doc.get("summary") or ""
    evidence_blob = "\n".join([
        doc.get("title_raw") or "",
        title_clean,
        doc.get("published_date") or "",
        doc.get("parent_title") or "",
        (doc.get("body_clean") or "")[:8000],
        " ".join(a.get("name", "") for a in doc.get("attachments", [])),
    ])
    evidence_years = set(_YEAR_RE.findall(evidence_blob))
    evidence_digits = re.sub(r"\D+", "", evidence_blob)

    # 1. 校验 title_normalized（长度、非泛化、无幻觉年份）
    cand_title = re.sub(r"\s+", " ", str(raw_out.get("title_normalized") or "")).strip().strip("《》\"'“”")
    title_ok = True
    if not (5 <= len(cand_title) <= 72) or cand_title in q._GENERIC_TITLES:
        title_ok = False
        flags.append("TITLE_FALLBACK_LENGTH_OR_GENERIC")
    else:
        cand_years = set(_YEAR_RE.findall(cand_title))
        if cand_years - evidence_years:
            title_ok = False
            flags.append("TITLE_FALLBACK_HALLUCINATED_YEAR")
    final_title = cand_title if title_ok else title_clean

    # 2. 校验 summary（去套话前缀、长度检查、电话防编造）
    cand_sum = re.sub(r"\s+", " ", str(raw_out.get("summary") or "")).strip()
    cand_sum = _ROBOTIC_PREFIX.sub("", cand_sum).strip()
    if len(cand_sum) < 25:
        flags.append("SUMMARY_FALLBACK_TOO_SHORT")
        final_summary = rule_summary
    else:
        if len(cand_sum) > 220:
            cand_sum = cand_sum[:218].rstrip("，、,:： ") + "…"
            flags.append("SUMMARY_TRUNCATED")
        for ph in _PHONE_RE.findall(cand_sum):
            if re.sub(r"\D+", "", ph) not in evidence_digits:
                flags.append("HALLUCINATED_PHONE_IN_SUMMARY")
        final_summary = cand_sum

    # 3. 校验 doc_type_refined 与分池复核建议
    dt_ref = str(raw_out.get("doc_type_refined") or "").strip().lower()
    if dt_ref not in VALID_REFINED_TYPES:
        dt_ref = doc.get("semantic_type") or doc.get("doc_type") or "notice"
        if dt_ref == "attachment":
            dt_ref = "notice"
        flags.append("DOC_TYPE_FALLBACK")

    pool_review_suggestion = ""
    if doc.get("knowledge_pool") == "core":
        if dt_ref == "publicity":
            pool_review_suggestion = "suggest_move_to_publicity"
        elif dt_ref == "news":
            pool_review_suggestion = "suggest_move_to_news_archive"
        elif dt_ref == "seminar":
            pool_review_suggestion = "suggest_move_to_academic"

    # 4. 校验 audience / topic_tags / key_facts
    raw_aud = raw_out.get("audience") or []
    audience = []
    for a in raw_aud:
        if isinstance(a, str) and a in VALID_AUDIENCES and a not in audience:
            audience.append(a)
        if len(audience) >= 3:
            break
    if not audience:
        audience = ["全校通用"]

    raw_tags = raw_out.get("topic_tags") or []
    topic_tags = []
    for tg in raw_tags:
        s = re.sub(r"\s+", "", str(tg)).strip("#[]【】")
        if 2 <= len(s) <= 12 and s not in topic_tags:
            topic_tags.append(s)
        if len(topic_tags) >= 5:
            break

    raw_facts = raw_out.get("key_facts") or []
    key_facts = []
    for kf in raw_facts:
        s = re.sub(r"\s+", " ", str(kf)).strip()
        if not (4 <= len(s) <= 100):
            continue
        bad_phone = any(re.sub(r"\D+", "", ph) not in evidence_digits for ph in _PHONE_RE.findall(s))
        if bad_phone:
            flags.append("DROPPED_HALLUCINATED_PHONE_FACT")
            continue
        if s not in key_facts:
            key_facts.append(s)
        if len(key_facts) >= 3:
            break

    cleaned = {
        "title_normalized": final_title,
        "summary": final_summary,
        "doc_type_refined": dt_ref,
        "audience": audience,
        "topic_tags": topic_tags,
        "key_facts": key_facts,
        "pool_review_suggestion": pool_review_suggestion,
    }
    return cleaned, sorted(set(flags))


def _source_fields(doc: dict, model: str) -> dict:
    """即使两个网页正文相同，也必须保留各自的编号、标题、发布机构与来源地址。"""
    return {
        "doc_id": doc["doc_id"],
        "url": doc["url"],
        "content_hash": doc["content_hash"],
        "model": model,
        "source": doc["source"],
        "published_date": doc["published_date"],
        "doc_type_m1": doc["doc_type"],
        "knowledge_pool_m1": doc["knowledge_pool"],
        "title_raw": doc["title_raw"],
        "title_clean": doc["title_clean"],
        "summary_m1": doc["summary"],
    }


def enrichment_record(doc: dict, raw_out: dict, model: str, metrics: dict) -> dict:
    """实时模型和批量结果都先校验内容，再按统一字段写入缓存。"""
    validated, flags = validate_enrichment(doc, raw_out)
    return {
        **_source_fields(doc, model), **validated,
        "guardrail_flags": flags, "reused_from_doc_id": "", "metrics": metrics, "error": "",
    }


def clone_from_hash_match(doc: dict, src_rec: dict) -> dict:
    """复用同 content_hash 文档的推理结果，保留当前文档自身的元信息与溯源指针。"""
    return {
        **_source_fields(doc, src_rec.get("model", "")),
        "title_normalized": src_rec["title_normalized"],
        "summary": src_rec["summary"],
        "doc_type_refined": src_rec["doc_type_refined"],
        "audience": list(src_rec["audience"]),
        "topic_tags": list(src_rec["topic_tags"]),
        "key_facts": list(src_rec["key_facts"]),
        "pool_review_suggestion": src_rec.get("pool_review_suggestion", ""),
        "guardrail_flags": list(src_rec.get("guardrail_flags", [])),
        "reused_from_doc_id": src_rec.get("reused_from_doc_id") or src_rec["doc_id"],
        "metrics": {"elapsed_s": 0.0, "prompt_eval_count": 0, "eval_count": 0},
        "error": "",
    }
