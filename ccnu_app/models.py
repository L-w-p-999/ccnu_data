"""应用共享的数据结构与接口。采集器、任务队列和知识库通过这些约定协作。"""

import hashlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol
from urllib.parse import parse_qs, urlsplit

# 文档实际归属的知识池。加工时的“全部”和“排除公示”只用于筛选，不能写进交付件。
VALID_POOLS = ("core", "academic", "news_archive", "publicity")


class Source(StrEnum):
    WEB = "web"
    WECHAT = "wechat"


def wechat_doc_id(article_id: str, url: str) -> str:
    """长链接沿用原语料的三元组编号。签名 sn 会刷新，不能作为文章身份的一部分。"""
    query = parse_qs(urlsplit(url).query)
    keys = ("__biz", "mid", "idx")
    if all(query.get(k) for k in keys):
        identity = "|".join(query[k][0] for k in keys)
        return "WX-" + hashlib.sha256(identity.encode()).hexdigest()[:16]
    # 短链接没有三元组，使用已经绑定到公众号的稳定文章编号。
    return "WX-" + hashlib.sha256(article_id.encode()).hexdigest()[:24]


class Task(StrEnum):
    WEB = "web"             # 定时拉取官网文章
    WECHAT = "wechat"       # 定时拉取公众号文章
    VERIFY = "verify"       # 核对数据库中的文档和切块
    BUILD = "build"         # 补读官网原文并增量加工
    CRAWL = "crawl"         # 独立采集，便于与需要费用的语义加工分开调度
    PUBLISH = "publish"     # 从接收表读取变化文章，验收后事务更新
    BENCHMARK = "benchmark" # 为各语料生成独立题集


@dataclass(frozen=True)
class Article:
    """渠道交给入库层的统一文章。发布单位和渠道分开保存，渠道由已注册的采集器决定。"""

    article_id: str
    url: str
    title: str
    body: str
    publisher: str
    published_at: str
    account_id: str = ""
    # 来源入库时间用微秒表示，供官网继续读取上次中断的位置。公众号按文章编号去重。
    source_time_us: int = 0


@dataclass(frozen=True)
class PullContext:
    """只暴露当前渠道的进度和已收录编号查询，采集器不依赖 SQL 或其他渠道。"""

    since_us: int
    known: Callable[[list[str]], set[str]]
    progress: Callable[[str], None]
    job_id: str = ""
    # 渠道通过这个字典报告待续页和局部失败，执行器据此安排后续任务。
    report: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Job:
    """重试与重启沿用同一任务 ID，每次领取单独校验执行权。"""

    id: str
    task: Task
    attempts: int
    created_at: int
    payload: dict
    claim_token: str = ""


@dataclass(frozen=True)
class Schedule:
    task: Task
    interval_seconds: int


# 渠道和存储接口只依赖上面的业务对象，调用方无需导入具体的 MySQL 实现。
class ChannelDisabled(RuntimeError):
    """缺少可选凭据时报告本轮跳过，避免无意义的自动重试。"""


class Channel(Protocol):
    """每个渠道按批返回同一种文章。调用方提交一批之后才继续取下一批。"""

    source: Source

    def pull(self, context: PullContext) -> Iterable[list[Article]]: ...


class ArticleStore(Protocol):
    def counts(self) -> dict[str, int]: ...
    def pending(self, channel: Source, limit: int) -> list[dict]: ...
    def last_time(self, channel: Source) -> int: ...
    def known(self, channel: Source, ids: list[str]) -> set[str]: ...
    def save(self, channel: Source, articles: list[Article]) -> int: ...


class Library(Protocol):
    def apply(self, source: Source, documents, chunks, *, batch=()) -> dict: ...
    def history(self, source: Source, batch) -> list[dict]: ...
    def stream(self, source: Source) -> Iterable[dict]: ...
    def save_benchmark(self, source: Source, files: dict[str, str]) -> None: ...
    def counts(self) -> dict: ...
    def verify(self) -> dict: ...
    def document(self, source: Source, doc_id: str) -> dict | None: ...


class Queue(Protocol):
    def recover(self, max_attempts: int) -> None: ...
    def schedule(self, schedules: tuple[Schedule, ...]) -> None: ...
    def enqueue_publications(self) -> None: ...
    def claim(self, job_id: str | None = None, *, allowed=None) -> Job | None: ...
    def progress(self, job: Job, stage: str) -> None: ...
    def finish(self, job: Job, result: dict) -> None: ...
    def fail(self, job: Job, error: str, delay: int | None) -> None: ...
    def submit(self, task: Task, payload: dict) -> str: ...
