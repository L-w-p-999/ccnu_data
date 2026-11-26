"""广度优先采集的请求调度。每个主机最多一个在途请求。"""

from collections import deque
from concurrent.futures import FIRST_COMPLETED, wait
import time
from urllib.parse import urlsplit

from .access import PAUSE_REASONS, classify
from .robots import Robots


class Network:
    def __init__(self, store, pool, sender, interval, workers, budget, max_per_host, *, global_interval):
        self.store = store
        self.pool = pool
        self.sender = sender
        self.interval = interval
        self.global_interval = global_interval
        self.workers = workers
        self.budget = budget
        self.max_per_host = max_per_host
        self.rules = {}
        self.finished = 0
        self.deferred = set()
        self.last_sent = store.last_request()
        self.by_host = {}
        self.counts = {}

    def layer(self, tasks, max_open, on_sitemaps=None):
        """处理同一深度的队列。生成结果时释放调度位，并允许调用方立即落盘。"""

        grouped = {}
        for task in tasks:
            host = urlsplit(task["url"]).hostname
            grouped.setdefault(host, deque()).append(task)
        active = {}
        while grouped or active:
            for host in tuple(grouped):
                queue = grouped[host]
                if not queue or host in self.deferred:
                    del grouped[host]
                    continue
                if self.max_per_host is not None and self.counts.get(host, 0) >= self.max_per_host:
                    self.deferred.add(host)
                    continue
                if self.finished + len(active) >= self.budget:
                    continue
                if len(active) >= min(self.workers, max_open()) or host in active:
                    continue
                job = queue[0]
                origin = "https://" + host
                rules = self.rules.get(host)
                parts = urlsplit(job["url"])
                path = parts.path + (f"?{parts.query}" if parts.query else "")
                if rules and not rules.allows(path):
                    queue.popleft()
                    yield job, None, "robots 禁止"
                    continue
                elapsed = time.time()
                # 恢复时读取该站最近一次请求。内存已有记录时直接复用，减少调度循环中的数据库查询。
                if host not in self.by_host:
                    self.by_host[host] = self.store.last_request(host)
                last = self.by_host[host]
                if elapsed < max(last + max(self.interval, rules.delay if rules else 0),
                                 self.last_sent + self.global_interval):
                    continue
                address = job["url"] if rules else origin + "/robots.txt"
                if rules:
                    queue.popleft()
                ident = self.store.record_request(host, address)
                self.last_sent = self.by_host[host] = time.time()
                self.counts[host] = self.counts.get(host, 0) + 1
                active[host] = (self.pool.submit(self.sender, address), ident, address, job, bool(rules))
            if active:
                done, _ = wait([entry[0] for entry in active.values()], timeout=0.18,
                               return_when=FIRST_COMPLETED)
                for host, (future, ident, address, job, content) in list(active.items()):
                    if future not in done:
                        continue
                    del active[host]
                    response = future.result()
                    self.finished += 1
                    state = classify(response)
                    pause = (host, address, state, response.retry_after) if state in PAUSE_REASONS else None
                    self.store.record_response(ident, response.code, state, pause)
                    if not content:
                        if response.code in {404, 410}:
                            self.rules[host] = Robots("")
                            continue
                        if state == "正常" and "html" not in response.content_type:
                            self.rules[host] = Robots(response.text)
                            if self.rules[host].delay <= 60:
                                if on_sitemaps:
                                    on_sitemaps(job, self.rules[host].sitemaps)
                                continue
                        grouped[host].popleft()
                        self.deferred.add(host)
                        detail = "服务器返回网页或等待间隔过长" if state == "正常" else state
                        yield job, None, state if pause else f"robots 未取得（{detail}）"
                    else:
                        if pause or response.code is None or response.code >= 500:
                            self.deferred.add(host)
                        yield job, response, state
            elif max_open() <= 0 or self.finished >= self.budget:
                break
            elif grouped:
                time.sleep(0.15)
