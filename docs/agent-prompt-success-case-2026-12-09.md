# Agent 提示词：微信采集成功案例（2026-12-09 实测）

> 把本文件整段交给另一台机器上的 agent。这是**已跑通**的配置与操作流程，照着改参数即可复现。
> 不含密钥；`<...>` 和 `$VAR` 由操作者从本机 `.env` 或控制台填入。

---

## 一、案例结果（可对照的基线）

| 指标 | 数值 |
|---|---|
| 任务范围 | 20 个公众号，19,554 条 URL |
| 已完成 | 10,335 条（52.9%） |
| 正文 | 10,267 篇 |
| 最近 10 分钟 | 18.4 篇/分钟，成功率 71% |
| 最近 30 分钟 | 18.3 篇/分钟，成功率 73% |
| 单出口好 IP | 83–87% 成功率 |
| 坏 IP | 0%，6–10 次请求内被自动淘汰 |

## 二、跑通的配置（逐项一致）

- Python ≥3.11、Node ≥18、**本机 Google Chrome（有界面）**
- `npm ci --prefix tools/ccnu_pilot`
- 仓库版本：`v0.5-wechat-window-rotate` 之后（含按 IP 分桶节流、窗口轮换、5 连错换 IP）
- 数据库：`data/ccnu_wechat_datax/single-account-test/pilot.sqlite3`（必须从现有机器拷贝，`data/` 不在 git）

`config-ccnu-main.json` 关键项：

```json
{
  "headless": false,
  "verify_wait_seconds": 5,
  "article_timeout_seconds": 20,
  "min_gap_seconds": 3.5,
  "max_verification_skips": 10,
  "verification_window": 10,
  "verification_window_max": 5,
  "verification_cooldown_seconds": 60,
  "crash_cooldown_seconds": 60,
  "restart_cap_per_hour": 100,
  "verification_retries": 1000,
  "max_article_attempts": 3,
  "auto_restart": true,
  "blink_automation_off": true
}
```

策略：
- **每出口 IP 独立 3.5 秒**（`requests` 表按 `(host,bucket)` 预约，bucket=代理地址）；
- 验证页等 5 秒跳过；**最近 10 次请求验证 >5 次 → 换 IP**；
- 连续 5 次浏览器错误 → 换 IP；
- 换 IP 时销毁 profile、冷却 60 秒、新建 profile、失败项重新入队；
- 进程退出后 10 分钟由 supervisor 重启，直到队列清空。

## 三、代理：巨量 IP（本案例证明可用的产品线）

提取链接模板（**签名与 URL 参数绑定，不能改 num/加参数**）：

```
http://v2.api.juliangip.com/company/dynamic/getips?auto_white=1&filter=1&isp=1&num=1&pt=1&result_type=json&split=1&trade_no=<TRADE_NO>&sign=<SIGN>
```

- 要多个 IP 就**重复调用同一条链接**（每次返回 1 个）；
- 认证方式：`<TRADE_NO>:<API_KEY>`，代理地址写成 `http://<TRADE_NO>:<API_KEY>@<ip>:<port>`；
- `auto_white=1` 会把调用方当前出口 IP 自动加入白名单；白名单通常限 5 个，满了要先删旧的；
- 响应：`{"code":200,"data":{"proxy_list":["ip:port"]}}`，剩余量看 `surplus_quantity`。

**选 IP 经验**：抽出后先 `curl -x` 测微信首页，返回 200 的才用；每 IP 前 10 次请求验证率 >50% 就直接丢弃重抽。

## 四、启动脚本（4 个 worker，全部代理）

