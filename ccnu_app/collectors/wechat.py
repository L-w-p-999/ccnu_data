"""公众号渠道。直接按原始 ID 发现公开文章，统一核验来源、读取正文及增量入库。"""

import hashlib
import html
import json
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import requests
from bs4 import BeautifulSoup

from ccnu_app.models import Article, ChannelDisabled, PullContext, Source
from ccnu_app.storage.sync import RequestBlocked, SqlSync

from . import datax
from .website.access import send_http


def _normalize(url):
    """仅允许微信原文短链和带有三项身份参数的长链。升级旧 HTTP 链接并去掉分享与跟踪参数。"""
    if not isinstance(url, str):
        raise ValueError("缺少公众号原文链接")
    p = urlsplit(html.unescape(url.strip()))
    if (p.scheme not in ("https", "http") or p.hostname != "mp.weixin.qq.com"
            or p.username is not None or p.password is not None
            or p.port not in (None, 443 if p.scheme == "https" else 80)
            or not re.fullmatch(r"/s(?:/[A-Za-z0-9_-]+)?", p.path)):
        raise ValueError("公众号原文链接无效")
    keep = {}
    if p.path == "/s":
        query = parse_qs(p.query)
        if not all(query.get(k) for k in ("__biz", "mid", "idx")):
            raise ValueError("公众号长链接缺少身份参数")
        keep = {k: query[k][0] for k in ("__biz", "mid", "idx", "sn") if query.get(k)}
    return urlunsplit(("https", "mp.weixin.qq.com", p.path, urlencode(keep), ""))


def _link_id(url):
    """长链接签名可能变化，正文身份只取规范化后的 __biz、mid 和 idx。"""
    return hashlib.sha256(url.split("&sn=", 1)[0].encode()).hexdigest()


def _read_article(url, account):
    """沿用官网的无重定向、限长 GET。这里没有供应商会话，永远不会给原文站发送付费接口凭据。"""
    response = send_http(_normalize(url), max_bytes=5 * 1024 * 1024)
    if response.code in (404, 410):
        return {"state": "unavailable"}
    if response.code in (401, 403, 429) or response.location:
        raise RequestBlocked("微信原文访问受限或重定向，已停止本轮采集")
    if response.code != 200 or len(response.body) > 5 * 1024 * 1024 or "html" not in response.content_type:
        raise datax.ProviderError(response.code or 0)
    raw = response.text
    page = BeautifulSoup(raw, "html.parser")
    content = page.find(id="js_content")
    heading = page.title.get_text(strip=True) if page.title else ""
    if re.search("环境异常|安全验证|访问验证|人机验证|请登录", heading) or (
            not content and re.search("环境异常|安全验证|访问过于频繁|请登录|完成验证", page.get_text(strip=True))):
        raise RequestBlocked("微信原文需要验证，已停止本轮采集")
    if not content:
        if re.search("该内容已被发布者删除|此内容已被发布者删除|此内容因违规无法查看", page.get_text()):
            return {"state": "unavailable"}
        raise ValueError("微信原文缺少正文容器")

    def text(element):
        return element.get_text(strip=True) if element else ""

    # 只从原文脚本中匹配平台标识，绝不执行代码，也不从用户可编辑的正文或署名认领账号。
    scripts = "\n".join(tag.get_text() for tag in page.find_all("script") if content not in tag.parents)
    user = re.search(r"""\buser_name\s*[:=]\s*["'](gh_[\w-]+)["']""", scripts)
    biz = parse_qs(urlsplit(url).query).get("__biz", [""])[0]
    if (user and user[1] != account["original_id"]) or (biz and account.get("biz_id") not in (None, "", biz)):
        raise ValueError("微信原文身份与配置的账号不符")
    for child in content.select("script, style, noscript, template"):
        child.decompose()
    for child in content.select("p, section, div, tr, br, h1, h2, h3"):
        child.insert_after("\n")
    body = re.sub(r"\n\s*\n+", "\n\n", content.get_text().replace("\r", "")).strip()
    title = text(page.find(id="activity-name")) or (page.find("meta", property="og:title") or {}).get("content")
    when = text(page.find(id="publish_time"))
    stamp = re.search(r"""\bct\s*[:=]\s*["']?(\d{10})\b""", raw)
    if stamp and not when:
        when = datetime.fromtimestamp(int(stamp[1]), timezone(timedelta(hours=8))).date().isoformat()
    return {"state": "stored" if body else "empty", "text": body, "title": title, "published_at": when[:48]}


