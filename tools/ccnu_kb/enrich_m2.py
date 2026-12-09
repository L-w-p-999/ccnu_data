"""M2 本地 Ollama 语义精加工：核心池标题规范化、结构化简介、受众/主题/要点提取与防幻觉护栏。"""

from __future__ import annotations

import gzip
import json
import os
import random
import re
import subprocess
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
import threading

from ccnu_kb import chunker
from ccnu_selection import quality as q

VALID_REFINED_TYPES = frozenset(("policy", "guide", "notice", "contact", "publicity", "news", "seminar"))
VALID_AUDIENCES = ("全校通用", "本科生", "研究生", "教职工", "院系单位", "校外考生")

ENRICHMENT_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "title_normalized": {"type": "string"},
        "summary": {"type": "string"},
        "doc_type_refined": {
            "type": "string",
            "enum": ["policy", "guide", "notice", "contact", "publicity", "news", "seminar"],
        },
        "audience": {
            "type": "array",
            "items": {"type": "string", "enum": list(VALID_AUDIENCES)},
        },
        "topic_tags": {
            "type": "array",
            "items": {"type": "string"},
        },
        "key_facts": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": [
        "title_normalized",
        "summary",
        "doc_type_refined",
        "audience",
        "topic_tags",
        "key_facts",
    ],
}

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


def _parse_json_object(text: str) -> dict:
    """容错解析模型返回的 JSON 对象（自动剥离偶发的 Markdown 代码块围栏）。"""
    s = (text or "").strip()
    m = _FENCED_JSON_RE.match(s)
    if m:
        s = m.group(1).strip()
    if not s.startswith("{"):
        start = s.find("{")
        end = s.rfind("}")
        if start != -1 and end > start:
            s = s[start : end + 1]
    parsed = json.loads(s)
    if not isinstance(parsed, dict):
        raise json.JSONDecodeError("Expected JSON object", s, 0)
    return parsed


class OpenAICompatClient:
    """纯标准库 OpenAI 兼容云端客户端（支持阿里云百炼 DashScope、DeepSeek、火山方舟等）。"""

    def __init__(
        self,
        *,
        model: str,
        api_base: str,
        api_key: str,
        temperature: float = 0.1,
        max_tokens: int = 640,
        timeout: int = 90,
        disable_thinking: bool | None = None,
    ) -> None:
        self.model = model
        self.api_base = api_base.rstrip("/")
        self._api_key = api_key
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        if disable_thinking is None:
            self.disable_thinking = ("dashscope.aliyuncs.com" in self.api_base) or model.lower().startswith("qwen")
        else:
            self.disable_thinking = disable_thinking

    def check_ready(self) -> list[str]:
        if not self._api_key:
            raise RuntimeError("未检测到 API Key，请先在环境变量中配置后再运行。")
        return [self.model]

    def chat_json(self, messages: list[dict], *, retries: int = 4) -> tuple[dict, dict]:
        payload = {
            "model": self.model,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "response_format": {"type": "json_object"},
            "messages": messages,
        }
        if self.disable_thinking:
            payload["enable_thinking"] = False
        raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        endpoint = self.api_base if self.api_base.endswith("/chat/completions") else f"{self.api_base}/chat/completions"
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            t0 = time.perf_counter()
            try:
                req = urllib.request.Request(
                    endpoint,
                    data=raw_bytes,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {self._api_key}",
                    },
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                elapsed = time.perf_counter() - t0
                content = res["choices"][0]["message"]["content"]
                parsed = _parse_json_object(content)
                usage = res.get("usage") or {}
                cached_tok = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or usage.get("prompt_cache_hit_tokens") or 0)
                metrics = {
                    "elapsed_s": round(elapsed, 3),
                    "prompt_eval_count": int(usage.get("prompt_tokens") or 0),
                    "eval_count": int(usage.get("completion_tokens") or 0),
                    "cached_tokens": cached_tok,
                }
                return parsed, metrics
            except urllib.error.HTTPError as exc:
                last_err = exc
                if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    wait_s = float(retry_after) if (retry_after and retry_after.isdigit()) else min(20.0, 2.0 * (2**attempt))
                    time.sleep(wait_s)
                    continue
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:200]
                except Exception:
                    pass
                raise RuntimeError(f"云端 API HTTP {exc.code}：{detail}")
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, IndexError) as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(min(15.0, 1.5 * (attempt + 1)))
        raise RuntimeError(f"云端 API 调用失败（重试 {retries} 次后）：{last_err}")


