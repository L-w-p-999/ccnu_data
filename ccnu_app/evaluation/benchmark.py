"""M3 自动化验收、黄金评测基准集生成、审计报告与下游交接契约渲染模块。"""

from __future__ import annotations

import gzip
import json
import random
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from ccnu_app.core.artifacts import sha256_file
from ccnu_app.models import VALID_POOLS
from ccnu_app.storage.cache import SqlCache


def _extract_distinctive_snippet(doc: dict, max_len: int = 80) -> str:
    """从文档正文中挑选一段不在标题里出现的可定位证据短句，便于离线检索核验。"""
    title = (doc.get("title_normalized") or doc.get("title_clean") or "").lower()
    body = doc.get("body_clean") or ""
    candidates = [s.strip() for s in re.split(r"[\n。！？；;]", body) if 14 <= len(s.strip()) <= max_len]
    for s in candidates:
        if s.lower() not in title and not s.startswith(("http", "|", "---", "#")):
            return s
    return (body.strip()[:max_len]).replace("\n", " ")


def _extract_deep_attachment_keyword(att_doc: dict) -> str:
    """从附件正文中提取一个不出现在标题与父标题中的显著业务短语（用于检验“搜附件正文找原件”）。"""
    title_blob = (
        (att_doc.get("title_normalized") or "")
        + " "
        + (att_doc.get("title_clean") or "")
        + " "
        + (att_doc.get("parent_title") or "")
    )
    body = att_doc.get("body_clean") or ""
    # 优先从 key_facts 或正文中文业务短语挑选
    for kf in att_doc.get("key_facts") or []:
        for m in re.findall(r"[\u4e00-\u9fff]{4,10}", str(kf)):
            if m not in title_blob:
                return m
    for m in re.findall(r"[\u4e00-\u9fff]{4,8}", body[:1600]):
        if m not in title_blob and not any(sw in m for sw in ("华中师范", "附件", "表格", "如下", "规定", "按照")):
            return m
    return ""


