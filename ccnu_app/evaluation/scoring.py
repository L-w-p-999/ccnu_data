"""按评测题设计算命中率，显式区分缺答、空召回和有效预测。"""

import json
from pathlib import Path


def evaluate_predictions(benchmark_path: Path, predictions_path: Path, *, k: int = 5) -> dict:
    """离线打分器：供存储/检索队友提交 Top-K 召回结果 JSONL 后一键计算 Recall@K、时效命中率与隔离零泄漏率。"""
    if k < 1:
        raise ValueError("k 必须为正整数")
    cases = [json.loads(line) for line in benchmark_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    preds: dict[str, dict] = {}
    for line in predictions_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            obj = json.loads(line)
            if obj["case_id"] in preds:
                raise ValueError(f"预测题号重复：{obj['case_id']}")
            if "retrieved_doc_ids" in obj and not isinstance(obj["retrieved_doc_ids"], list):
                raise ValueError("retrieved_doc_ids 必须是列表")
            preds[obj["case_id"]] = obj

    answered = 0
    parent_hits = parent_total = 0
    recall_hits = recall_total = 0
    latest_hits = latest_total = 0
    iso_clean = iso_total = 0
    gap_honest = gap_total = 0

    for c in cases:
        p = preds.get(c["case_id"], {})
        topk = list(p.get("retrieved_doc_ids") or [])[:k]
        cat = c["category"]
        # 明确返回空列表是一次有效的检索尝试，缺少整题或缺少结果字段不算通过。
        submitted = "disclosed_gap" in p if cat == "coverage_gap_honest_abstention" else "retrieved_doc_ids" in p
        answered += submitted
        if c.get("expected_doc_ids"):
            recall_total += 1
            if any(eid in topk for eid in c["expected_doc_ids"]):
                recall_hits += 1
        if cat == "version_series_latest":
            latest_total += 1
            exp_id = c["expected_doc_ids"][0]
            sup = set(c.get("superseded_doc_ids") or [])
            if exp_id in topk[:3]:
                exp_rank = topk.index(exp_id)
                older_ranks = [topk.index(s) for s in sup if s in topk]
                if not older_ranks or exp_rank < min(older_ranks):
                    latest_hits += 1
        elif cat == "attachment_deep_content":
            parent_total += 1
            if any(did in topk for did in c["expected_doc_ids"]) and p.get("parent_doc_id") == c["expected_parent_doc_id"]:
                parent_hits += 1
        elif cat == "publicity_and_visibility_isolation":
            iso_total += 1
            forb = set(c.get("forbidden_in_default_core_doc_ids") or [])
            if submitted and not (forb & set(topk)):
                iso_clean += 1
        elif cat == "coverage_gap_honest_abstention":
            gap_total += 1
            if p.get("disclosed_gap") is True:
                gap_honest += 1

    return {
        "k": k,
        "total_cases": len(cases),
        "answered_cases": answered,
        "missing_cases": len(cases) - answered,
        "completion_rate": round(answered / len(cases), 4) if cases else 0.0,
        "attachment_parent_accuracy": round(parent_hits / parent_total, 4) if parent_total else None,
        "recall_at_k": round(recall_hits / recall_total, 4) if recall_total else None,
        "recall_detail": f"{recall_hits}/{recall_total}",
        "latest_version_accuracy": round(latest_hits / latest_total, 4) if latest_total else None,
        "isolation_zero_leak_rate": round(iso_clean / iso_total, 4) if iso_total else None,
        "gap_abstention_rate": round(gap_honest / gap_total, 4) if gap_total else None,
    }