class OllamaClient:
    """纯标准库本地 Ollama /api/chat 客户端（支持结构化 JSON Schema 约束与长连接保活）。"""

    def __init__(
        self,
        *,
        model: str = "qwen2.5:7b",
        base_url: str = "http://127.0.0.1:11434",
        temperature: float = 0.1,
        num_ctx: int = 4096,
        num_predict: int = 380,
        keep_alive: str = "15m",
        timeout: int = 180,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.temperature = temperature
        self.num_ctx = num_ctx
        self.num_predict = num_predict
        self.keep_alive = keep_alive
        self.timeout = timeout

    def check_ready(self) -> list[str]:
        with urllib.request.urlopen(f"{self.base_url}/api/tags", timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        models = [m["name"] for m in data.get("models", [])]
        if self.model not in models and f"{self.model}:latest" not in models:
            raise RuntimeError(f"本地 Ollama 未找到模型 {self.model}，当前可用：{models}")
        return models

    def chat_json(self, messages: list[dict], *, retries: int = 2) -> tuple[dict, dict]:
        payload = {
            "model": self.model,
            "stream": False,
            "keep_alive": self.keep_alive,
            "format": ENRICHMENT_JSON_SCHEMA,
            "options": {
                "temperature": self.temperature,
                "num_ctx": self.num_ctx,
                "num_predict": self.num_predict,
            },
            "messages": messages,
        }
        raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            t0 = time.perf_counter()
            try:
                req = urllib.request.Request(
                    f"{self.base_url}/api/chat",
                    data=raw_bytes,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                elapsed = time.perf_counter() - t0
                content = (res.get("message") or {}).get("content", "")
                parsed = json.loads(content)
                metrics = {
                    "elapsed_s": round(elapsed, 3),
                    "prompt_eval_count": int(res.get("prompt_eval_count") or 0),
                    "eval_count": int(res.get("eval_count") or 0),
                }
                return parsed, metrics
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError) as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"Ollama 调用失败（重试 {retries} 次后）：{last_err}")


@contextmanager
def managed_parallel_ollama(
    *,
    model: str,
    num_parallel: int = 4,
    port: int = 11435,
    kv_cache_type: str = "q8_0",
    default_base_url: str = "http://127.0.0.1:11434",
):
    """在独立端口临时拉起开启多槽并发与 FlashAttention 的 Ollama 服务，退出时自动释放显存。"""
    # 先礼貌卸载默认端口上可能常驻显存的模型，避免双份模型抢占 8GB 显存
    try:
        unload_req = urllib.request.Request(
            f"{default_base_url.rstrip('/')}/api/generate",
            data=json.dumps({"model": model, "keep_alive": 0}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(unload_req, timeout=10) as resp:
            resp.read()
        time.sleep(1.5)
    except Exception:
        pass

    host_addr = f"127.0.0.1:{port}"
    base_url = f"http://{host_addr}"
    env = os.environ.copy()
    env["OLLAMA_HOST"] = host_addr
    env["OLLAMA_NUM_PARALLEL"] = str(max(1, int(num_parallel)))
    env["OLLAMA_FLASH_ATTENTION"] = "1"
    if kv_cache_type:
        env["OLLAMA_KV_CACHE_TYPE"] = kv_cache_type

    proc = subprocess.Popen(
        ["ollama", "serve"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        ready = False
        for _ in range(40):
            if proc.poll() is not None:
                raise RuntimeError(f"并发 Ollama 服务提前退出（exit={proc.returncode}）。")
            try:
                with urllib.request.urlopen(f"{base_url}/api/tags", timeout=2) as resp:
                    resp.read()
                    ready = True
                    break
            except Exception:
                time.sleep(0.5)
        if not ready:
            raise RuntimeError(f"并发 Ollama 服务在 {base_url} 启动超时。")
        yield base_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()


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


def select_stratified_sample(docs: list[dict], limit: int, *, seed: int = 20261125) -> list[dict]:
    """按文档类型与权威层级分层抽样（优先纳入泛化标题/典型服务页），供 M2 试跑全面验收。"""
    docs = [doc for doc in docs if doc.get("retrieval_enabled", True)]
    if limit <= 0 or limit >= len(docs):
        return list(docs)

    rng = random.Random(seed)
    chosen: list[dict] = []
    seen: set[str] = set()

    def add_doc(d: dict) -> None:
        if d["doc_id"] not in seen and len(chosen) < limit:
            seen.add(d["doc_id"])
            chosen.append(d)

    # 1. 优先纳入待补全标题文档（最多 5 条）
    needs_title = [d for d in docs if d.get("needs_llm_title")]
    rng.shuffle(needs_title)
    for d in needs_title[: min(5, limit // 10 or 1)]:
        add_doc(d)

    # 2. 按 (doc_type, tier) 分层配额抽取，覆盖政策、指南、联系、通知与附件
    quotas = [
        ("policy", 0.22),
        ("guide", 0.16),
        ("contact", 0.10),
        ("notice", 0.28),
        ("attachment", 0.24),
    ]
    by_type: dict[str, list[dict]] = defaultdict(list)
    for d in docs:
        by_type[d["doc_type"]].append(d)
    for items in by_type.values():
        rng.shuffle(items)

    for dt, frac in quotas:
        target = max(1, int(round(limit * frac)))
        pool = [d for d in by_type.get(dt, []) if d["doc_id"] not in seen]
        # 组内兼顾 Tier 1 和 Tier 2
        t1 = [d for d in pool if d["authority_tier"] == 1]
        t2 = [d for d in pool if d["authority_tier"] != 1]
        half = (target + 1) // 2
        for d in t1[:half] + t2[: target - min(half, len(t1))]:
            add_doc(d)
        # 不足则从同类型补足
        for d in pool:
            if len([x for x in chosen if x["doc_type"] == dt]) >= target:
                break
            add_doc(d)

    # 3. 补足剩余名额
    remaining = [d for d in docs if d["doc_id"] not in seen]
    rng.shuffle(remaining)
    for d in remaining:
        if len(chosen) >= limit:
            break
        add_doc(d)

    return chosen


def load_enrichment_cache(cache_path: Path) -> tuple[dict[tuple[str, str], dict], dict[str, dict]]:
    """加载已完成的断点续跑缓存：同时返回 (doc_id, content_hash) 精确索引与 content_hash 去重索引。"""
    by_key: dict[tuple[str, str], dict] = {}
    by_hash: dict[str, dict] = {}
    if not cache_path.exists():
        return by_key, by_hash
    with cache_path.open(encoding="utf-8") as handle:
        for line in handle:
            s = line.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except json.JSONDecodeError:
                continue
            did = rec.get("doc_id", "")
            chash = rec.get("content_hash", "")
            if did and chash and not rec.get("error"):
                by_key[(did, chash)] = rec
                by_hash.setdefault(chash, rec)
    return by_key, by_hash


def seed_shared_cache(target_cache: Path, seed_paths: list[Path]) -> dict:
    """将历史 M2 缓存无损合并进跨版本共享缓存（按 (doc_id, content_hash) 严格去重，绝不重复写入）。"""
    target_cache.parent.mkdir(parents=True, exist_ok=True)
    existing_keys, _ = load_enrichment_cache(target_cache)
    merged = 0
    scanned_files: list[str] = []

    with target_cache.open("a", encoding="utf-8", newline="\n") as out_f:
        for sp in seed_paths:
            if not sp.exists() or sp.resolve() == target_cache.resolve():
                continue
            scanned_files.append(str(sp))
            src_by_key, _ = load_enrichment_cache(sp)
            for key, rec in src_by_key.items():
                if key in existing_keys:
                    continue
                out_f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
                existing_keys[key] = rec
                merged += 1
        if merged:
            out_f.flush()

    return {
        "target_cache": str(target_cache),
        "seed_files_scanned": scanned_files,
        "newly_merged": merged,
        "total_cached_keys": len(existing_keys),
    }


def _clone_from_hash_match(doc: dict, src_rec: dict) -> dict:
    """复用同 content_hash 文档的推理结果，保留当前文档自身的元信息与溯源指针。"""
    return {
        "doc_id": doc["doc_id"],
        "url": doc["url"],
        "content_hash": doc["content_hash"],
        "model": src_rec.get("model", ""),
        "source": doc["source"],
        "published_date": doc["published_date"],
        "doc_type_m1": doc["doc_type"],
        "knowledge_pool_m1": doc["knowledge_pool"],
        "title_raw": doc["title_raw"],
        "title_clean": doc["title_clean"],
        "summary_m1": doc["summary"],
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


def run_enrichment(
    docs: list[dict],
    cache_path: Path,
    client,
    *,
    workers: int = 1,
    max_body_chars: int = 2100,
    progress_every: int = 25,
) -> tuple[list[dict], dict]:
    """执行 Ollama 精加工（支持多线程并发、断点续传、同内容哈希去重复用与实时落盘）。"""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_by_key, cache_by_hash = load_enrichment_cache(cache_path)
    worker_count = max(1, int(workers))

    results_by_idx: dict[int, dict] = {}
    pending_by_hash: dict[str, list[tuple[int, dict]]] = defaultdict(list)
    cached_hits = 0
    dedup_reused = 0
    fresh_runs = 0
    errors = 0
    guardrail_counts: Counter = Counter()
    reclass_counts: Counter = Counter()
    latencies: list[float] = []
    total_eval_tokens = 0
    seen_input_doc_ids: set[str] = set()
    unique_docs: list[dict] = []

    # 入口按 doc_id 去重；仅供溯源的父页保留规则数据，无需调用模型。
    for doc in docs:
        if not doc.get("retrieval_enabled", True) or doc["doc_id"] in seen_input_doc_ids:
            continue
        seen_input_doc_ids.add(doc["doc_id"])
        unique_docs.append(doc)

    # 先按 (doc_id, content_hash) 命中历史缓存；同 content_hash 已有缓存的直接复用并落盘
    reused_from_prior_hash: list[tuple[int, dict, dict]] = []
    for idx, doc in enumerate(unique_docs):
        key = (doc["doc_id"], doc["content_hash"])
        if key in cache_by_key:
            rec = cache_by_key[key]
            results_by_idx[idx] = rec
            cached_hits += 1
            for fl in rec.get("guardrail_flags", ()):
                guardrail_counts[fl] += 1
            if rec.get("pool_review_suggestion"):
                reclass_counts[rec["pool_review_suggestion"]] += 1
        elif doc["content_hash"] in cache_by_hash:
            reused_from_prior_hash.append((idx, doc, cache_by_hash[doc["content_hash"]]))
        else:
            pending_by_hash[doc["content_hash"]].append((idx, doc))

    pending_groups: list[list[tuple[int, dict]]] = list(pending_by_hash.values())
    wall_start = time.perf_counter()
    lock = threading.Lock()
    done_total = cached_hits

    def process_one(doc: dict) -> dict:
        try:
            raw_out, metrics = client.chat_json(build_messages(doc, max_body_chars=max_body_chars))
            validated, gflags = validate_enrichment(doc, raw_out)
            return {
                "doc_id": doc["doc_id"],
                "url": doc["url"],
                "content_hash": doc["content_hash"],
                "model": client.model,
                "source": doc["source"],
                "published_date": doc["published_date"],
                "doc_type_m1": doc["doc_type"],
                "knowledge_pool_m1": doc["knowledge_pool"],
                "title_raw": doc["title_raw"],
                "title_clean": doc["title_clean"],
                "summary_m1": doc["summary"],
                **validated,
                "guardrail_flags": gflags,
                "reused_from_doc_id": "",
                "metrics": metrics,
                "error": "",
            }
        except Exception as exc:
            return {
                "doc_id": doc["doc_id"],
                "url": doc["url"],
                "content_hash": doc["content_hash"],
                "model": client.model,
                "error": str(exc),
            }

    total_target = len(unique_docs)
    total_unique_infer = len(pending_groups)

    with cache_path.open("a", encoding="utf-8", newline="\n") as out_f:
        for idx, doc, src_rec in reused_from_prior_hash:
            cloned = _clone_from_hash_match(doc, src_rec)
            results_by_idx[idx] = cloned
            dedup_reused += 1
            done_total += 1
            for fl in cloned.get("guardrail_flags", ()):
                guardrail_counts[fl] += 1
            if cloned.get("pool_review_suggestion"):
                reclass_counts[cloned["pool_review_suggestion"]] += 1
            out_f.write(json.dumps(cloned, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
            cache_by_key[(doc["doc_id"], doc["content_hash"])] = cloned
        if reused_from_prior_hash:
            out_f.flush()

        def record_group_done(group: list[tuple[int, dict]], rep_rec: dict) -> None:
            nonlocal fresh_runs, dedup_reused, errors, total_eval_tokens, done_total
            with lock:
                rep_idx, rep_doc = group[0]
                if rep_rec.get("error"):
                    for g_idx, g_doc in group:
                        results_by_idx[g_idx] = {**rep_rec, "doc_id": g_doc["doc_id"], "url": g_doc["url"]}
                        errors += 1
                        done_total += 1
                else:
                    results_by_idx[rep_idx] = rep_rec
                    fresh_runs += 1
                    done_total += 1
                    latencies.append(rep_rec["metrics"]["elapsed_s"])
                    total_eval_tokens += rep_rec["metrics"]["eval_count"]
                    for fl in rep_rec.get("guardrail_flags", ()):
                        guardrail_counts[fl] += 1
                    if rep_rec.get("pool_review_suggestion"):
                        reclass_counts[rep_rec["pool_review_suggestion"]] += 1
                    out_f.write(json.dumps(rep_rec, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
                    cache_by_key[(rep_doc["doc_id"], rep_doc["content_hash"])] = rep_rec
                    cache_by_hash[rep_doc["content_hash"]] = rep_rec

                    # 同 content_hash 副本直接复用，无需重复推理
                    for dup_idx, dup_doc in group[1:]:
                        cloned = _clone_from_hash_match(dup_doc, rep_rec)
                        results_by_idx[dup_idx] = cloned
                        dedup_reused += 1
                        done_total += 1
                        for fl in cloned.get("guardrail_flags", ()):
                            guardrail_counts[fl] += 1
                        if cloned.get("pool_review_suggestion"):
                            reclass_counts[cloned["pool_review_suggestion"]] += 1
                        out_f.write(json.dumps(cloned, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
                        cache_by_key[(dup_doc["doc_id"], dup_doc["content_hash"])] = cloned
                    out_f.flush()

                if progress_every and (fresh_runs % progress_every == 0 or fresh_runs == total_unique_infer):
                    wall_so_far = time.perf_counter() - wall_start
                    eff_s = wall_so_far / max(fresh_runs, 1)
                    rem_s = eff_s * max(total_unique_infer - fresh_runs, 0)
                    print(
                        f"[M2] 进度 {done_total}/{total_target}（唯一推理 {fresh_runs}/{total_unique_infer} | "
                        f"去重复用 {dedup_reused} | 断点缓存 {cached_hits} | 失败 {errors} | "
                        f"吞吐 {eff_s:.2f}s/篇 | 预计剩余 {rem_s/60:.1f} 分钟）",
                        flush=True,
                    )

        if worker_count == 1 or len(pending_groups) <= 1:
            for group in pending_groups:
                record_group_done(group, process_one(group[0][1]))
        else:
            # 先单请求预热首篇，确保模型加载入显存后再满并发推流
            first_group = pending_groups[0]
            record_group_done(first_group, process_one(first_group[0][1]))
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                fut_map = {pool.submit(process_one, grp[0][1]): grp for grp in pending_groups[1:]}
                for fut in as_completed(fut_map):
                    record_group_done(fut_map[fut], fut.result())

    wall_total = round(time.perf_counter() - wall_start, 3)
    results = [results_by_idx[i] for i in range(total_target)]
    avg_latency = round(sum(latencies) / len(latencies), 3) if latencies else 0.0
    p50_latency = round(sorted(latencies)[len(latencies) // 2], 3) if latencies else 0.0
    effective_s_per_doc = round(wall_total / fresh_runs, 3) if fresh_runs else 0.0
    stats = {
        "requested": total_target,
        "succeeded": total_target - errors,
        "fresh_runs": fresh_runs,
        "dedup_reused": dedup_reused,
        "cached_hits": cached_hits,
        "errors": errors,
        "model": client.model,
        "workers": worker_count,
        "wall_seconds": wall_total,
        "effective_s_per_doc": effective_s_per_doc,
        "avg_latency_s": avg_latency,
        "p50_latency_s": p50_latency,
        "total_eval_tokens": total_eval_tokens,
        "guardrail_counts": dict(guardrail_counts.most_common()),
        "pool_review_suggestions": dict(reclass_counts.most_common()),
    }
    return results, stats


def export_enriched_corpus(
    m1_dir: Path,
    cache_path: Path,
    out_dir: Path,
    *,
    model: str,
) -> dict:
    """将缓存中已完成的 M2 精加工字段合并回 M1 全库，导出升级版 documents/chunks 与 topics_catalog。"""
    cache, _ = load_enrichment_cache(cache_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    docs_out = out_dir / "documents.jsonl.gz"
    chunks_out = out_dir / "chunks.jsonl.gz"

    enriched_docs = 0
    total_docs = 0
    total_chunks = 0
    topic_counter: Counter = Counter()
    audience_counter: Counter = Counter()
    doc_type_refined_counter: Counter = Counter()
    pool_review_counter: Counter = Counter()
    topic_samples: dict[str, list[dict]] = defaultdict(list)

    all_docs: list[dict] = []
    reference_parents = 0
    with gzip.open(m1_dir / "documents.jsonl.gz", "rt", encoding="utf-8") as handle:
        for line in handle:
            doc = json.loads(line)
            if not doc.get("retrieval_enabled", True):
                # 保留父页规则摘要和双向关系，模型覆盖率按可检索文档计算。
                reference_parents += 1
                doc.update(doc_type_refined=doc["semantic_type"], audience=[], topic_tags=[], key_facts=[])
                all_docs.append(doc)
                continue
            total_docs += 1
            rec = cache.get((doc["doc_id"], doc["content_hash"]))
            if rec:
                enriched_docs += 1
                model_used = str(rec.get("model") or model)
                source_prefix = "ollama" if ":" in model_used else "llm"
                doc["title_normalized"] = rec["title_normalized"]
                doc["summary"] = rec["summary"]
                doc["summary_source"] = f"{source_prefix}:{model_used}"
                doc["doc_type_refined"] = rec["doc_type_refined"]
                doc["audience"] = rec["audience"]
                doc["topic_tags"] = rec["topic_tags"]
                doc["key_facts"] = rec["key_facts"]
                doc["pool_review_suggestion"] = rec.get("pool_review_suggestion", "")
                doc["m2_guardrail_flags"] = rec.get("guardrail_flags", [])
                doc_type_refined_counter[rec["doc_type_refined"]] += 1
                if doc["pool_review_suggestion"]:
                    pool_review_counter[doc["pool_review_suggestion"]] += 1
                for tg in rec["topic_tags"]:
                    topic_counter[tg] += 1
                    if len(topic_samples[tg]) < 5:
                        topic_samples[tg].append({
                            "doc_id": doc["doc_id"],
                            "title": doc["title_normalized"],
                            "source": doc["source"],
                            "published_date": doc["published_date"],
                        })
                for aud in rec["audience"]:
                    audience_counter[aud] += 1
            else:
                doc.setdefault("doc_type_refined", doc["semantic_type"])
                doc.setdefault("audience", [])
                doc.setdefault("topic_tags", [])
                doc.setdefault("key_facts", [])
                doc.setdefault("pool_review_suggestion", "")
                doc.setdefault("m2_guardrail_flags", [])
                doc_type_refined_counter[doc["doc_type_refined"]] += 1
            all_docs.append(doc)

    with docs_out.open("wb") as raw_f, gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0, compresslevel=6) as gz:
        for doc in all_docs:
            gz.write((json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"))

    with chunks_out.open("wb") as raw_f, gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0, compresslevel=6) as gz:
        for doc in all_docs:
            tags_suffix = (" | 主题：" + "、".join(doc["topic_tags"])) if doc.get("topic_tags") else ""
            for ch in chunker.chunk_document(doc):
                if tags_suffix:
                    header, _, body = ch["embed_text"].partition("\n")
                    if header.endswith("]"):
                        ch["embed_text"] = header[:-1] + tags_suffix + "]\n" + body
                ch["topic_tags"] = doc.get("topic_tags", [])
                ch["audience"] = doc.get("audience", [])
                gz.write((json.dumps(ch, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"))
                total_chunks += 1

    cat_dir = out_dir / "kb_catalog"
    cat_dir.mkdir(parents=True, exist_ok=True)
    m1_cat_dir = m1_dir / "kb_catalog"
    for static_name in ("sources_catalog.json", "coverage_gaps.json"):
        src_file = m1_cat_dir / static_name
        if src_file.exists():
            (cat_dir / static_name).write_bytes(src_file.read_bytes())

    topics_catalog = {
        "schema_version": 1,
        "stage": "M2",
        "model": model,
        "enriched_docs": enriched_docs,
        "total_docs": total_docs,
        "reference_parents": reference_parents,
        "audience_counts": dict(audience_counter.most_common()),
        "top_topics": [
            {"topic": tg, "count": cnt, "samples": topic_samples[tg]}
            for tg, cnt in topic_counter.most_common(120)
        ],
    }
    (cat_dir / "topics_catalog.json").write_text(
        json.dumps(topics_catalog, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    m1_manifest_path = m1_cat_dir / "kb_manifest.json"
    if m1_manifest_path.exists():
        manifest = json.loads(m1_manifest_path.read_text(encoding="utf-8"))
        manifest["stage"] = "M2"
        manifest["description"] = (
            "华中师范大学 Agentic 知识库数据层（M2：全库语义规范化标题/简介/受众/主题词/关键事实 + 四池分层 + 附件双向关联 + 版本链 + 上下文切块）。"
        )
        manifest["m2_enrichment"] = {
            "model": model,
            "enriched_docs": enriched_docs,
            "total_docs": total_docs,
            "reference_parents": reference_parents,
            "coverage_pct": round(100.0 * enriched_docs / total_docs, 3) if total_docs else 0.0,
            "unique_topics": len(topic_counter),
            "audience_counts": dict(audience_counter.most_common()),
            "doc_type_refined_counts": dict(doc_type_refined_counter.most_common()),
            "pool_review_suggestions": dict(pool_review_counter.most_common()),
        }
        for tool_spec in manifest.get("recommended_agent_tools", []):
            if tool_spec.get("tool") == "get_kb_map":
                sfiles = list(tool_spec.get("source_files", []))
                if "kb_catalog/topics_catalog.json" not in sfiles:
                    sfiles.append("kb_catalog/topics_catalog.json")
                tool_spec["source_files"] = sfiles
        (cat_dir / "kb_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    return {
        "total_docs": total_docs + reference_parents,
        "reference_parents": reference_parents,
        "enriched_docs": enriched_docs,
        "total_chunks": total_chunks,
        "unique_topics": len(topic_counter),
    }


def export_batch_jsonl(
    docs: list[dict],
    cache_path: Path,
    batch_dir: Path,
    *,
    model: str = "qwen-turbo",
    max_body_chars: int = 2100,
    max_lines_per_file: int = 40000,
    temperature: float = 0.1,
    max_tokens: int = 640,
    disable_thinking: bool = True,
) -> dict:
    """导出兼容阿里云百炼 Batch API（5折离线推理）的分片 JSONL 文件，自动跳过缓存并按 content_hash 去重。"""
    cache_by_key, cache_by_hash = load_enrichment_cache(cache_path)
    batch_dir.mkdir(parents=True, exist_ok=True)

    seen_doc_ids: set[str] = set()
    seen_hashes: set[str] = set()
    to_export: list[dict] = []
    skipped_cached = 0
    skipped_dup_hash = 0

    for doc in docs:
        # 独立 Batch 入口也可能收到全部 M1 文档，在提交前统一跳过溯源父页。
        if not doc.get("retrieval_enabled", True):
            continue
        did = doc["doc_id"]
        chash = doc["content_hash"]
        if did in seen_doc_ids:
            continue
        seen_doc_ids.add(did)
        if (did, chash) in cache_by_key or chash in cache_by_hash:
            skipped_cached += 1
            continue
        if chash in seen_hashes:
            skipped_dup_hash += 1
            continue
        seen_hashes.add(chash)
        to_export.append(doc)

    files_written: list[str] = []
    shard_size = max(1, int(max_lines_per_file))
    for part_idx, start in enumerate(range(0, len(to_export), shard_size), 1):
        chunk = to_export[start : start + shard_size]
        part_path = batch_dir / f"batch_part_{part_idx:03d}.jsonl"
        with part_path.open("w", encoding="utf-8", newline="\n") as out_f:
            for doc in chunk:
                body_obj = {
                    "model": model,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    "response_format": {"type": "json_object"},
                    "messages": build_messages(doc, max_body_chars=max_body_chars),
                }
                if disable_thinking and model.lower().startswith("qwen"):
                    body_obj["enable_thinking"] = False
                row = {
                    "custom_id": f"{doc['doc_id']}|{doc['content_hash']}",
                    "method": "POST",
                    "url": "/v1/chat/completions",
                    "body": body_obj,
                }
                out_f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        files_written.append(part_path.name)

    manifest = {
        "model": model,
        "max_body_chars": max_body_chars,
        "max_lines_per_file": shard_size,
        "input_docs": len(seen_doc_ids),
        "skipped_already_cached": skipped_cached,
        "skipped_duplicate_content_hash": skipped_dup_hash,
        "exported_unique_requests": len(to_export),
        "files": files_written,
    }
    (batch_dir / "batch_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return manifest


def import_batch_results(
    docs: list[dict],
    cache_path: Path,
    result_files: list[Path],
    *,
    default_model: str = "qwen-turbo",
) -> dict:
    """导入阿里云百炼/OpenAI Batch 返回的结果 JSONL，过防幻觉护栏并自动克隆到同 content_hash 副本。"""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_by_key, cache_by_hash = load_enrichment_cache(cache_path)

    docs_by_id: dict[str, dict] = {}
    docs_by_hash: dict[str, list[dict]] = defaultdict(list)
    for d in docs:
        if d["doc_id"] not in docs_by_id:
            docs_by_id[d["doc_id"]] = d
            docs_by_hash[d["content_hash"]].append(d)

    imported_fresh = 0
    cloned_dups = 0
    skipped_cached = 0
    errors = 0
    guardrail_counts: Counter = Counter()
    total_prompt_tokens = 0
    total_completion_tokens = 0

    with cache_path.open("a", encoding="utf-8", newline="\n") as out_f:
        for rf in result_files:
            with rf.open(encoding="utf-8") as handle:
                for line in handle:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        item = json.loads(s)
                        cid = str(item.get("custom_id") or "")
                        did, _, chash = cid.partition("|")
                        doc = docs_by_id.get(did)
                        if doc is None or (chash and doc["content_hash"] != chash):
                            errors += 1
                            continue
                        if (did, doc["content_hash"]) in cache_by_key:
                            skipped_cached += 1
                            continue
                        if item.get("error"):
                            errors += 1
                            continue
                        body = (item.get("response") or {}).get("body") or {}
                        content = body["choices"][0]["message"]["content"]
                        raw_out = _parse_json_object(content)
                        usage = body.get("usage") or {}
                        p_tok = int(usage.get("prompt_tokens") or 0)
                        c_tok = int(usage.get("completion_tokens") or 0)
                        total_prompt_tokens += p_tok
                        total_completion_tokens += c_tok
                        model_used = body.get("model") or default_model
                        validated, gflags = validate_enrichment(doc, raw_out)
                        rec = {
                            "doc_id": doc["doc_id"],
                            "url": doc["url"],
                            "content_hash": doc["content_hash"],
                            "model": model_used,
                            "source": doc["source"],
                            "published_date": doc["published_date"],
                            "doc_type_m1": doc["doc_type"],
                            "knowledge_pool_m1": doc["knowledge_pool"],
                            "title_raw": doc["title_raw"],
                            "title_clean": doc["title_clean"],
                            "summary_m1": doc["summary"],
                            **validated,
                            "guardrail_flags": gflags,
                            "reused_from_doc_id": "",
                            "metrics": {"elapsed_s": 0.0, "prompt_eval_count": p_tok, "eval_count": c_tok},
                            "error": "",
                        }
                        out_f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
                        cache_by_key[(doc["doc_id"], doc["content_hash"])] = rec
                        cache_by_hash[doc["content_hash"]] = rec
                        imported_fresh += 1
                        for fl in gflags:
                            guardrail_counts[fl] += 1

                        # 自动回填所有同 content_hash 副本
                        for dup_doc in docs_by_hash.get(doc["content_hash"], []):
                            if (dup_doc["doc_id"], dup_doc["content_hash"]) in cache_by_key:
                                continue
                            cloned = _clone_from_hash_match(dup_doc, rec)
                            out_f.write(json.dumps(cloned, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
                            cache_by_key[(dup_doc["doc_id"], dup_doc["content_hash"])] = cloned
                            cloned_dups += 1
                    except Exception:
                        errors += 1
        out_f.flush()

    return {
        "result_files": [str(p) for p in result_files],
        "imported_fresh": imported_fresh,
        "cloned_dups": cloned_dups,
        "skipped_cached": skipped_cached,
        "errors": errors,
        "total_prompt_tokens": total_prompt_tokens,
        "total_completion_tokens": total_completion_tokens,
        "guardrail_counts": dict(guardrail_counts.most_common()),
    }


def render_pilot_report(results: list[dict], stats: dict, *, total_core_docs: int) -> str:
    """生成便于人工逐条抽检的 M2 试跑质量对照报告。"""
    ok_items = [r for r in results if not r.get("error")]
    eff_s = stats.get("effective_s_per_doc") or stats["avg_latency_s"]
    eta_hours = (eff_s * total_core_docs) / 3600.0 if eff_s > 0 else 0.0

    lines = [
        "# 华师知识库 M2 本地 Ollama 语义精加工试跑报告",
        "",
        f"- **本地模型**：`{stats['model']}`（并发 workers={stats.get('workers', 1)}）",
        f"- **处理规模**：请求 {stats['requested']:,} 篇（成功 {stats['succeeded']:,} / 唯一推理 {stats['fresh_runs']:,} / 同内容去重复用 {stats.get('dedup_reused', 0):,} / 断点续传缓存 {stats['cached_hits']:,} / 失败 {stats['errors']:,}）",
        f"- **推理吞吐**：吞吐均耗 **{eff_s:.2f} 秒/篇**（单请求均值 {stats['avg_latency_s']:.2f} 秒 / 中位 {stats['p50_latency_s']:.2f} 秒，总生成 {stats['total_eval_tokens']:,} tokens）",
        f"- **全量 `core` 池（{total_core_docs:,} 篇）预计耗时**：约 **{eta_hours:.1f} 小时**（支持随时中断、按 `doc_id + content_hash` 断点续跑）",
        "",
        "## 一、护栏拦截与分池复核统计",
        "",
        f"- **防幻觉/格式护栏触发**：`{json.dumps(stats['guardrail_counts'], ensure_ascii=False) if stats['guardrail_counts'] else '无（全部一次通过）'}`",
        f"- **模型建议调整分池的疑似误入页**：`{json.dumps(stats['pool_review_suggestions'], ensure_ascii=False) if stats['pool_review_suggestions'] else '无'}`",
        "",
        f"## 二、结果抽样对照（展示前 {min(len(ok_items), 100)} 条，M1 规则基线 vs M2 本地大模型）",
        "",
    ]

    for i, r in enumerate(ok_items[:100], 1):
        changed = "✏️ 已优化" if r["title_normalized"] != r["title_clean"] else "✓ 保持原意"
        reclass = f" · ⚠️ `{r['pool_review_suggestion']}`" if r.get("pool_review_suggestion") else ""
        gflag = f" · 护栏 `{','.join(r['guardrail_flags'])}`" if r.get("guardrail_flags") else ""
        lines.extend([
            f"### {i}. [{r['doc_type_m1']} → {r['doc_type_refined']}] {r['source']}（{r['published_date'] or '未知日期'}）{reclass}{gflag}",
            f"- **链接**：<{r['url']}>",
            f"- **M1 标题**：{r['title_clean']}",
            f"- **M2 标题（{changed}）**：**{r['title_normalized']}**",
            f"- **M1 规则简介**：{r['summary_m1']}",
            f"- **M2 模型简介**：{r['summary']}",
            f"- **受众 / 主题词**：{'、'.join(r['audience'])} ｜ {' / '.join(r['topic_tags'])}",
        ])
        if r.get("key_facts"):
            lines.append(f"- **关键事实**：{'；'.join(r['key_facts'])}")
        lines.append("")

    return "\n".join(lines) + "\n"
