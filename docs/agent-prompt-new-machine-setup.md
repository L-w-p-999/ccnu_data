# Agent 提示词：在新机器上配置同一套微信采集环境

> 把本文件整段交给另一台机器上的 agent。目标：让新机器跑出与现有机器**同样**的配置与成功率。
> 不含任何密钥；凡出现 `<...>` 或 `$VAR` 的地方，由操作者从本机 `.env` 或环境变量提供。

---

## 0. 背景结论（先读，避免走弯路）

- 这套爬虫的成败主要取决于**出口 IP**，其次是**浏览器是否有界面**。代码相同不代表结果相同。
- 必须复制的不只是代码：**数据库 `pilot.sqlite3` 必须带过去**（`data/` 在 gitignore 里）。
- 默认配置：全局间隔 3.5 秒、验证页等 5 秒跳过、连续 10 次验证换 profile、连续 5 次浏览器错误立即换 IP。
- 生产用**有界面** Chrome；无头模式未经 A/B，不要用。

## 1. 环境依赖

```sh
# macOS
xcode-select --install 2>/dev/null || true
brew install node python@3.14        # 或任意 Python >= 3.11
# 必须安装 Google Chrome（代码用 channel=chrome，不是 Playwright 自带 Chromium）
ls "/Applications/Google Chrome.app" || echo "缺少 Chrome"

# 仓库与依赖
git clone git@github.com:L-w-p-999/ccnu_data.git ccnu_data
cd ccnu_data
npm ci --prefix tools/ccnu_pilot
node -v && python3 --version
```

## 2. 复制数据库（最容易漏的一步）

```sh
# 从现有机器拷贝（约 1 GB；也可以只拷 pilot.sqlite3）
scp <user>@<现有机器>:~/Desktop/ccnu_data/data/ccnu_wechat_datax/single-account-test/pilot.sqlite3 \
    data/ccnu_wechat_datax/single-account-test/pilot.sqlite3
```

校验：

```sh
sqlite3 data/ccnu_wechat_datax/single-account-test/pilot.sqlite3 \
  "select expected_account,status,count(*) from wx_jobs group by 1,2 order by 1 limit 15;"
sqlite3 ... "select name,account_id,original_id from wx_dx_inputs;"
```

如果没有 `wx_dx_inputs` 中目标账号的记录，父进程按名称解析不到账号，worker 会拿到 0 条任务（日志 `attempted: 0`）。

## 3. 配置文件（逐字段一致）

`data/ccnu_wechat_datax/single-account-test/config-ccnu-main.json`：

```json
{
  "db_path": "data/ccnu_wechat_datax/single-account-test/pilot.sqlite3",
  "output_dir": "data/ccnu_wechat_datax/single-account-test/output",
  "names_path": "data/ccnu_wechat_datax/single-account-test/names-ccnu-main.json",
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

关键项说明：
- `headless:false`：必须有图形会话；
- `blink_automation_off:true`：去掉 `navigator.webdriver`（降低验证率）；
- `min_gap_seconds:3.5`：全局请求槽位预约（所有 worker 共享 SQLite `requests` 表）；
- `max_verification_skips:10`：连续 10 次验证触发 worker 轮换（不写全局停批）；
- 走代理时命令行把单篇超时覆盖成 20 秒（3M/高延迟线路更稳）。

## 4. 名单文件（放固定目录，不要放 /tmp）

```json
[
  {"account_name": "华中师范大学计算机学院", "original_id": "gh_3f257a5c306f"}
]
```

`/tmp` 会被系统清理，本机已因此失败过两次。

## 5. 代理配置（快代理 dps，可选）

```sh
export KDL_API='https://dps.kdlapi.com/api/getdps/?secret_id=<SECRET>&signature=<SIG>&num=1&format=json&sep=1&is_filter_overseas=1'
export PROXY_AUTH='<user>:<pass>'
```

- 提取 API 会校验**调用方 IP 白名单**，报 `code:-108 ip whitelist not match` 时，把新机器的出口 IP 加到控制台白名单；
- 只提取 IP 不够，必须真实浏览器试抓：抽到 IP 后先跑 10 篇，成功率 < 50% 立刻丢弃重抽；
- 经验：移动/住宅 IP 约 70–80%；机房 IP（阿里云、动态 DC 池）基本 0%。

## 6. 运行命令（两 worker 示例：代理 + 直连）

```sh
BASE=(--config data/ccnu_wechat_datax/single-account-test/config-ccnu-main.json \
      --names ~/wechat/names-jisuanji.json \
      --browser-limit 3000 --verify-wait 5 --article-timeout 20 \
      --resume-browser --retry-failed)

