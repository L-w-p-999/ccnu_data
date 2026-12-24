"""单文件 YAML 读取与启动校验。禁止输出原始行，避免语法错误把密钥带进终端或任务日志。"""

import hashlib
import math
import os
import re
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from .config import (
    MAX_ATTACHMENT_BATCH, MAX_ATTACHMENT_WORKERS, MAX_CRAWL_WORKERS,
    M2_MODES, M2_POOLS, PipelineConfig, Settings, config_fields,
)
from .models import Schedule, Task


class _Loader(yaml.SafeLoader):
    """配置不接受重复键。PyYAML 默认保留最后一项，会掩盖误复制的配置。"""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key, _ in node.value:
            if key.tag != "tag:yaml.org,2002:str" or key.value in seen:
                raise ValueError(f"配置第 {key.start_mark.line + 1} 行存在重复键或非字符串键")
            seen.add(key.value)
        return super().construct_mapping(node, deep)


def _check_keys(name, data, allowed):
    if not isinstance(data, dict):
        raise ValueError(f"{name} 必须是键值映射")
    unknown = data.keys() - set(allowed)
    if unknown:
        raise ValueError(f"{name} 存在未知字段 {', '.join(sorted(unknown))}")


def _integer(value, name, minimum=1, maximum=2**31 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} 必须是 {minimum} 到 {maximum} 的整数")


def _path(root, value, name):
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError(f"{name} 必须是非空路径")
    return (root / value).resolve()


def _database(root, value):
    """密码独立提供。拒绝路径和其它数据库协议，避免启动时写错存储。"""
    if isinstance(value, str) and re.fullmatch(r"mysql://[\w.-]+@[\w.-]+(?::[0-9]{1,5})?/[\w-]{1,64}", value):
        # 端口超界时 urlsplit.port 自带的异常包含输入，统一转换成不回显原文的提示。
        try:
            if urlsplit(value).port != 0:
                return value
        except ValueError:
            pass
    raise ValueError("application.database 应为 mysql://用户@主机:端口/库名，密码单独填写 secrets.MYSQL_PASSWORD")


def _populate(obj, section, data, root):
    """仅允许声明过的字段。命令行在解析完成后覆写参数，环境变量限于此处的标量。"""
    names = config_fields(obj)
    _check_keys(section, data, names)
    for name in names:
        original = getattr(obj, name)
        value = data.get(name, {} if name == "schedules" else original)
        label = f"{section}.{name}"
        env = os.getenv("CCNU_" + name.upper(), "").strip()
        if env and not isinstance(original, (list, tuple, dict)):
            try:
                if type(original) is bool:
                    value = {"true": True, "false": False, "1": True, "0": False}[env.lower()]
                else:
                    value = type(original)(env) if type(original) in (float, int) else env
            except (KeyError, ValueError):
                raise ValueError(f"环境变量 CCNU_{name.upper()} 的格式错误") from None
        if name == "database":
            value = _database(root, value)
        elif isinstance(original, Path):
            if value is None and name == "reports_mirror_dir":
                setattr(obj, name, None)
                continue
            value = _path(root, value, label)
        elif name == "schedules":
            _check_keys(label, value, {t.value for t in Task})
            for task, seconds in value.items():
                _integer(seconds, f"schedules.{task}")
            value = tuple(Schedule(Task(task), seconds) for task, seconds in value.items())
        elif type(original) is int:
            zero_ok = {"seed", "m2_auto_retry_limit", "m2_batch_threshold", "disk_reserve_gib",
                       "chunk_overlap_chars", "tier1_years", "tier2_years", "ephemeral_years"}
            _integer(value, label, 0 if name in zero_ok else 1)
        elif type(original) is float:
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"{label} 必须是有限数值")
        elif name in ("as_of", "active_series_since") and type(value) is date:
            value = value.isoformat()
        elif type(value) is not type(original):
            raise ValueError(f"{label} 类型错误，需要 {type(original).__name__}")
        if isinstance(value, str) and not value.strip() and name != "as_of":
            raise ValueError(f"{label} 不可为空")
        setattr(obj, name, value)


def _check_url(name, value):
    # 不让 URL 夹带用户名、密码、查询令牌。错误信息只说明位置，不回显原始内容。
    if isinstance(value, str) and not any(c.isspace() for c in value):
        try:
            url = urlsplit(value)
            if (url.scheme in {"https", "http"} and url.hostname and url.username is None
                    and url.port != 0 and not url.query and not url.fragment):
                return
        except ValueError:
            pass
    raise ValueError(f"{name} 需要不含凭据或查询串的 HTTP(S) 地址")


