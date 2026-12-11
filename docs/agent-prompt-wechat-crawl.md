# Agent 提示词：微信公众号正文采集（当前可用配置）

> 用途：把本文件整段交给另一个 agent（可在另一台机器上），让它复现同一套可工作的采集配置。
> 本文件不包含任何密钥；凭据通过环境变量或本机 `.env` 提供。

> **⚠ 任务范围（必须遵守）**：只采集用户当次指定的 **10–20 个公众号**（当前为 5 个 worker 组，
> 分组见 `/tmp/wechat-5groups-final2.json`）。`wx_jobs` 里的 13.8 万条 URL / 54 个账号是导入库存，
> 不是本轮任务；不要为其余账号另开 worker。"爬到所有 URL 都爬过一遍"指这 20 个号自己的全部 URL。

---

## 角色与目标

你是一名数据采集工程师。目标：用本仓库的 `tools/ccnu_wechat_datax.py` 批量抓取指定微信公众号的文章正文，写入 SQLite。遵守风控纪律：串行低频、验证页快速跳过、限流立即停批、不自动解验证码。

## 环境

- 操作系统：macOS（Apple Silicon）或 Ubuntu 24.04
- Python：`/opt/homebrew/bin/python3.14`（3.11+ 即可）
- Node.js：v25（`node -v`）；Chrome：本机安装的 Google Chrome（不是 Playwright 自带 Chromium）
- 仓库：`/Users/liweiwei/Desktop/ccnu_data`（或你的克隆路径）
- 依赖：`npm ci --prefix tools/ccnu_pilot`
- 运行版本：`be205e8`（tag `v0.3.3-wechat-fast-start` 之后的提交，含两级验证轮换）

## 数据位置

- 数据库（唯一权威副本）：`data/ccnu_wechat_datax/single-account-test/pilot.sqlite3`
- 正文唯一副本：`documents.body`；HTML 不落盘，哈希在 `wx_versions.raw_hash`
- 导出：`python3.14 -I tools/ccnu_wechat_compact.py consolidate --write`
- `data/` 和 `.env` 在 `.gitignore` 中，不会进入 git

## 工作配置（config-ccnu-main.json）

```json
{
  "db_path": "data/ccnu_wechat_datax/single-account-test/pilot.sqlite3",
  "output_dir": "data/ccnu_wechat_datax/single-account-test/output",
  "tabs": ["articles"],
  "headless": false,
  "verify_wait_seconds": 5,
  "auto_restart": true,
  "max_crash_restarts": 5,
  "crash_cooldown_seconds": 60,
  "verification_retries": 1000,
  "verification_cooldown_seconds": 60,
  "restart_cap_per_hour": 100,
  "blink_automation_off": true,
  "max_article_attempts": 3,
  "max_verification_skips": 10,
  "article_timeout_seconds": 8,
  "min_gap_seconds": 3.5
}
```

含义：
- 全局请求间隔 3.5 秒（SQLite `requests` 表全局预约，多 worker 共享）
- 验证页等待 5 秒后跳过，连续 10 次验证触发该 worker 的轮换（不写全局停批）
- 轮换：第 1 次→关浏览器、销毁 profile、冷却 60 秒、同 IP 新 profile；
  第 2 次→再调用 `--proxy-api` 提取新 IP 继续（之后每两轮换一次 IP）
- 单篇超时 8 秒（走代理时建议 CLI 覆盖为 20 秒）
- 有界面运行（`headless: false`）；无头与有界面的等价性未做 A/B

## 账号必须先登记（否则 worker 拿到 0 条任务）

`wx_accounts` 要有账号记录，`wx_dx_inputs` 要有名称登记；两者缺一，父进程按名称解析不到账号。

```sql
-- 检查
SELECT name, original_id, account_id, status FROM wx_dx_inputs WHERE name='<公众号名>';
SELECT account_id, json_extract(metadata,'$.display_name') FROM wx_accounts WHERE account_id='<WXA-ID>';
```

`WXA-` ID 规则：`WXA-` + `sha256(original_id)[:16]`（与 DataX 发现流程一致）。手动导入 URL 时还要写 `wx_url_import_articles`（列表证据），否则抓取时会被判身份不符。

## 名单文件格式

```json
[
  {"account_name": "华中师范大学计算机学院", "original_id": "gh_3f257a5c306f"}
]
```

## 代理（快代理 dps，可选）