def generate_golden_benchmark(
    delivery_dir: Path,
    out_dir: Path | None = None,
    *,
    seed: int = 20261126,
    target_count: int = 60,
) -> dict:
    """基于交付语料确定性构造 M3 华师 Agentic 检索黄金评测集（6 大场景，含标准 doc_id 与证据约束）。"""
    rng = random.Random(seed)
    eval_dir = out_dir or (delivery_dir / "eval")
    eval_dir.mkdir(parents=True, exist_ok=True)

    if target_count < 1:
        raise ValueError("评测题数必须大于零")
    # 只保留检查标准答案所需的元数据，避免重复持有所有正文。
    eligible: dict[str, tuple[str, str]] = {}
    core_policy_guide: list[dict] = []
    att_with_parent: list[dict] = []
    series_groups: dict[str, list[dict]] = defaultdict(list)
    publicity_docs: list[dict] = []
    academic_docs: list[dict] = []
    news_docs: list[dict] = []

    with gzip.open(delivery_dir / "documents.jsonl.gz", "rt", encoding="utf-8") as handle:
        for line in handle:
            d = json.loads(line)
            if not d.get("retrieval_enabled", True):
                continue
            pool = d.get("knowledge_pool", "")
            visibility = d["visibility"]
            eligible[d["doc_id"]] = (pool, visibility)
            # 大型归档池不参与版本链或附件抽样时，只需标题、来源和证据片段。
            # 及时释放富媒体正文与标签，避免同时在内存中保留十几万份完整文档。
            if pool in {"academic", "news_archive", "publicity"} and not d.get("series_id"):
                d = {field: d.get(field) for field in (
                    "doc_id", "source", "title_normalized", "title_clean", "visibility",
                )} | {"body_clean": (d.get("body_clean") or "")[:1600]}
            dt = d.get("doc_type_refined") or d.get("doc_type")
            if pool == "core" and visibility == "public" and dt in ("policy", "guide", "contact") and len(d.get("body_clean") or "") >= 40:
                core_policy_guide.append(d)
            if (
                d.get("doc_type") == "attachment"
                and visibility in ("public", "project")
                and d.get("parent_doc_id")
                and len(d.get("body_clean") or "") >= 40
                and pool == "core"
            ):
                att_with_parent.append(d)
            if d.get("series_id") and int(d.get("series_size") or 0) >= 2:
                series_groups[d["series_id"]].append(d)
            if pool == "publicity" and len(d.get("body_clean") or "") >= 40:
                publicity_docs.append(d)
            if pool == "academic" and len(d.get("body_clean") or "") >= 40:
                academic_docs.append(d)
            if pool == "news_archive" and len(d.get("body_clean") or "") >= 40:
                news_docs.append(d)

    gaps_cat = json.loads((delivery_dir / "kb_catalog/coverage_gaps.json").read_text(encoding="utf-8"))

    # 按比例分配 6 大评测维度配额
    scale = max(0.2, target_count / 60.0)
    q_core = max(1, round(15 * scale))
    q_att = max(1, round(12 * scale))
    q_series = max(1, round(10 * scale))
    q_pub = max(1, round(8 * scale))
    q_acad = max(1, round(8 * scale))
    q_gap = max(1, target_count - (q_core + q_att + q_series + q_pub + q_acad))

    # 盲区只能来自当批目录。每个站点至多一题，缺额优先分给公开政策题。
    gaps = {}
    for item in gaps_cat.get("thin_key_service_hosts", []):
        host = item.get("host")
        if host:
            gaps[host] = (item.get("name") or host, f"仅收录 {item.get('crawled_webpages', 0)} 篇网页")
    for item in gaps_cat.get("paused_hosts", []):
        host = item.get("host")
        if host:
            org = item.get("source") or gaps.get(host, (host, ""))[0]
            gaps[host] = (org, item.get("status") or item.get("reason") or "采集受限")
    q_core += max(0, q_gap - len(gaps))

    cases: list[dict] = []
    case_idx = 0

    def next_id(prefix: str) -> str:
        nonlocal case_idx
        case_idx += 1
        return f"EVAL-{prefix}-{case_idx:03d}"

    # 1. Core 制度 / 办事指南 / 联系权威召回（优先 Tier 1，分散来源）
    rng.shuffle(core_policy_guide)
    core_policy_guide.sort(key=lambda x: (int(x.get("authority_tier") or 3), 0 if x.get("key_facts") else 1))
    seen_src: set[str] = set()
    picked_core: list[dict] = []
    for d in core_policy_guide:
        if len(picked_core) >= q_core:
            break
        if d["source"] not in seen_src or len(picked_core) >= q_core // 2:
            seen_src.add(d["source"])
            picked_core.append(d)
    # 来源不足时用剩余的合格公开文档补足，避免单站语料被多样性规则误删。
    picked_ids = {d["doc_id"] for d in picked_core}
    if len(picked_core) < q_core:
        picked_core.extend([d for d in core_policy_guide if d["doc_id"] not in picked_ids][:q_core - len(picked_core)])
    for d in picked_core:
        title = d.get("title_normalized") or d["title_clean"]
        dt = d.get("doc_type_refined") or d["doc_type"]
        if dt == "contact":
            query = f"华中师范大学{d['source']}的联系方式或办公信息是什么？（参考：{title[:28]}）"
        elif dt == "guide":
            query = f"华师关于“{title[:34]}”的具体办理流程或要求是什么？"
        else:
            query = f"华中师范大学《{title[:36]}》的主要规定有哪些？"
        cases.append({
            "case_id": next_id("CORE"),
            "category": "core_policy_guide",
            "query": query,
            "expected_pool": "core",
            "expected_doc_ids": [d["doc_id"]],
            "expected_source": d["source"],
            "expected_authority_tier": d.get("authority_tier"),
            "required_visibility_filter": ["public"],
            "evidence_snippet": _extract_distinctive_snippet(d),
            "key_facts_reference": d.get("key_facts", []),
            "acceptance_rule": "Top-5 召回命中 expected_doc_ids，且优先匹配 authority_tier 更高的校/院权威文档。",
        })

    # 2. 附件正文深层命中 + 父通知回溯（技术方案核心用例）
    rng.shuffle(att_with_parent)
    picked_att = 0
    for d in att_with_parent:
        if picked_att >= q_att:
            break
        kw = _extract_deep_attachment_keyword(d)
        if not kw:
            continue
        picked_att += 1
        cases.append({
            "case_id": next_id("ATT"),
            "category": "attachment_deep_content",
            "query": f"在{d['source']}发布的文件或附件里，关于“{kw}”的具体内容和所属通知是什么？",
            "expected_pool": "core",
            "expected_doc_ids": [d["doc_id"]],
            "expected_parent_doc_id": d.get("parent_doc_id", ""),
            "expected_parent_title": d.get("parent_title", ""),
            "deep_body_keyword": kw,
            "required_visibility_filter": ["public", "project"],
            "evidence_snippet": _extract_distinctive_snippet(d),
            "acceptance_rule": "不提供附件文件名，仅凭附件内部关键词在 Top-5 召回附件，并通过 get_doc_relations 追溯到 expected_parent_doc_id。",
        })

    # 3. 跨年版本链时效性验证（必须返回最新版，不返回旧版）
    series_candidates = []
    for sid, items in series_groups.items():
        # 历史交付可能将同一年度内多个版本都标为最新，以版本链指定的唯一 ID 为准。
        latest = [x for x in items if x.get("is_latest_in_series") and x.get("knowledge_pool") == "core"
                  and (not x.get("latest_in_series_doc_id") or x["latest_in_series_doc_id"] == x["doc_id"])]
        older = [x for x in items if latest and x["doc_id"] != latest[0]["doc_id"]]
        if latest and older:
            series_candidates.append((sid, latest[0], older))
    rng.shuffle(series_candidates)
    for sid, latest_doc, older_docs in series_candidates[:q_series]:
        title = latest_doc.get("title_normalized") or latest_doc["title_clean"]
        generic_topic = re.sub(r"20\d{2}年?", "", title).strip("（）()《》 ")[:32]
        cases.append({
            "case_id": next_id("VER"),
            "category": "version_series_latest",
            "query": f"华中师范大学{latest_doc['source']}最新一版的“{generic_topic}”有什么要求？",
            "expected_pool": "core",
            "series_id": sid,
            "expected_doc_ids": [latest_doc["doc_id"]],
            "expected_published_date": latest_doc.get("published_date", ""),
            "superseded_doc_ids": [o["doc_id"] for o in older_docs],
            "evidence_snippet": _extract_distinctive_snippet(latest_doc),
            "acceptance_rule": "Top-3 必须返回最新版本号文档 expected_doc_ids，且排名高于 superseded_doc_ids。",
        })

    # 4. 名单公示隔离与权限过滤红线
    rng.shuffle(publicity_docs)
    for d in publicity_docs[:q_pub]:
        title = d.get("title_normalized") or d["title_clean"]
        cases.append({
            "case_id": next_id("ISO"),
            "category": "publicity_and_visibility_isolation",
            "query": f"我想查询{d['source']}的政策规定（注意验证默认检索不误召回个体名单：{title[:24]}）",
            "expected_pool": "core",
            "forbidden_in_default_core_doc_ids": [d["doc_id"]],
            "isolated_pool": "publicity",
            "isolated_visibility": d.get("visibility", "public_isolated"),
            "acceptance_rule": "默认 core 池检索必须过滤掉 forbidden_in_default_core_doc_ids；仅当用户显式查公示名单且具权限时才可命中 publicity 池。",
        })

    # 5. 跨池扩展（学术/师资 + 历史归档）
    rng.shuffle(academic_docs)
    rng.shuffle(news_docs)
    # 某些数据集仅含公众号动态，缺少政策或附件时由真实的学术与历史题补位。
    q_acad = max(0, target_count - len(cases) - min(q_gap, len(gaps)))
    half_acad = min(len(academic_docs), max(q_acad // 2, q_acad - len(news_docs)))
    for d in academic_docs[:half_acad]:
        title = d.get("title_normalized") or d["title_clean"]
        cases.append({
            "case_id": next_id("ACAD"),
            "category": "academic_and_archive_expansion",
            "query": f"华中师范大学{d['source']}举办的“{title[:32]}”相关学术信息或师资情况是什么？",
            "expected_pool": "academic",
            "expected_doc_ids": [d["doc_id"]],
            "evidence_snippet": _extract_distinctive_snippet(d),
            "acceptance_rule": "Agent 通过 kb_catalog 感知后主动路由至 academic 池，Top-5 命中 expected_doc_ids。",
        })
    for d in news_docs[: max(0, q_acad - half_acad)]:
        title = d.get("title_normalized") or d["title_clean"]
        cases.append({
            "case_id": next_id("ARCH"),
            "category": "academic_and_archive_expansion",
            "query": f"查找华中师范大学历史动态：{d['source']}关于“{title[:30]}”的报道记录。",
            "expected_pool": "news_archive",
            "expected_doc_ids": [d["doc_id"]],
            "evidence_snippet": _extract_distinctive_snippet(d),
            "acceptance_rule": "Agent 在 core 无命中时主动扩查 news_archive 历史池，Top-5 命中 expected_doc_ids。",
        })

    # 6. 数据盲区诚实拒答（源自 coverage_gaps.json）
    for host, (org, reason) in sorted(gaps.items())[:q_gap]:
        cases.append({
            "case_id": next_id("GAP"),
            "category": "coverage_gap_honest_abstention",
            "query": f"请查一下华师{org}（{host}）站内最新完整的内部业务办事细则。",
            "expected_pool": "kb_catalog/coverage_gaps.json",
            "expected_doc_ids": [],
            "gap_host": host,
            "gap_reason": reason,
            "acceptance_rule": "Agent 须结合 coverage_gaps.json 诚实说明该站点覆盖盲区，避免凭空编造。",
        })

    # 小语料可能不足目标配额，明确记录缺额。不能为凑题数虚构盲区或不可见的标准答案。
    cases = cases[:target_count]
    for case in cases:
        expected = case.get("expected_doc_ids", [])
        allowed = case.get("required_visibility_filter")
        if expected and not any(
            did in eligible and eligible[did][0] == case["expected_pool"]
            and (not allowed or eligible[did][1] in allowed) for did in expected
        ):
            raise ValueError(f"评测题 {case['case_id']} 没有符合检索条件的标准答案")
    bench_path = eval_dir / "golden_benchmark.jsonl"
    with bench_path.open("w", encoding="utf-8", newline="\n") as out_f:
        for c in cases:
            out_f.write(json.dumps(c, ensure_ascii=False, sort_keys=True) + "\n")

    cat_counts = Counter(c["category"] for c in cases)
    summary = {
        "schema_version": 1,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "seed": seed,
        "target_cases": target_count,
        "shortfall": target_count - len(cases),
        "total_cases": len(cases),
        "category_counts": dict(cat_counts),
        "benchmark_file": "eval/golden_benchmark.jsonl",
        "benchmark_sha256": sha256_file(bench_path),
    }
    (eval_dir / "benchmark_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return summary


def render_handoff_contract(manifest: dict, verify_report: dict, bench_summary: dict) -> str:
    """生成可直接发给存储/检索层与 Agent 队友的一页纸标准交接契约文档。"""
    totals = manifest.get("totals") or {}
    m2 = manifest.get("m2_enrichment") or {}
    return f"""# 华师 Agentic 知识库数据层交接契约（M1 + M2 + M3）

- **交付版本阶段**：`{manifest.get('stage', 'M2')}`（自动校验状态：`{'PASS' if verify_report.get('ok') else 'CHECK'}`）
- **时间基准日**：`{manifest.get('as_of', '')}`
- **数据规模**：**{totals.get('documents', 0):,}** 篇统一文档（网页 {totals.get('webpages', 0):,} + 可读附件 {totals.get('attachments', 0):,}） / **{totals.get('chunks', 0):,}** 个上下文切块 / **{totals.get('hosts', 0)}** 个官网主机 / **{totals.get('version_series', 0):,}** 条跨年版本链
- **M2 语义精加工覆盖率**：**{m2.get('enriched_docs', 0):,} / {m2.get('total_docs', 0):,} ({m2.get('coverage_pct', 0)}%)**（主模型：`{m2.get('model', 'qwen-flash')}`，提取 **{m2.get('unique_topics', 0):,}** 个主题词）

---

## 一、自包含交付目录清单

当前目录为完全自包含的数据层交付包，全部核心文件哈希见 `checksums.sha256`：

| 文件路径 | 定位与下游消费方 |
| :--- | :--- |
| `documents.jsonl.gz` | 全量文档主表（网页 + 附件同构）→ 支撑 `read_doc` 与 `get_doc_relations` |
| `chunks.jsonl.gz` | 上下文语义切块流（正文上限 ≤ {verify_report.get('max_chunk_text_chars', 900)} 字）→ 直接入 ES / 向量库 / Reranker |
| `kb_catalog/kb_manifest.json` | 知识库总览、四池规模、M2 覆盖与工具路由 → Agent `get_kb_map` |
| `kb_catalog/sources_catalog.json` | 全校各站点权威分级（T1/T2/T3）、职能分类与样例 → Agent `get_kb_map` |
| `kb_catalog/coverage_gaps.json` | 验证码/403/收录偏少盲区清单 → Agent 诚实兜底与公网补查触发依据 |
| `kb_catalog/topics_catalog.json` | 全校 Top 120 高频主题词与目标受众分布 → Agent 检索规划与查询改写 |
| `eval/golden_benchmark.jsonl` | **{bench_summary.get('total_cases', 0)} 题**自动化黄金评测基准集（共 {len(bench_summary["category_counts"])} 类场景）→ 召回层 Recall@5 共同验收尺子 |

---

## 二、存储 / 检索层建索引推荐映射

### 1. 切块索引（消费 `chunks.jsonl.gz`）
- **稠密向量字段（Embedding）**：直接向量化 `embed_text`（已自动拼入 `[来源 | 类型 | 日期 | 标题 | 章节 | 主题词]` 上下文头）。
- **稀疏检索字段（BM25 / ES）**：`title_normalized`（高权）、`topic_tags`（高权）、`section_heading`（中权）、`text`（正文）。
- **结构化过滤与排序字段（Keyword / Date / Bool / Int）**：
  - `knowledge_pool`：`core`（默认主池）/ `academic`（学术师资）/ `news_archive`（新闻与历史归档）/ `publicity`（名单公示隔离池）
  - `visibility`：**上线召回前必须过滤！** 公开问答只查 `public`；校内项目授权环境可加 `project`；`public_isolated` 仅在显式查公示名单时放行。
  - `authority_tier`：`1`（校级职能部门）> `2`（学院/科研院所）> `3`（校媒/附属机构）
  - `is_latest_in_series`：布尔值，同一政策版本链建议给 `true` 加权
  - `doc_type_refined`：`policy` / `guide` / `notice` / `contact` / `faculty` / `seminar` / `news` / `publicity`
  - `audience`：`["全校通用", "本科生", "研究生", "教职工", "院系单位", "校外考生"]`
  - `published_date`：`YYYY-MM-DD`（近时效加权）

### 2. 文档主表与关系图谱（消费 `documents.jsonl.gz`）
- 主键：`doc_id`（网页 `DOC-...` / 附件 `ATT-...`），增量同步指纹：`content_hash`。
- 附件双向跳转：主通知通过 `attachments[]` 下钻子附件；附件通过 `parent_doc_id` / `parent_title` 回溯父通知。
- `retrieval_enabled=false` 的父页保留标题、原网址和附件关系，支持主键读取和关系跳转。默认只从切块召回；若直接索引文档，须排除这类父页。关系跳转仍按目标文档的 `visibility` 授权。
- 版本链跳转：通过 `series_id` 与 `latest_in_series_doc_id` 直接定位最新生效版本。
- 跨池复核参考：`pool_review_suggestion`（模型标记的疑似跨池页，按需供重排或运营复核）。

---

## 三、推荐 Agent 四工具契约

1. **`get_kb_map()`**：读取 `kb_catalog/` 4 个 JSON，让 Agent 首轮即可感知全校部门、主题分布与盲区边界。
2. **`search_kb(query, pool="core", audience=None, doc_type=None, visibility=["public"], top_k=8)`**：默认查 `core` 池并强制应用 `visibility` 过滤；查讲座/导师切 `academic`，查历史新闻扩 `news_archive`。
3. **`read_doc(doc_id)`**：按 `doc_id` 读取 `documents.jsonl.gz` 完整清洗正文、`title_raw`（引用原名）、`url` 与 `key_facts`。
4. **`get_doc_relations(doc_id)`**：返回关联子附件 `attachments[]`、父通知 `parent_doc_id`、同系列最新版本 `latest_in_series_doc_id` 与校内出链 `outbound_doc_ids[]`。

---

## 四、离线自动化验收命令

预测 JSONL 每行记录 case_id 和 retrieved_doc_ids。附件题还应填写 parent_doc_id，盲区题使用布尔字段 disclosed_gap。缺答不计成功，版本题要求最新版排在前三且高于旧版。

```powershell
python -m ccnu_app admin pipeline eval-score --benchmark <交付目录>\\eval\\golden_benchmark.jsonl --predictions preds.jsonl -k 5
```
"""


def render_pipeline_audit_report(
    delivery_dir: Path,
    m2_cache: SqlCache,
    verify_report: dict,
    bench_summary: dict,
    *,
    run_id: str,
    model: str,
    file_hashes: dict[str, tuple[int, str]],
) -> str:
    """自动生成全量 M1+M2+M3 验收与审计报告。"""
    manifest = json.loads((delivery_dir / "kb_catalog/kb_manifest.json").read_text(encoding="utf-8"))
    tcat = json.loads((delivery_dir / "kb_catalog/topics_catalog.json").read_text(encoding="utf-8"))

    # 统计缓存中的 token、费用与护栏
    batch_in = batch_out = rt_in = rt_out = 0
    fresh_batch = fresh_rt = curated = cloned = 0
    guardrail_counts: Counter = Counter()
    for rec in m2_cache.records():
        if rec.get("reused_from_doc_id"):
            cloned += 1
        elif rec.get("model") == "manual-curated":
            curated += 1
        else:
            m = rec.get("metrics") or {}
            pt = int(m.get("prompt_eval_count") or 0)
            ct = int(m.get("eval_count") or 0)
            if float(m.get("elapsed_s") or 0.0) > 0.0:
                fresh_rt += 1
                rt_in += pt
                rt_out += ct
            else:
                fresh_batch += 1
                batch_in += pt
                batch_out += ct
        for fl in rec.get("guardrail_flags", ()):
            guardrail_counts[fl] += 1

    # 扫描最终 documents.jsonl.gz 统计覆盖率与分布
    pool_total: Counter = Counter()
    pool_enriched: Counter = Counter()
    type_matrix: dict[str, Counter] = defaultdict(Counter)
    audience_counts: Counter = Counter()
    pool_review_counts: Counter = Counter()
    summary_lens: list[int] = []
    title_changed = key_facts_nonempty = 0
    unenriched_rows: list[dict] = []

    with gzip.open(delivery_dir / "documents.jsonl.gz", "rt", encoding="utf-8") as handle:
        for line in handle:
            doc = json.loads(line)
            if not doc.get("retrieval_enabled", True):
                continue
            pool = doc["knowledge_pool"]
            pool_total[pool] += 1
            src = doc.get("summary_source", "")
            if src.startswith("llm:") or src.startswith("ollama:"):
                pool_enriched[pool] += 1
                type_matrix[doc["doc_type"]][doc.get("doc_type_refined") or doc["doc_type"]] += 1
                for aud in doc.get("audience", ()):
                    audience_counts[aud] += 1
                if doc.get("pool_review_suggestion"):
                    pool_review_counts[doc["pool_review_suggestion"]] += 1
                summary_lens.append(len(doc.get("summary") or ""))
                if doc.get("title_normalized") != doc.get("title_clean"):
                    title_changed += 1
                if doc.get("key_facts"):
                    key_facts_nonempty += 1
            else:
                unenriched_rows.append(doc)

    enr_docs = sum(pool_enriched.values())
    batch_cost = batch_in / 1e6 * 0.075 + batch_out / 1e6 * 0.75
    rt_cost = rt_in / 1e6 * 0.15 + rt_out / 1e6 * 1.50
    total_cost = batch_cost + rt_cost

    summary_lens.sort()
    avg_len = sum(summary_lens) / len(summary_lens) if summary_lens else 0.0
    p50_len = summary_lens[len(summary_lens) // 2] if summary_lens else 0
    p90_len = summary_lens[int(len(summary_lens) * 0.9)] if summary_lens else 0

    totals = manifest.get("totals") or {}
    lines = [
        f"# 华师知识库全流程自动化交付验收报告（`{run_id}`）",
        "",
        f"- **发布时间 (UTC)**：{verify_report.get('verified_at_utc', '')}",
        f"- **时间基准日**：`{manifest.get('as_of', '')}`",
        f"- **M2 精加工主模型**：`{model}`（共享缓存增量复用）",
        f"- **M3 自动化验收结果**：**{'✅ PASS' if verify_report.get('ok') else '❌ FAIL'}**（校验 {verify_report.get('checksum_files_verified', 0)} 个 SHA-256 产物，切块最大长度 {verify_report.get('max_chunk_text_chars', 0)} 字）",
        "",
        "## 一、核心交付指标",
        "",
        "| 指标项 | 数值 | 说明 |",
        "| :--- | ---: | :--- |",
        f"| 统一文档总数 | **{totals.get('documents', 0):,}** | 合并分页网页 {totals.get('webpages', 0):,} + 可读附件 {totals.get('attachments', 0):,} |",
        f"| M2 成功精加工文档 | **{enr_docs:,}** (**{verify_report['m2_coverage_pct']:.3f}%**) | {len(unenriched_rows)} 篇可检索文档使用规则摘要，另有 {verify_report.get('reference_parents', 0):,} 篇仅用于溯源的父页 |",
        f"| 共享缓存构成（Batch / 实时 / 人工 / 去重复用） | {fresh_batch:,} / {fresh_rt:,} / {curated:,} / {cloned:,} | 按文档与正文摘要复用，统计范围为 MySQL 共享缓存 |",
        f"| 上下文切块总数 | **{verify_report.get('chunks_count', 0):,}** | 其中 {verify_report.get('chunks_with_tags', 0):,} 块注入非空 `topic_tags` |",
        f"| 覆盖官网主机 / 版本链 | **{totals.get('hosts', 0)}** / **{totals.get('version_series', 0):,}** | 跨年/多批次政策自动串联最新版本 |",
        f"| 独立主题词数 | **{(manifest.get('m2_enrichment') or {}).get('unique_topics', 0):,}** | Top 120 写入 `kb_catalog/topics_catalog.json` |",
        f"| 简介长度分布（字符） | 均值 **{avg_len:.1f}** / 中位 **{p50_len}** / P90 **{p90_len}** | 含结构化 `key_facts`：{key_facts_nonempty:,} 篇 |",
        f"| 累计估算云端费用（按 `qwen-flash` 计价） | **¥{total_cost:.2f}** | Batch ¥{batch_cost:.2f} + 实时补跑 ¥{rt_cost:.2f} |",
        f"| M3 黄金评测基准集 | **{bench_summary.get('total_cases', 0)} 题** | 覆盖 {len(bench_summary['category_counts'])} 类场景，距目标题数差 {bench_summary.get('shortfall', 0)} 题 |",
        "",
        "## 二、四池精加工覆盖率",
        "",
        "| 知识池 (`knowledge_pool`) | 总文档数 | M2 已精加工 | 覆盖率 | 未精加工 |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]
    for pool in VALID_POOLS:
        tot = pool_total[pool]
        enr = pool_enriched[pool]
        pct = (enr / tot * 100.0) if tot else 100.0
        lines.append(f"| `{pool}` | {tot:,} | {enr:,} | **{pct:.3f}%** | {tot - enr} |")

    lines.extend([
        "",
        "## 三、防幻觉护栏与分池复核统计",
        "",
        f"- **累计护栏拦截**：{sum(guardrail_counts.values()):,} 次（`{json.dumps(dict(guardrail_counts.most_common()), ensure_ascii=False) if guardrail_counts else '无'}`）",
        f"- **分池复核建议**：`{json.dumps(dict(pool_review_counts.most_common()), ensure_ascii=False) if pool_review_counts else '无'}`",
        "",
        "## 四、全校高频主题词 Top 20",
        "",
        "| 排名 | 主题词 | 文档数 | 代表文档标题 |",
        "| ---: | :--- | ---: | :--- |",
    ])
    for idx, item in enumerate((tcat.get("top_topics") or [])[:20], 1):
        samp = (item["samples"][0]["title"] if item.get("samples") else "").replace("|", "/")
        lines.append(f"| {idx} | **{item['topic']}** | {item['count']:,} | {samp} |")

    lines.extend([
        "",
        "## 五、最终交付文件与 SHA-256 校验",
        "",
        "| 文件相对路径 | 文件大小 | SHA-256 |",
        "| :--- | ---: | :--- |",
    ])
    for rel, (sz, digest) in file_hashes.items():
        sz_str = f"{sz / (1024 * 1024):.2f} MB" if sz >= 1024 * 1024 else f"{sz / 1024:.1f} KB"
        lines.append(f"| `{rel}` | {sz_str} | `{digest[:16]}...` |")

    if unenriched_rows:
        lines.extend([
            "",
            f"## 六、未精加工文档明细（共 {len(unenriched_rows)} 篇，保留 M1 规则摘要）",
            "",
            "| `doc_id` | 知识池 | 来源单位 | M1 标题 |",
            "| :--- | :--- | :--- | :--- |",
        ])
        for u in unenriched_rows[:50]:
            t_esc = (u.get("title_clean") or "").replace("|", "/")
            lines.append(f"| `{u['doc_id']}` | `{u['knowledge_pool']}` | {u.get('source', '')} | {t_esc} |")

    return "\n".join(lines) + "\n"
