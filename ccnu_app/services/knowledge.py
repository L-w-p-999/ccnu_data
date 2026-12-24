"""统一拉取、按文章加工并写入同一个 MySQL 知识库。"""

import gzip
import json
import logging
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from ccnu_app.config import Settings
from ccnu_app.models import ArticleStore, Channel, ChannelDisabled, Job, Library, PullContext, Source, Task

Progress = Callable[[str], None]
log = logging.getLogger(__name__)


class ChannelPull:
    """每个任务只调用一个渠道。渠道能查自己的去重记录，写入事务和进度统计统一由这里管理。"""

    def __init__(self, store: ArticleStore, channels: list[Channel]):
        self.store = store
        self.channels = {Task(c.source.value): c for c in channels}
        if len(self.channels) != len(channels):
            raise ValueError("同一渠道不能注册两个采集器")

    def execute(self, task: Task, progress: Progress, job_id="") -> dict:
        channel = self.channels[task]
        source = channel.source
        context = PullContext(self.store.last_time(source), partial(self.store.known, source), progress, job_id)
        received = changed = 0
        try:
            for batch in channel.pull(context):
                changed += self.store.save(source, batch)
                received += len(batch)
        except ChannelDisabled as exc:
            log.warning("渠道 %s 跳过本轮，%s", source.value, exc)
            return {"channel": source.value, "skipped": str(exc)}
        return {"channel": source.value, "received": received, "changed": changed, **context.report}


class KnowledgeService:
    """统一调度采集、增量加工与评测，仓储和缓存由应用启动时注入。"""

    def __init__(self, settings: Settings, library: Library, pulls: ChannelPull):
        self.pulls = pulls
        self.outputs = settings.outputs
        self.cfg = settings.pipeline
        self.batch_size = min(settings.batch_size, 200)
        self.library = library

    def crawl(self):
        from ccnu_app.collectors.website.service import initial_crawl

        initial_crawl(self.cfg.engine, attachments_only=self.cfg.crawl_attachments_only,
                      config=self.cfg)

    def receive_web(self):
        """手工补采和常驻采集共用读取逻辑，允许从已恢复的原库直接构建。"""
        from ccnu_app.collectors.website.service import collected
        from ccnu_app.collectors.website.storage import Store

        articles = self.pulls.store
        with closing(Store(self.cfg.engine)) as store:
            since = articles.last_time(Source.WEB)
            return sum(articles.save(Source.WEB, batch) for batch in collected(store, since, self.batch_size))

    def process_batch(self, source: Source, rows: list[dict], progress: Progress) -> dict:
        from ccnu_app.services.pipeline import run_pipeline
        from ccnu_app.topics.snapshot import freeze_rows

        history = self.library.history(source, rows) if source == Source.WECHAT else ()
        # 单批次工作区只承载加工中间结果，重启依靠 MySQL 中的 pending 标记重新取数。
        with TemporaryDirectory(dir=self.outputs, prefix="batch-") as tmp:
            folder = Path(tmp)
            frozen = folder / "work" / "01_snapshot"
            # 快照要求 URL 唯一且有序。相邻栏目重复收录时，只把最后一条送入清洗。
            by_url = {row["url"]: row for row in rows}
            freeze_rows((by_url[url] for url in sorted(by_url)), frozen)
            # 引擎始终指向应用库，工作目录和本批 URL 只限定加工范围。
            cfg = replace(self.cfg, export_root=folder, reports_mirror_dir=None, run_crawl=False,
                          wait_for_crawl=False, enable_attachment_rescue=False)
            state = run_pipeline(
                cfg, run_id="work", reuse_snapshot=frozen, channel=source.value, history=history,
                batch_urls=tuple(by_url), batch_size=self.batch_size, on_stage=lambda stage: progress(f"{source}:{stage}"),
            )

            def read(stream):
                if "m2" not in state["stages"]:
                    return []
                path = folder / "work" / "05_delivery" / f"{stream}.jsonl.gz"
                with gzip.open(path, "rt", encoding="utf-8") as records:
                    return [json.loads(line) for line in records]

            return self.library.apply(source, read("documents"), read("chunks"), batch=rows)

    def publish(self, job: Job, progress: Progress):
        self.outputs.mkdir(parents=True, exist_ok=True)
        channels = [Source(job.payload["channel"])] if job.payload.get("channel") else list(Source)
        results = {}
        for channel in channels:
            total = {"processed": 0, "documents": 0, "updated": 0, "chunks": 0}
            while rows := self.pulls.store.pending(channel, self.batch_size):
                progress(f"{channel}:process:{total['processed']}")
                saved = self.process_batch(channel, rows, progress)
                total["processed"] += len(rows)
                for field, count in saved.items():
                    total[field] += count
            results[channel.value] = total
        return results

    def benchmark(self, source: Source) -> dict:
        from ccnu_app.evaluation.benchmark import generate_golden_benchmark

        directory = self.outputs / "eval_fixed" / source.value
        directory.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.outputs, prefix="evaluation-") as tmp:
            folder = Path(tmp)
            (folder / "kb_catalog").mkdir()
            # 当前库的题集只使用本次能核实的覆盖信息。
            (folder / "kb_catalog/coverage_gaps.json").write_text("{}", encoding="utf-8")
            with gzip.open(folder / "documents.jsonl.gz", "wt", encoding="utf-8") as handle:
                for doc in self.library.stream(source):
                    handle.write(json.dumps(doc, ensure_ascii=False) + "\n")
            summary = generate_golden_benchmark(folder, directory, seed=self.cfg.seed,
                                                target_count=self.cfg.eval_target_cases)
        self.library.save_benchmark(source, {f"eval_fixed/{name}": (directory / name).read_text("utf-8")
                                            for name in ("benchmark_summary.json", "golden_benchmark.jsonl")})
        return summary

    def execute(self, job: Job, progress: Progress) -> dict:
        if job.task in self.pulls.channels:
            return self.pulls.execute(job.task, progress, job.id)
        if job.task == Task.BUILD:
            self.receive_web()
        if job.task in (Task.PUBLISH, Task.BUILD):
            return self.publish(job, progress)
        if job.task == Task.VERIFY:
            return self.library.verify()
        if job.task == Task.CRAWL:
            progress("web:crawl")
            self.crawl()
            return {"completed": True, "changed": self.receive_web()}
        if job.task == Task.BENCHMARK:
            summaries = {}
            for name, counts in self.library.counts().items():
                if counts["documents"]:
                    progress(f"{name}:benchmark")
                    summaries[name] = self.benchmark(Source(name))
            return summaries
        raise ValueError(f"未知任务 {job.task}")