```sh
export KDL_API='https://dps.kdlapi.com/api/getdps/?secret_id=<SECRET>&signature=<SIG>&num=1&format=json&sep=1&is_filter_overseas=1'
export PROXY_AUTH='<user>:<pass>'
```

- 提取 API 有**调用方 IP 白名单**：报 `code:-108 ip whitelist not match` 时，把当前出口 IP 加进控制台白名单。
- 初始 IP 用 `--proxy "http://<user>:<pass>@<ip>:<port>"`；轮换用 `--proxy-api "$KDL_API" --proxy-auth "$PROXY_AUTH"`。
- 选型经验：移动/住宅 IP（河南/山东/广东移动）20 篇测试成功率 70–80%；机房 IP（阿里云、动态 DC 池）0/5，基本全验证。
- Chromium 只接受 `socks5://`（`socks5h` 会自动映射）；SSH 隧道示例：`ssh -N -D 127.0.0.1:1080 <user>@<server>`，然后 `--proxy socks5://127.0.0.1:1080`。

## 命令

单 worker（直连或固定代理）：

```sh
CCNU_ACCOUNT_IDS='["<WXA-ID>"]' python3.14 -X utf8 -u tools/ccnu_wechat_datax.py fetch \
  --config data/ccnu_wechat_datax/single-account-test/config-ccnu-main.json \
  --names /tmp/names-<account>.json \
  --browser-limit 3000 --verify-wait 5 --article-timeout 20 \
  --resume-browser --retry-failed \
  --profile /tmp/cs-direct
```

代理 worker（两级轮换）：

```sh
CCNU_ACCOUNT_IDS='["<WXA-ID>"]' python3.14 -X utf8 -u tools/ccnu_wechat_datax.py fetch \
  --config data/ccnu_wechat_datax/single-account-test/config-ccnu-main.json \
  --names /tmp/names-<account>.json \
  --browser-limit 3000 --verify-wait 5 --article-timeout 20 \
  --resume-browser --retry-failed --shard 2/0 --profile /tmp/cs-rotate-proxy \
  --proxy "http://<user>:<pass>@<ip>:<port>" \
  --proxy-api "$KDL_API" --proxy-auth "$PROXY_AUTH"
```

多 IP 并行：N 个进程，每个 `--shard N/i`、各自一个 `--proxy`、各自 profile。
shard 子进程不抢采集锁，也不重写账号；父进程不要同时运行。

## 监控 SQL

```sql
-- 逐账号状态
SELECT expected_account, status, COUNT(*) FROM wx_jobs GROUP BY 1,2 ORDER BY 1;
-- 本轮结果分布
SELECT outcome, COUNT(*) FROM requests
WHERE host='mp.weixin.qq.com' AND started > strftime('%s','now','-30 minutes') GROUP BY 1;
-- 是否存在全局停批（rate_limited/needs_login 才应出现）
SELECT * FROM host_pauses;
-- 正文量
SELECT COUNT(*), SUM(LENGTH(body)) FROM documents;
```

启动阶段会做账号同步；若账号与列表证据未变，会按 `wx_sync_state` 签名跳过全量重投影（秒级启动）。

## 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `attempted: 0`，任务没动 | 账号未在 `wx_dx_inputs` 登记，或 `--names` 解析不到 | 补 `wx_dx_inputs` 登记；确认账号在 `wx_accounts` |
| 全部 `browser_error: Target page ... closed` | 多开 Chrome 内存不足或窗口被关 | 单浏览器；`caffeinate -dimsu`；勿关闭窗口 |
| 全验证页（0 成功） | 出口 IP 被微信风控 | 换网络/换代理 IP；机房 IP 不可用 |
| `ERR_NO_SUPPORTED_PROXIES` | 用了 `socks5h://` | 改成 `socks5://` |
| `database is locked` 启动时 | 全量重投影 | 已有签名跳过；并发启动时等 30 秒忙等 |
| `code:-108 ip whitelist not match` | 快代理白名单 | 控制台加入当前出口 IP |
| `/tmp/names-*.json` 不存在 | 系统清理 /tmp | 名单文件放固定目录，不用 /tmp |

## 纪律

- 不自动解验证码、不伪造身份、不把 `data/` 或 `.env` 提交到 git。
- `rate_limited`/`needs_login` 立即停批，交人工；不自动重开。
- 无头模式未经 A/B 不启用；生产用有界面。
- 每个 worker 结束后删除自己的浏览器 profile（本仓库轮换时会自动删除上一个 restart profile）。
