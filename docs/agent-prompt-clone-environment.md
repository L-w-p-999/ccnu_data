# Agent 提示词：照当前环境配置另一台机器

> 把本文件整段发给另一台机器上的 agent。它描述的是**当前正在使用的环境快照**；标 `<...>` 的地方按目标机器实际情况替换。
> 不含任何密钥。

---

## 一、当前环境快照（参照值）

| 项 | 当前值 |
|---|---|
| 系统 | macOS（Apple Silicon） |
| 仓库路径 | `/Users/liweiwei/Desktop/ccnu_data` |
| Python | `/opt/homebrew/bin/python3.14`（3.14.5，3.11+ 即可） |
| Node | v25.2.1（18+ 即可） |
| 浏览器 | 本机 Google Chrome（有界面） |
| 依赖 | `tools/ccnu_pilot/node_modules`（`npm ci --prefix tools/ccnu_pilot`） |
| 代码版本 | `0ddd6b3`（含两级验证轮换、5 连错换 IP、3.5 秒默认间隔） |
| 远程 | `origin`=你的 fork；`upstream`=上游，只 fetch |
| 数据库 | `data/ccnu_wechat_datax/single-account-test/pilot.sqlite3`（约 1 GB） |
| 数据库内容 | 任务 15,741；成功 14,799；正文 14,666 篇（约 20.4 MB） |
| 输出目录 | `data/ccnu_wechat_datax/single-account-test/output` |
| 运行方式 | 每 worker 一个浏览器；全局 3.5 秒节流；有界面 |

## 二、目标机器要改的 5 个地方

1. **仓库路径**：换成目标机器的克隆路径（下文命令里的 `cd` 路径）。
2. **Python 路径**：`python3` 指向 3.11+（macOS 用 `/opt/homebrew/bin/python3.14`，Linux 用 `python3`）。
3. **数据库**：从当前机器拷贝过去（`data/` 不在 git 里）：
   ```sh
   scp <user>@<当前机器>:<仓库>/data/ccnu_wechat_datax/single-account-test/pilot.sqlite3 \
       <仓库>/data/ccnu_wechat_datax/single-account-test/pilot.sqlite3
   ```
4. **名单文件路径**：不要放 `/tmp`（会被清理），放 `~/wechat/names-<账号>.json`。
5. **代理**：见第四节；快代理提取 API 需把目标机器出口 IP 加入白名单。

## 三、必须逐字段一致的配置

`data/ccnu_wechat_datax/single-account-test/config-ccnu-main.json`：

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

- `headless:false`：必须有图形会话；无头会显著提高验证率（未做 A/B，不要用）。
- `blink_automation_off:true`：去掉 `navigator.webdriver`。这是当前和"验证风暴机器"最可能的差异点之一。
- `min_gap_seconds:3.5`：SQLite `requests` 表全局预约，所有 worker 共享。
- 走代理时命令行加 `--article-timeout 20`（覆盖配置里的 8 秒）。

## 四、代理（快代理 dps）

```sh
export KDL_API='<你的 getdps 完整 URL，含 secret_id/signature>'
export PROXY_AUTH='<user>:<pass>'
```

- 从本机 `.env` 复制这两个值，**不要写进仓库**。
- 提取 API 校验调用方 IP 白名单：报 `code:-108 ip whitelist not match` 时，把目标机器出口 IP 加进控制台白名单。
- 抽到 IP 先跑 10 篇验证：成功率 < 50% 直接丢弃重抽；移动/住宅 IP 约 70–80%，机房 IP 基本 0%。
- 当前本机验证可用的一个 IP：`115.231.184.125:12095`（出口 60.222.119.179，20 篇测试 15 成功）。动态 IP 会过期，只作对照用。

## 五、名单文件

```json
[
  {"account_name": "华中师范大学计算机学院", "original_id": "gh_3f257a5c306f"}
]
```

账号 ID 规则：`WXA-` + `sha256(original_id)[:16]`（例：`WXA-1d402e28b5b7a40e`）。
数据库里必须已有 `wx_accounts` 记录和 `wx_dx_inputs` 登记，否则父进程解析不到账号（日志 `attempted: 0`）。

## 六、启动命令（代理 + 直连各一个）

```sh
cd <仓库>
BASE=(--config data/ccnu_wechat_datax/single-account-test/config-ccnu-main.json \
      --names ~/wechat/names-jisuanji.json \
      --browser-limit 3000 --verify-wait 5 --article-timeout 20 \
      --resume-browser --retry-failed)

CCNU_ACCOUNT_IDS='["WXA-1d402e28b5b7a40e"]' caffeinate -dimsu -i python3 -X utf8 -u tools/ccnu_wechat_datax.py fetch "${BASE[@]}" \
  --shard 2/0 --profile ~/wechat/profile-proxy \
  --proxy "http://$PROXY_AUTH@<ip>:<port>" --proxy-api "$KDL_API" --proxy-auth "$PROXY_AUTH"

CCNU_ACCOUNT_IDS='["WXA-1d402e28b5b7a40e"]' caffeinate -dimsu -i python3 -X utf8 -u tools/ccnu_wechat_datax.py fetch "${BASE[@]}" \
  --shard 2/1 --profile ~/wechat/profile-direct
```

- **所有并行 worker 的 shard 总数必须一致**（这里是 2），否则重复/漏抓；
- 每个 worker 独立 `--profile`、独立代理 IP；
- 验证轮换与 5 连错换 IP 都是 worker 级，不会写全局停批。

## 七、启动后 5 分钟自检

```sh
DB=data/ccnu_wechat_datax/single-account-test/pilot.sqlite3
sqlite3 $DB "select status,count(*) from wx_jobs where expected_account='WXA-1d402e28b5b7a40e' group by status;"
sqlite3 $DB "select outcome,count(*) from requests where host='mp.weixin.qq.com' and started>strftime('%s','now','-10 minutes') group by outcome;"
sqlite3 $DB "select * from host_pauses;"
```

期望：有 `done` 增长、有 `browser:ok`、`host_pauses` 为空。

## 八、常见故障

| 现象 | 原因 | 处理 |
|---|---|---|
| `attempted: 0` | 数据库/账号/名单缺失 | 拷库、补 `wx_dx_inputs`、检查 `--names` |
| `Chrome工作进程未启动` | 无图形会话 / 缺 Chrome | 登录桌面；装 Google Chrome |
| 全 `needs_verification` | IP 风控 / 无头 / blink 未开 | 换 IP；关无头；加 `--blink-off` |
| `ERR_NO_SUPPORTED_PROXIES` | 用了 `socks5h://` | 改 `socks5://` |
| `ERR_TUNNEL_CONNECTION_FAILED` | 代理 IP 失效 | 5 连错会自动换 IP；或重提 |
| `-108 ip whitelist not match` | 快代理白名单 | 加入目标机器出口 IP |
| 启动锁库数分钟 | 首次全量账号投影 | 之后按签名跳过，秒级启动 |

## 九、纪律

- 不自动解验证码；`rate_limited`/`needs_login` 立即停批留人工；
- `data/`、`.env`、代理密钥不进 git；
- 先 10 篇小样本，再放量；换机器后做同 IP 对照实验。
