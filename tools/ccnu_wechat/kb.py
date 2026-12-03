"""冻结的账号元数据向知识库字段和独立账号目录的映射。"""
from __future__ import annotations
from collections import Counter


def metadata_by_url(payload):
    return {a["url"]: a for a in payload.get("articles", [])}


def apply_source(doc, meta=None):
    if meta:
        doc.update({k: meta[k] for k in ("doc_id", "source_kind", "source_id", "organization_ids", "authority_tier", "org_group", "content_status")})
        doc["wechat_account_id"] = meta["account_id"]
        for key in ('source_selection','identity_verified','subject_verified','original_id'):
            if key in meta:doc[key] = meta[key]
        doc["images"] = [b for b in meta["blocks"] if b["kind"] == "image"]
        doc["source_evidence_url"] = meta.get("evidence_url", "")
    else:
        doc.setdefault("source_kind", "website")
        doc.setdefault("source_id", doc["host"])
        doc.setdefault("organization_ids", [])
        doc.setdefault("wechat_account_id", "")
        doc.setdefault("content_status", "readable")


def build_account_catalog(payload, docs):
    accounts = []
    dx = payload.get('datax_discovery', {})
    by_account = {a.get('account_id'): a for a in dx.get('accounts', [])}
    for a in payload.get("accounts", []):
        aid = a["wechat_account_id"]
        articles = [p for p in payload.get("articles", []) if p.get("account_id") == aid]
        dates = sorted(p["published"] for p in articles if p.get("published"))
        accounts.append({**a, "known_articles": len(articles),
                         "indexed_documents": sum(d.get("source_id") == aid for d in docs),
                         "content_status_counts": dict(Counter(p["content_status"] for p in articles)),
                         "date_range": [dates[0], dates[-1]] if dates else ["", ""],
                         "discovery_complete": False,
                         "api_enumeration_complete": by_account.get(aid, {}).get('api_enumeration_complete', False),
                         "known_api_urls": by_account.get(aid, {}).get('known_urls', 0),
                         "history_coverage_complete": False})
    return {"schema_version": 1, "discovery_complete": False, "accounts": accounts,
            "articles": [{k: p.get(k) for k in ("doc_id", "url", "account_id", "content_status", "published")} for p in payload.get("articles", [])],
            "datax_discovery": payload.get("datax_discovery", {}), "datax_publication": payload.get("datax_publication", {}), "counts": payload.get("counts", {}), "jobs": payload.get("jobs", []),
            "unreadable": payload.get("unreadable", []), "assets": payload.get("assets", []), "pauses": payload.get("pauses", [])}