@dataclass
class WechatChannel:
    accounts: list[dict]
    pages_per_account: int
    api_key: str = field(repr=False)
    sync: SqlSync
    recheck_hours: int
    tabs: tuple[str, ...] = ("articles",)
    source = Source.WECHAT
    _next_read: float = field(default=0, init=False)

    def _bind(self, original, article_id, url):
        """不同发现方式共享同一篇文章的业务主键，不能将同一链接分配给其他账号。"""
        key = f"{original}:{article_id}"
        if len(key) > 160:
            raise ValueError("公众号文章编号超出存储上限")
        identity = _link_id(url)
        owner = self.sync.get("wechat_url", identity)
        if owner and owner["original"] != original:
            raise ValueError("公众号原文跨账号冲突")
        if not owner:
            self.sync.put("wechat_url", identity, {"original": original, "key": key})
        return owner.get("key", key)

    def _items(self, items, original):
        """一条原文可能出现在多个栏目，保留首次绑定的业务编号并拒绝跨账号认领。"""
        indexed = {}
        for item in items:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip()
                    or not isinstance(item.get("author"), dict) or item["author"].get("id") != original):
                raise ValueError("公众号列表缺少编号或作者身份不符")
            url = _normalize(item.get("url"))
            key = self._bind(original, item["id"], url)
            if key in indexed and indexed[key]["url"] != url:
                raise ValueError("公众号同页编号对应不同链接")
            indexed.setdefault(key, {"url": url, "title": item.get("title"), "published_at": item.get("published_at")})
        return indexed

    def _fetch(self, url, account):
        # 原文读取不占用 DataXAPI 预算，仍单独限制访问频率，列表变化会立即触发重新读取。
        delay = self._next_read - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self._next_read = time.monotonic() + 3.5
        return _read_article(url, account)

    def _detail(self, account, key, item, context):
        original = account["original_id"]
        record = self.sync.get(original, key)
        now = int(time.time())
        if record.get("item") == item and record.get("due_at", 0) > now:
            return
        detail = self._fetch(item["url"], account)
        state = detail["state"]
        title = (detail.get("title") or item.get("title") or "").strip()
        if state == "stored" and title:
            # 只有调用方已完成统一入库事务才更新复查时间。此处崩溃可凭已保存的待处理页重放。
            yield [Article(key, item["url"], title, detail["text"], account["name"],
                           item.get("published_at") or detail.get("published_at") or "",
                           account_id=account["account_id"])]
        else:
            state = "empty" if state == "stored" else state
            context.report[state] = context.report.get(state, 0) + 1
            context.report["partial"] = True
        hours = self.recheck_hours if state == "stored" else max(168, self.recheck_hours)
        self.sync.put(original, key, {"item": item, "state": state, "due_at": now + hours * 3600})

    def _scan(self, session, account, state, context, scope, tab):
        original = account["original_id"]
        for _ in range(self.pages_per_account):
            if "pending" not in state:
                # 游标只在原栏目和有效期内可复用，换栏目或过期时重新从首页定位。
                if state.get("cursor") and (state.get("tab") != tab or state.get("expires", 0) <= time.time()):
                    self._restart(state)
                state["tab"] = tab
                state.setdefault("scan", uuid4().hex)
                self.sync.put(scope, original, state)
                try:
                    items, cursor, expires = datax.page(session, self.sync, state, original=original, tab=tab)
                except datax.ProviderError as exc:
                    if exc.status == 410 and state.get("cursor"):
                        self._restart(state)
                        self.sync.put(scope, original, state)
                    raise
                # 列表已计费。先落盘这一页的必要字段，原文请求失败、重启或限流都不重买整页。
                indexed = self._items(items, original)
                state.update(pending=indexed, next_cursor=cursor, next_expires=expires)
                state.setdefault("head", list(indexed))
                self.sync.put(scope, original, state)
            indexed = state["pending"]
            for key, item in indexed.items():
                yield from self._detail(account, key, item, context)
            cursor, expires = state.pop("next_cursor"), state.pop("next_expires")
            state.pop("pending")
            if not cursor or state.get("overlap"):
                head = state.get("head") or state.get("anchor", [])
                state.clear()
                state.update(anchor=head, completed_at=int(time.time()), finished=context.job_id)
                break
            datax.advance(state, cursor, expires)
            # 旧首页全部命中后再重叠一页，避免把单条置顶历史文章误判为完整边界。
            unseen = set(state.get("unseen", state.get("anchor", [])))
            state["unseen"] = sorted(unseen.difference(indexed))
            state["overlap"] = bool(state.get("anchor")) and not state["unseen"]
            self.sync.put(scope, original, state)
        if state.get("cursor"):
            context.report.update(partial=True, continue_in=15)

    @staticmethod
    def _restart(state):
        anchor = state.get("anchor", [])
        state.clear()
        state["anchor"] = anchor

    def pull(self, context: PullContext) -> Iterator[list[Article]]:
        if not self.accounts:
            raise ChannelDisabled("sources.wechat 为空，跳过公众号采集")
        if not self.api_key:
            raise ChannelDisabled("未配置 secrets.DATAXAPI_API_KEY，未调用公众号接口")
        if "\n" in self.api_key or "\r" in self.api_key:
            raise RequestBlocked("公众号凭据格式错误")
        accounts = self.accounts
        failures, deferred = [], []
        with requests.Session() as session:
            session.trust_env = False
            session.headers["Authorization"] = "Bearer " + self.api_key
            for index, account in enumerate(accounts, 1):
                context.progress(f"wechat:{index}/{len(accounts)}")
                original = account["original_id"]
                recheck = True
                for tab in self.tabs:
                    # 保留默认文章栏的旧检查点。其他栏目的游标、锚点、失败时间互相独立。
                    scope = "wechat" if tab == "articles" else "wechat:" + tab
                    state = self.sync.get(scope, original)
                    if context.job_id and state.get("finished") == context.job_id:
                        continue
                    delay = state.pop("retry_at", 0) - int(time.time())
                    if delay > 0:
                        deferred.append(delay)
                        continue
                    try:
                        yield from self._scan(session, account, state, context, scope, tab)
                        if recheck:
                            # 每账号每次至多轮转一条已从列表滚出的旧文，多个栏目不能重复消耗复查名额。
                            for key, raw in self.sync.due(original, int(time.time()), limit=1):
                                yield from self._detail(account, key, json.loads(raw)["item"], context)
                            recheck = False
                        state.pop("failures", None)
                        state.pop("error", None)
                    except (datax.ProviderError, ValueError, TypeError, AttributeError) as exc:
                        # 账号局部故障不影响其余账号。认证、余额、全局限流和数据库错误由外层处理。
                        state.pop("finished", None)
                        state["failures"] = state.get("failures", 0) + 1
                        state["error"] = type(exc).__name__
                        delay = getattr(exc, "retry_after", 0)
                        if delay:
                            state["retry_at"] = int(time.time()) + delay
                        if getattr(exc, "status", None) in (400, 404):
                            state["finished"] = context.job_id
                            state["retry_at"] = int(time.time()) + 86400
                            context.report.update(partial=True)
                            context.report.setdefault("unavailable_accounts", []).append(index)
                        else:
                            failures.append(index)
                            if delay:
                                deferred.append(delay)
                    self.sync.put(scope, original, state)
        if deferred:
            context.report.update(partial=True, deferred_accounts=len(deferred))
        if failures:
            message = f"公众号账号采集异常，清单序号 {failures[:20]}，其他账号已独立处理"
            if deferred:
                raise RequestBlocked(message, min(deferred))
            raise RuntimeError(message)