def _load_sources(cfg, sources):
    """只采集清单内的来源。启动时校验全部条目，防止重复采集或把打错的字段当作默认值。"""
    _check_keys("sources", sources, {"web", "wechat"})
    originals, accounts, businesses = set(), set(), set()
    for channel, target, keys in (
        ("web", cfg.web_sources, {"name", "owner", "url"}),
        ("wechat", cfg.wechat_sources, {"name", "owner", "original_id", "biz_id", "account_id"}),
    ):
        rows = sources.get(channel, [])
        if not isinstance(rows, list):
            raise ValueError(f"sources.{channel} 必须是列表，无来源时请填 []")
        for index, row in enumerate(rows, 1):
            label = f"sources.{channel} 第 {index} 项"
            _check_keys(label, row, keys)
            if not all(isinstance(v, str) and v.strip() for v in row.values()):
                raise ValueError(f"{label} 的字段必须是非空字符串")
            item = {k: v.strip() for k, v in row.items()}
            if not (item.get("name") or item.get("owner")):
                raise ValueError(f"{label} 需要名称 name 或所属机构 owner")
            item["name"] = item.get("name") or item["owner"]
            if channel == "wechat":
                original = item.get("original_id", "")
                if not re.fullmatch(r"gh_[A-Za-z0-9_-]{1,61}", original) or original in originals:
                    raise ValueError(f"{label} 的 original_id 缺失、格式错误或重复")
                # 账号改名不能改变入库编号。仅迁移前已按其他标识分配编号的账号需要显式保留旧值。
                aid = item.setdefault("account_id", "WXA-" + hashlib.sha256(original.encode()).hexdigest()[:16])
                if not re.fullmatch(r"WXA-[0-9a-f]{16}", aid) or aid in accounts:
                    raise ValueError(f"{label} 的 account_id 格式错误或重复")
                # 同一链接标识不能映射到两个来源，避免跨号误收。
                if biz := item.get("biz_id"):
                    if biz in businesses:
                        raise ValueError(f"{label} 的 biz_id 重复，无法唯一识别公众号")
                    businesses.add(biz)
                originals.add(original)
                accounts.add(aid)
            target.append(item)
    if cfg.web_sources:
        # 手动和定时采集共用一套地址规则，包括补全根路径后再检查重复。
        from .collectors.website.links import select_seeds
        select_seeds(cfg.web_sources)


def _host_index(groups: dict, tiers: dict) -> dict[str, str]:
    """YAML 按机构分组便于维护，加载时一次性转为域名索引，正文和附件都能直接查表。"""
    index = {}
    for group, hosts in groups.items():
        if group not in tiers:
            raise ValueError(f"host_groups 的组 {group} 未在 tier_by_group 中定义")
        if not isinstance(hosts, list):
            raise ValueError(f"host_groups.{group} 必须是域名列表")
        for host in hosts:
            if not isinstance(host, str) or not host.strip() or re.search(r"[\s/:?#@]", host.strip()):
                raise ValueError(f"host_groups.{group} 请填写纯域名，不含协议、端口或路径")
            # 域名不区分大小写。同一组重复填写或不同组抢占同一域名，都应在启动时指出。
            host = host.strip().lower()
            if host in index:
                raise ValueError(f"host_groups 域名 {host} 重复，已出现在 {index[host]}，又出现在 {group}")
            index[host] = group
    return index


