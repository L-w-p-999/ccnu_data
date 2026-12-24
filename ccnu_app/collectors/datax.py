"""公众号 DataXAPI 协议。按原始 ID 获取倒序文章列表，复用应用费用台账。"""

import json
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime

import requests

from ccnu_app.storage.sync import RequestBlocked

# 能力名同时用于构造路径和校验响应。仅允许列表端点，原文地址不能决定请求目的地。
_API = "https://api.dataxapi.com/v1/"
LIST = "wechat_mp.accounts.articles.list"
MAX_RESPONSE = 16 * 1024 * 1024


class ProviderError(RuntimeError):
    """只传递安全的分类信息。原始响应、查询参数及凭据不会进入任务历史。"""

    def __init__(self, status, retry_after=0):
        super().__init__(f"公众号接口 HTTP {status}")
        self.status = status
        self.retry_after = retry_after


def _delay(headers, data):
    value = headers.get("Retry-After") or data.get("retry_after_seconds") or 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        try:
            return max(0, int(parsedate_to_datetime(str(value)).timestamp() - time.time()) + 1)
        except (TypeError, ValueError, OverflowError):
            return 0


def _payload(response, secret):
    """限制解压后的响应总长，防止把异常大包或回显的鉴权信息写入检查点和日志。"""
    raw = bytearray()
    for chunk in response.iter_content(65536):
        if len(raw) + len(chunk) > MAX_RESPONSE:
            return {}
        raw.extend(chunk)
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return {}
    if not isinstance(data, dict) or secret in json.dumps(data, ensure_ascii=False):
        return {}
    return data


def _request(session, ledger, op, endpoint, params):
    """先在应用库预占再发起请求。网络结果未知时保留原请求键，不能将未知扣款当作免费。"""
    if endpoint != LIST:
        raise ValueError("未支持的公众号接口")
    wait = getattr(session, "_next_call", 0) - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    key = ledger.reserve(op, endpoint, params)
    session.headers.update({"Idempotency-Key": key, "X-Max-Price": "0.02", "Accept": "application/json"})
    session._next_call = time.monotonic() + 1.01
    try:
        with session.get(_API + endpoint.replace(".", "/"), params=params, timeout=(5, 60),
                         allow_redirects=False, stream=True) as response:
            status, headers = response.status_code, response.headers
            payload = _payload(response, session.headers["Authorization"].removeprefix("Bearer "))
    except requests.RequestException:
        ledger.settle(key, "unknown", 2, None)
        raise ProviderError(0) from None
    retry = _delay(headers, payload)
    if status == 429:
        retry = retry or 60
    code = payload.get("code")
    good = status == 200 and code == "ok" and isinstance(payload.get("data"), dict)
    meta = payload.get("meta")
    bill = meta.get("billing") if isinstance(meta, dict) else None
    amount = (bill.get("amount") if isinstance(bill, dict) else None) if good else payload.get("amount")
    state, cents = "unknown", 2
    if good or payload.get("charged") is True:
        try:
            price = Decimal(str(amount)) * 100
            if price.is_finite() and price >= 0:
                cents, state = int(price.to_integral_value(rounding="ROUND_CEILING")), "billed"
        except (InvalidOperation, ValueError):
            pass
    elif (payload.get("charged") is False and code not in ("settlement_unknown", "call_in_progress")
          and status not in (409, 504)):
        state, cents = "free", 0
    ledger.settle(key, state, cents, payload.get("request_id"), retry if status == 429 else 0)
    if cents > 2 or status in (401, 402, 403) or code == "max_price_exceeded":
        raise RequestBlocked(f"公众号鉴权、余额或价格需核查，HTTP {status}")
    if status == 429:
        raise RequestBlocked("公众号请求受到限流", retry)
    if code in ("call_in_progress", "settlement_unknown"):
        # 供应商尚未完成结算时暂停本次执行，不能继续枚举其他账号扩大未知费用。
        raise RequestBlocked("公众号请求正在处理或等待对账", retry or 60)
    if not good:
        raise ProviderError(status, retry)
    return payload


def page(session, ledger, state, *, original, tab):
    """仅按已配置的原始 ID 拉列表，不按名称搜索或自动改绑账号。"""
    endpoint, params = LIST, {"id": original, "tab": tab, "view": "full"}
    if state.get("cursor"):
        params["cursor"] = state["cursor"]
    payload = _request(session, ledger, state["scan"], endpoint, params)
    info = payload.get("page")
    meta = payload.get("meta")
    items = payload["data"].get("items")
    if (not isinstance(info, dict) or not isinstance(meta, dict) or not isinstance(items, list)
            or not isinstance(payload.get("request_id"), str) or not payload["request_id"].strip()
            or meta.get("capability") != endpoint or type(info.get("returned")) is not int
            or info["returned"] != len(items) or type(info.get("has_more")) is not bool):
        raise ValueError("公众号返回的接口标识、条数或分页信息不完整")
    warnings = payload.get("warnings", [])
    # 列表摘要截断不影响原文读取。其他警告或部分返回不能作为完整一页处理。
    if (meta.get("result_status") not in ("complete", "empty")
            or (meta["result_status"] == "empty" and items)
            or not isinstance(warnings, list)
            or any(not isinstance(w, dict) or w.get("code") != "text_truncated" for w in warnings)):
        raise ValueError("公众号返回部分数据或存在未处理的警告")
    cursor, expires = info.get("next_cursor"), None
    if info["has_more"]:
        expiry = info.get("cursor_expires_at")
        if (not isinstance(cursor, str) or not cursor.strip() or not isinstance(expiry, str)
                or cursor == state.get("cursor") or cursor in state.get("recent", [])):
            raise ValueError("公众号游标缺失或形成环")
        stamp = datetime.fromisoformat(expiry)
        if stamp.tzinfo is None:
            raise ValueError("公众号游标失效时间缺少时区")
        expires = stamp.timestamp()
    elif cursor is not None:
        raise ValueError("公众号分页结束标志与下一页游标矛盾")
    return items, cursor, expires


def advance(state, cursor, expires):
    # 保存当前遍历已经见过的所有游标。完成遍历后舍弃，防止长环持续请求同一批次。
    state.setdefault("recent", []).append(cursor)
    state.update(cursor=cursor, expires=expires)