```bash
#!/bin/bash
cd <仓库>
PY=python3
CFG=data/ccnu_wechat_datax/single-account-test/config-ccnu-main.json
DB=data/ccnu_wechat_datax/single-account-test/pilot.sqlite3
JL='http://v2.api.juliangip.com/company/dynamic/getips?auto_white=1&filter=1&isp=1&num=1&pt=1&result_type=json&split=1&trade_no=<TRADE_NO>&sign=<SIGN>'
AUTH='<TRADE_NO>:<API_KEY>'
DEADLINE=$(( $(date +%s) + 86400 ))
BASE=(--config "$CFG" --browser-limit 6000 --verify-wait 5 --article-timeout 20 \
      --resume-browser --retry-failed --shard 1/0)

run_w () {
  local idx=$1 proxy=$2 ids=$3 names=$4
  while [ $(date +%s) -lt $DEADLINE ]; do
    CCNU_ACCOUNT_IDS="$ids" caffeinate -dimsu -i "$PY" -X utf8 -u tools/ccnu_wechat_datax.py fetch "${BASE[@]}" \
      --names "$names" --profile /tmp/n$idx \
      --proxy "http://$AUTH@$proxy" --proxy-api "$JL" --proxy-auth "$AUTH" >> "/tmp/n$idx-$(date +%Y%m%d).log" 2>&1
    left=$(sqlite3 "$DB" "select count(*) from wx_jobs where status in ('pending','needs_verification','timeout','failed','browser_error') and expected_account in ($ids_sql)")
    [ "$left" -eq 0 ] && break
    [ $(date +%s) -ge $DEADLINE ] && break
    sleep 600
  done
}
# 每组用不相交的公众号集合（CCNU_ACCOUNT_IDS 为 JSON 数组字符串）
run_w 1 "<ip1:port>" '["<WXA-ID>"]' /tmp/names-n1.json &
run_w 2 "<ip2:port>" '["<WXA-ID>","<WXA-ID>"]' /tmp/names-n2.json &
run_w 3 "<ip3:port>" '["<WXA-ID>"]' /tmp/names-n3.json &
wait
```

要点：
- **`--shard 1/0` 必带**：跳过采集锁；不带会与其它 worker 抢锁；
- 所有 worker 的公众号集合必须**互不相交**，否则重复抓取；
- `--profile` 放仓库外（/tmp 或 ~/wechat），别放 `data/`；
- 不要用单进程（不带 `--shard`）跑大库：启动会做全量账号投影，锁库数分钟，把其他 worker 卡死。

## 五、启动后 5 分钟自检

```sql
-- 有成功请求
SELECT outcome, COUNT(*) FROM requests WHERE host='mp.weixin.qq.com'
 AND started > strftime('%s','now','-10 minutes') GROUP BY outcome;
-- 分桶生效（应看到多个 bucket，同 bucket 间隔 >=3.5s）
SELECT bucket, COUNT(*), MIN(started), MAX(started) FROM requests
 WHERE host='mp.weixin.qq.com' GROUP BY bucket;
-- 无全局停批
SELECT * FROM host_pauses;
```

进度表：

```sh
python3.14 -I tools/ccnu_wechat_progress.py --names <任务名单.json>
```

## 六、本案例踩过的坑（照抄可避免）

| 现象 | 原因 | 处理 |
|---|---|---|
| `attempted: 0` | 账号未在 `wx_dx_inputs` 登记，或 `--names` 解析不到 | 补登记；确认账号在 `wx_accounts` |
| 全 `browser_error`（TUNNEL/ABORTED/INTERNET_DISCONNECTED） | 代理 IP 过期或本机网络抖动 | 抽新 IP；curl 先测 |
| 全 `needs_verification` | 抽到脏 IP（与机器无关） | 前 10 次验证率 >50% 立即换 |
| `ERR_NO_SUPPORTED_PROXIES` | 用了 `socks5h://` | 改 `socks5://` |
| 提取 API 401 | 改了 `num` 或加了参数 | 用原样链接，重复调用 |
| 提取 API `-108/白名单` | 名额满或出口未绑定 | 删旧 IP / 用 `auto_white` |
| 启动锁库数分钟 | 单进程全量投影 | 一律加 `--shard` |
| 验证页等不到人 | `--verify-wait` 太短 | 需要人工验证时单独开 300 秒窗口 |

## 七、纪律

- 有界面运行；无头实测成功率仅 4.5%，不要用；
- 不自动解验证码；`rate_limited`/`needs_login` 立即停批留人工；
- 图片请求已在代码层中止（只保留验证码资源），正文只存 `documents.body`；
- 代理与提取密钥只从环境变量/`.env` 读取，不进 git。
