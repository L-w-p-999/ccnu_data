"""应用只读取一份 YAML。这里声明参数类型与离线默认值，业务代码通过参数接收配置。"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field, fields
from datetime import date
from pathlib import Path

from ccnu_app.models import VALID_POOLS, Schedule

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "configs/config.yaml"
TEMPLATE = ROOT / "configs/config.yaml.example"

# 自动、实时、批量和跳过都是同一百炼流水线的执行方式。配置校验和命令行共用此枚举。
M2_MODES = ("auto", "dashscope", "bailian-batch", "skip")
M2_POOLS = (*VALID_POOLS, "non_publicity", "all")

# 采集器的能力边界在此声明一次，配置校验、命令行和实际执行均须遵守。
# 用户可在 YAML 中调低运行参数，不能通过提高参数绕过站点并发保护。
MAX_CRAWL_WORKERS = 12
MAX_ATTACHMENT_WORKERS = 6
MAX_ATTACHMENT_BATCH = 180


def config_fields(obj) -> tuple[str, ...]:
    """让配置读取与预览共用可编辑字段，避免内部对象和凭据意外暴露在终端。"""
    # 字段是否属于这一节由元数据声明，修改日志展示方式不会改变 YAML 允许的键。
    return tuple(f.name for f in fields(obj) if f.metadata.get("config", True))


@dataclass
class StorageLimits:
    """应用库和采集库共享这组约束。仍在 YAML 的 application 中平铺，避免重复维护。"""

    disk_limit_gib: int = 40
    disk_reserve_gib: int = 20


@dataclass
class Knowledge:
    """分池、跨年政策识别与切块策略。日期是自然年边界，不是滚动天数。"""

    tier1_years: int = 3
    tier2_years: int = 2
    ephemeral_years: int = 1
    active_series_since: str = "2020-01-01"
    series_min_title_chars: int = 8
    series_max_size: int = 25
    chunk_target_chars: int = 550
    chunk_max_chars: int = 750
    chunk_overlap_chars: int = 80
    tier_by_group: dict = field(default_factory=dict)
    # 运行时和 M1 回放快照沿用“域名 -> 组名”索引，YAML 中按组维护域名列表。
    host_groups: dict[str, str] = field(default_factory=dict)
    host_responsibilities: dict = field(default_factory=dict)

    def chunks(self, hard_limit: int) -> dict:
        # 只调低验收上限时，目标长度和重叠也要同步收紧，不能产出注定无法发布的切块。
        maximum = min(self.chunk_max_chars, hard_limit)
        return dict(target_chars=min(self.chunk_target_chars, maximum), max_chars=maximum,
                    # 上限突然收紧时也限制重叠比例，避免步长变成一个字符导致切块数量暴涨。
                    overlap_chars=self.chunk_overlap_chars if self.chunk_overlap_chars < maximum else maximum // 2, hard_limit=hard_limit)


@dataclass
class PipelineConfig:
    """在一次任务中传递流水线参数，原文和加工缓存共用应用的 MySQL 连接池。"""

    web_work_dir: Path = Path("outputs/web")
    # 引擎仅在组装应用或专项命令时注入，不能由 YAML 覆盖或写入日志和快照。
    engine: object = field(default=None, repr=False, compare=False, metadata={"config": False})
    # 来源集中由顶层 sources 读取。采集和知识加工共享同一份清单，避免各自读取文件产生偏差。
    web_sources: list[dict] = field(default_factory=list, repr=False, metadata={"config": False})
    wechat_sources: list[dict] = field(default_factory=list, repr=False, metadata={"config": False})
    wechat_tabs: list[str] = field(default_factory=lambda: ["articles"])
    wechat_pages_per_account: int = 1
    wechat_daily_cents: int = 500
    wechat_monthly_cents: int = 10000
    wechat_recheck_hours: int = 72
    auto_publish: bool = False
    # 手动导出和断点续跑使用独立工作目录，常驻加工会覆盖为本批临时路径。
    export_root: Path = Path("outputs/exports")
    reports_mirror_dir: Path | None = Path("reports")
    as_of: str = ""
    seed: int = 20261126
    # 采集与附件补救（压缩包解压 + 云端 OCR）控制
    run_crawl: bool = False
    crawl_attachments_only: bool = True
    wait_for_crawl: bool = False
    crawl_poll_seconds: int = 20
    crawl_wait_timeout_seconds: int = 3600
    dashscope_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    enable_attachment_rescue: bool = False
    ocr_model: str = "qwen-vl-ocr"
    ocr_file_workers: int = 4
    ocr_page_workers: int = 4
    ocr_max_pdf_pages: int = 120
    # M2 增量语义精加工控制
    m2_backend: str = "auto"
    m2_model: str = "qwen-flash"
    m2_pool: str = "all"
    m2_max_body_chars: int = 1800
    m2_max_tokens: int = 640
    m2_batch_threshold: int = 2500
    m2_batch_max_lines: int = 30000
    m2_batch_poll_seconds: int = 30
    m2_batch_timeout_seconds: int = 86400
    m2_realtime_workers: int = 12
    m2_auto_retry_limit: int = 200
    m2_auto_retry_workers: int = 4
    # M3 验收与评测
    eval_target_cases: int = 60
    min_m2_coverage_pct: float = 95.0
    max_chunk_chars: int = 1200
    # 采集器限制。站点访问约束和程序支持的并发上限仍在采集器强制检查。
    crawl_workers: int = 12
    crawl_batch_size: int = 2000
    crawl_interval_seconds: float = 0.32
    attachment_workers: int = 4
    attachment_batch_size: int = 180

    # 内部字段由加载器分发。加工和 OCR 仅持有百炼密钥，不持有数据库密码。
    knowledge: Knowledge = field(default_factory=Knowledge, metadata={"config": False})
    limits: StorageLimits = field(default_factory=StorageLimits, metadata={"config": False})
    dashscope_api_key: str = field(default="", repr=False, metadata={"config": False})

    def dashscope_key(self, *, required: bool = False) -> str:
        """百炼实时、批处理和 OCR 共用一把密钥。离线准备和缓存命中无需密钥。"""
        key = os.getenv("DASHSCOPE_API_KEY", "").strip() or self.dashscope_api_key.strip()
        if required and not key:
            raise RuntimeError("未配置百炼密钥，请在 configs/config.yaml 的 secrets 中填写 DASHSCOPE_API_KEY")
        return key

    @property
    def dashscope_key_source(self) -> str:
        """预演时只展示来源，避免把密钥放进报告或日志。"""
        if os.getenv("DASHSCOPE_API_KEY", "").strip():
            return "env:DASHSCOPE_API_KEY"
        return "yaml:DASHSCOPE_API_KEY" if self.dashscope_key() else "missing"


@dataclass
class Settings:
    # 应用只接受 MySQL 地址。密码在建立连接时单独传给驱动，禁止写入地址。
    database: str = "mysql://ccnu_app@127.0.0.1:13306/ccnu_live"
    config_file: Path = field(default=DEFAULT_CONFIG, metadata={"config": False})
    outputs: Path = Path("outputs")
    batch_size: int = 500
    poll_seconds: int = 5
    max_attempts: int = 3
    backoff_seconds: int = 30
    max_backoff_seconds: int = 3600
    heartbeat_seconds: int = 3
    stale_seconds: int = 60
    log_size_mib: int = 5
    log_backups: int = 5
    schedules: tuple[Schedule, ...] = ()

    pipeline: PipelineConfig = field(default_factory=PipelineConfig, metadata={"config": False})
    mysql_password: str = field(default="", repr=False, metadata={"config": False})
    dataxapi_api_key: str = field(default="", repr=False, metadata={"config": False})

    @property
    def limits(self) -> StorageLimits:
        # 采集与常驻执行器使用同一实例，不在两组配置之间复制数值。
        return self.pipeline.limits

    def database_password(self) -> str:
        """密码只在创建连接时提供给驱动，不进入加工、采集和配置预览。"""
        return os.getenv("MYSQL_PASSWORD") or self.mysql_password

    def wechat_key(self) -> str:
        """公众号接口凭据仅注入公众号采集器，不传入官网和模型客户端。"""
        return os.getenv("DATAXAPI_API_KEY", "").strip() or self.dataxapi_api_key

    def redact(self, message: str) -> str:
        """日志和任务错误先脱敏再截断，同时保护本地原值和临时覆盖值。"""
        values = {self.pipeline.dashscope_api_key.strip(), self.pipeline.dashscope_key(),
                  self.mysql_password, self.database_password(), self.dataxapi_api_key, self.wechat_key()}
        for value in sorted(values - {""}, key=len, reverse=True):
            message = message.replace(value, "***")
        return message

    @classmethod
    def load(cls, filename: Path = DEFAULT_CONFIG, *, root: Path = ROOT) -> "Settings":
        from ccnu_app.config_io import read_settings

        return read_settings((root / filename).resolve(), root.resolve())

    def preview(self) -> dict:
        """显式挑选可公开字段。不要直接序列化整个配置对象，也不输出规则全文或凭据。"""
        cfg = self.pipeline
        app = {name: getattr(self, name) for name in config_fields(self)}
        app.update(asdict(self.limits))
        app["schedules"] = {s.task.value: s.interval_seconds for s in self.schedules}
        pipeline = {name: getattr(cfg, name) for name in config_fields(cfg)}
        # 预览按 YAML 的方向展示，便于直接与本地配置对照。空组没有站点，预览时省略。
        knowledge = asdict(cfg.knowledge)
        grouped = {}
        for host, group in cfg.knowledge.host_groups.items():
            grouped.setdefault(group, []).append(host)
        knowledge["host_groups"] = grouped
        return {
            "config": self.config_file, "application": app, "pipeline": pipeline,
            "knowledge": knowledge, "effective_chunks": cfg.knowledge.chunks(cfg.max_chunk_chars),
            "effective_as_of": cfg.as_of or date.today().isoformat(),
            "secrets_configured": {"DASHSCOPE_API_KEY": bool(cfg.dashscope_key()),
                                   "MYSQL_PASSWORD": bool(self.database_password()),
                                   "DATAXAPI_API_KEY": bool(self.wechat_key())},
            "sources": {"web": len(cfg.web_sources), "wechat": len(cfg.wechat_sources)},
        }