# 4/0：代理 worker（5 连浏览器错误自动换 IP；10 连验证换 profile）
CCNU_ACCOUNT_IDS='["WXA-1d402e28b5b7a40e"]' caffeinate -dimsu -i python3 -X utf8 -u tools/ccnu_wechat_datax.py fetch "${BASE[@]}" \
  --shard 2/0 --profile ~/wechat/profile-proxy \
  --proxy "http://$PROXY_AUTH@<ip>:<port>" \
  --proxy-api "$KDL_API" --proxy-auth "$PROXY_AUTH"

# 2/1：直连 worker（用本机出口 IP）
CCNU_ACCOUNT_IDS='["WXA-1d402e28b5b7a40e"]' caffeinate -dimsu -i python3 -X utf8 -u tools/ccnu_wechat_datax.py fetch "${BASE[@]}" \
  --shard 2/1 --profile ~/wechat/profile-direct
```

要点：
- `--shard N/i` 按 rowid 分片，**所有并行 worker 的 N 必须一致**，否则会重复/漏抓；
- shard 子进程不抢采集锁、不重写账号表；
- 每个 worker 独立 `--profile` 和独立代理 IP；
- 验证/错误轮换是 **worker 级**的，不会写 `host_pauses` 拖停其他 worker。

## 7. 启动后 5 分钟内必须确认

```sh
# 1) 有任务在动（attempted 不为 0）
sqlite3 data/ccnu_wechat_datax/single-account-test/pilot.sqlite3 \
 "select status,count(*) from wx_jobs where expected_account='<WXA-ID>' group by status;"

# 2) 有成功请求
sqlite3 ... "select outcome,count(*) from requests where host='mp.weixin.qq.com' \
 and started > strftime('%s','now','-10 minutes') group by outcome;"

# 3) 没有全局停批
sqlite3 ... "select * from host_pauses;"
```

## 8. 故障对照表

| 现象 | 原因 | 处理 |
|---|---|---|
| `attempted: 0` | 数据库/账号/名单缺失 | 拷库；补 `wx_dx_inputs`；检查 `--names` |
| `Chrome工作进程未启动` | 无界面会话 / 缺 Chrome | 登录桌面；装 Google Chrome |
| 全部 `needs_verification` | 出口 IP 被风控 / 无头 / blink 未开 | 换 IP；关无头；加 `--blink-off` |
| `ERR_NO_SUPPORTED_PROXIES` | 用了 `socks5h://` | 改 `socks5://` |
| `ERR_TUNNEL_CONNECTION_FAILED` | 代理 IP 失效 | 依赖 5 连错自动换 IP；或手动重提 |
| 启动锁库数分钟 | 首次全量账号投影 | 之后的启动按签名跳过 |
| `-108 ip whitelist not match` | 快代理白名单 | 加入新机器出口 IP |

## 9. 纪律

- 不自动解验证码；`rate_limited` / `needs_login` 立即停批留人工；
- 不把 `data/`、`.env`、代理密钥提交到 git；
- 大流量代理按量计费，先 10 篇小样本再放量；
- 换机器后先做**同 IP、同 URL、各 10 篇**的对照，确认差异来自环境还是 IP。