def validate_pipeline(cfg: PipelineConfig):
    """命令行覆盖后再检查一次，避免错拼知识池导致整批文档被跳过。"""
    if cfg.m2_pool not in M2_POOLS:
        raise ValueError("m2_pool 不支持该知识池")
    if cfg.m2_backend not in M2_MODES:
        raise ValueError(f"m2_backend 只支持百炼执行方式 {', '.join(M2_MODES)}")
    if not 0 <= cfg.min_m2_coverage_pct <= 100 or cfg.crawl_interval_seconds <= 0:
        raise ValueError("覆盖率应在 0 到 100 之间，采集间隔必须大于零")
    for name, limit in {"crawl_workers": MAX_CRAWL_WORKERS, "attachment_workers": MAX_ATTACHMENT_WORKERS,
                        "attachment_batch_size": MAX_ATTACHMENT_BATCH,
                        "m2_realtime_workers": 256,
                        "ocr_file_workers": 128, "ocr_page_workers": 128}.items():
        _integer(getattr(cfg, name), name, maximum=limit)
    _integer(cfg.wechat_pages_per_account, "wechat_pages_per_account", maximum=100)
    _check_url("dashscope_url", cfg.dashscope_url)
    # 认证头必须直达已知服务，禁止通过配置将凭据发送到 HTTP、任意主机或其他端口。
    if cfg.dashscope_url.rstrip("/") not in {
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
    }:
        raise ValueError("dashscope_url 只允许百炼官方 HTTPS 兼容接口")
    if (not cfg.wechat_tabs or any(tab not in ("articles", "videos", "images") for tab in cfg.wechat_tabs)
            or len(set(cfg.wechat_tabs)) != len(cfg.wechat_tabs)):
        raise ValueError("wechat_tabs 仅允许 articles、videos、images，不能为空或重复")
    if cfg.wechat_daily_cents > cfg.wechat_monthly_cents:
        raise ValueError("公众号每日预算不能超过每月预算")
    k = cfg.knowledge
    for stamp in (cfg.as_of or date.today().isoformat(), k.active_series_since):
        try:
            if date.fromisoformat(stamp).isoformat() != stamp:
                raise ValueError
        except ValueError:
            raise ValueError("日期应使用 YYYY-MM-DD") from None
    if k.chunk_target_chars > k.chunk_max_chars or k.chunk_overlap_chars >= k.chunk_max_chars:
        raise ValueError("目标长度不能超过正常切块上限，重叠长度必须小于该上限")
    for group, tier in k.tier_by_group.items():
        _integer(tier, f"tier_by_group.{group}", 1, 3)
    if any(not isinstance(v, str) or not v.strip() for v in k.host_responsibilities.values()):
        raise ValueError("host_responsibilities 应为主机名与非空职责说明的映射")


def read_settings(path: Path, root: Path) -> Settings:
    if not path.is_file():
        raise FileNotFoundError(f"配置文件不存在 {path}，首次使用请复制 configs/config.yaml.example")
    try:
        raw = yaml.load(path.read_text("utf-8-sig"), Loader=_Loader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"第 {mark.line + 1} 行" if mark else ""
        raise ValueError(f"配置文件 {path.name} {where} YAML 格式错误") from None
    _check_keys("配置", raw, {"application", "pipeline", "knowledge", "secrets", "sources"})
    if not raw:
        raise ValueError("配置不可为空")
    app = Settings(config_file=path)
    # 存储限制仍在 application 下填写。取出这三个字段后分别校验，未知字段不会被丢弃。
    application = raw.get("application", {})
    if not isinstance(application, dict):
        raise ValueError("application 必须是键值映射")
    application = application.copy()  # YAML 锚点可能复用同一字典，分发字段时不改动原始数据。
    limits = {k: application.pop(k) for k in config_fields(app.limits) if k in application}
    _populate(app.limits, "application", limits, root)
    _populate(app, "application", application, root)
    cfg = app.pipeline
    _populate(cfg, "pipeline", raw.get("pipeline", {}), root)
    _load_sources(cfg, raw.get("sources", {}))
    rules = cfg.knowledge
    _populate(rules, "knowledge", raw.get("knowledge", {}), root)
    rules.host_groups = _host_index(rules.host_groups, rules.tier_by_group)
    if app.stale_seconds <= app.heartbeat_seconds or app.max_backoff_seconds < app.backoff_seconds:
        raise ValueError("心跳超时应大于发送间隔，退避上限不能低于起始值")
    _integer(app.batch_size, "batch_size", maximum=5000)
    _integer(app.max_attempts, "max_attempts", maximum=20)
    validate_pipeline(cfg)

    # 模型、公众号和应用数据库只允许各自的凭据，避免拼写错误造成密钥看似配置却没有生效。
    names = {"DASHSCOPE_API_KEY", "MYSQL_PASSWORD", "DATAXAPI_API_KEY"}
    secrets = raw.get("secrets", {})
    if not isinstance(secrets, dict) or secrets.keys() - names or not all(isinstance(v, str) for v in secrets.values()):
        raise ValueError("secrets 中存在未声明的密钥名或非字符串值")
    cfg.dashscope_api_key = secrets.get("DASHSCOPE_API_KEY", "").strip()
    app.mysql_password = secrets.get("MYSQL_PASSWORD", "")
    app.dataxapi_api_key = secrets.get("DATAXAPI_API_KEY", "").strip()
    return app
