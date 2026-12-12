# 微信采集策略与代码路径地图（稳定版 v0.4）

> 目标：让另一台电脑上的 agent 在 10 分钟内理解当前策略并在哪里改/在哪里看，按同样方式运行。
> 版本：`60379a9`，标签 `v0.4-wechat-perip-throttle`。本文件不含密钥。

> **⚠ 任务范围（2026-12-11 用户明确要求，勿搞错）**
> 当前只爬 **5 个 worker 组、约 20 个公众号**（分组见 `/tmp/wechat-5groups-final2.json`）。
> `wx_jobs` 里的 13.8 万条 URL / 54 个账号是导入库存，**不是本轮任务**；"爬到所有 URL 都爬过一遍"
> 指的是这 20 个号自己的全部 URL。不要为其余 34 个账号另开 worker，不要擅自增加并发。

---

## 一、策略总览（一句话）

**每个出口 IP 独立 3.5 秒节流；每 worker 一个浏览器；最近 10 次里验证超过 5 次或连续 5 次验证就换 profile，第二轮换 IP；连续 5 次浏览器错误立即换 IP 并重试。**

| 场景 | 动作 | 冷却 | 换 IP |
|---|---|---|---|
| **最近 10 次请求里验证页超过 5 次** | 关浏览器、销毁 profile、重建、失败项重试 | 60 秒 | **立即换** |
| 连续 5 次验证页（兜底规则，当前配置） | 关浏览器、销毁 profile、重建 | 60 秒 | 第 1 次不换；第 2 次换（此后每 2 次换一次） |
| 连续 5 次浏览器错误（如 `ERR_TUNNEL_CONNECTION_FAILED`） | 关浏览器、销毁 profile、重建、失败项重新入队 | 60 秒 | **立即换** |
| `rate_limited` / `needs_login` | 写全局 `host_pauses`，全部停批 | — | 留人工 |
| 单篇超时（默认 20 秒） | 标 `timeout`，下一篇 | — | — |
| 验证页单次 | 等 5 秒，标 `needs_verification`，下一篇 | — | — |

**两个关键设计**：
1. **节流按出口分桶**：`requests.bucket` = 代理地址（或 `direct`），同一 IP 内 3.5 秒，不同 IP 互不排队；
2. **验证/错误轮换是 worker 级**：不写全局停批，一个 IP 被验证不会拖停其他 worker。

## 二、决策流程（代码实际路径）

```
fetch_batch() 逐篇循环
 ├─ collect_url() 预约请求槽（按 bucket）→ 浏览器取正文
 │    ├─ ok                → 入库，继续
 │    ├─ needs_verification → 连续验证+1；≤10 继续下一篇
 │    │                       最近 10 次中验证 >5 且 verification_rotate
 │    │                         → 返回 rotate/verification_window_rotate
 │    │                       连续 >10 且 verification_rotate
 │    │                         → 返回 rotate/verification_rotate
 │    ├─ browser_error      → 连续错误+1；≥5 且 error_rotate → 返回 rotate/browser_error_rotate
 │    ├─ timeout           → 标 timeout，继续
 │    └─ rate_limited/needs_login → 写 host_pauses，返回 paused
 └─ fetch_batch_resilient() 处理返回状态
      ├─ rotate + verification_rotate：
      │    冷却 verification_cooldown_seconds → 换 profile
      │    验证轮换计数 +1；偶数次 → proxy_provider() 取新 IP
      ├─ rotate + browser_error_rotate：
      │    冷却 crash_cooldown_seconds → 换 profile → 立即取新 IP → retry_failed
      ├─ paused(rate_limited/needs_login) → 停止
      └─ ok / 无 pending → 退出
```

## 三、代码路径地图（改策略看这里）

| 关注点 | 文件:行 | 说明 |
|---|---|---|
| **按 IP 节流预约** | `tools/ccnu_pilot/storage.py:87` `record_request` | `BEGIN IMMEDIATE` 内按 `(host, bucket)` 取 `MAX(started)` 再预约 `+min_gap` |
| 最近请求时间 | `tools/ccnu_pilot/storage.py:79` `last_request` | 带 `bucket` 过滤 |
| 请求前等待 | `tools/ccnu_wechat/browser.py:36` `collect_url` | `throttle_key = proxy.server or 'direct'`；睡眠到预约时刻 |
| 验证页跳过/轮换触发 | `tools/ccnu_wechat/browser_batch.py:160` `fetch_batch` | `consecutive_verifications`、`max_verification_skips`、`verification_rotate` |
| **5 连错换 IP 触发** | 同上 | `consecutive_errors`、`error_rotate`、`max_consecutive_errors` |
| 轮换主循环 | `browser_batch.py:369` `fetch_batch_resilient` | 冷却、换 profile、计数、取新 IP、retry_failed |
| 验证轮换奇偶 | `browser_batch.py:360` `rotated_proxy` | 第 2、4、6… 次验证轮换才换 IP |
| 旧 profile 清理 | `browser_batch.py:411` `rotate_from` | 换新时删除上一个 `.restartN`，保留基础 profile |
| 分片/账号范围 | `browser_batch.py:346` `_scope` | `expected_account IN (...)` + `rowid % N = i` |
| CLI 代理解析 | `tools/ccnu_wechat_datax.py:24` `parse_proxy` | http(s)/socks5(h)，socks5h 映射 socks5 |
| 快代理取 IP | `tools/ccnu_wechat_datax.py:44` `kdl_proxy_provider` | 解析 `data.proxy_list[0]`，失败返回 None |
| 单进程入口 | `ccnu_wechat_datax.py:160` `_run_one` | shard 子进程跳过账号同步 |
| 多进程入口 | `ccnu_wechat_datax.py:211` `_parallel_fetch` | by_account / rowid 分片，逐 worker 传 proxy |
| 浏览器启动参数 | `tools/ccnu_wechat/browser_worker.cjs` `createWorker` | Chrome、headless、proxy、viewport、blink、路由白名单 |
| 验证页识别/超时 | `tools/ccnu_wechat/browser.cjs` `readArticle` | `wappoc_appmsgcaptcha`、`verify_wait_seconds`、`article_timeout_seconds` |

## 四、配置项 → 行为对照

| 配置 | 默认 | 作用 |
|---|---|---|
| `min_gap_seconds` | 3.5 | 每个出口 IP 的最小请求间隔 |
| `verify_wait_seconds` | 5 | 验证页等待秒数，超时切下一篇 |
| `verification_window` / `verification_window_max` | 10 / 5 | 最近 10 次请求中验证 >5 次 → 立即换 IP |
| `max_verification_skips` | 5 | 连续验证达到该次数即轮换（窗口规则也常先触发） |
| `verification_cooldown_seconds` | 60 | 验证轮换冷却 |
| `verification_retries` | 1000 | 轮换次数上限（实际由 restart_cap 约束） |
| `crash_cooldown_seconds` | 60 | 浏览器错误轮换冷却 |
| `max_consecutive_errors` | 5（代码默认） | 连续浏览器错误阈值 |
| `restart_cap_per_hour` | 100 | 每小时轮换次数上限 |
| `article_timeout_seconds` | 8（CLI 常覆盖 20） | 单篇取正文超时 |
| `headless` | false | 必须 false（无头成功率实测 4.5% vs 75%） |
| `blink_automation_off` | true | 去 `navigator.webdriver` |

CLI 覆盖：`--min-gap`、`--verify-wait`、`--article-timeout`、`--max-verification-skips`、`--proxy`、`--proxy-api`、`--proxy-auth`、`--headless`、`--shard`、`--profile`。

## 五、执行步骤（新机器）

1. 依赖：Python ≥3.11、Node ≥18、**Google Chrome**、`npm ci --prefix tools/ccnu_pilot`；
2. 数据库：**必须从现有机器拷贝 `pilot.sqlite3`**（`data/` 不在 git 里）；
3. 账号：目标账号需在 `wx_accounts` 与 `wx_dx_inputs` 中登记（否则 `attempted: 0`）；
4. 名单文件放固定目录（不要 `/tmp`）：
   ```json
   [{"account_name": "华中师范大学计算机学院", "original_id": "gh_3f257a5c306f"}]
   ```
5. 启动（N 个 worker，shard 总数必须一致）：
   ```sh
   CCNU_ACCOUNT_IDS='["<WXA-ID>"]' caffeinate -dimsu -i python3 -X utf8 -u tools/ccnu_wechat_datax.py fetch \
     --config <config.json> --names <names.json> \
     --browser-limit 3000 --verify-wait 5 --article-timeout 20 \
     --resume-browser --retry-failed --shard <N>/<i> --profile ~/wechat/profile-<i> \
     --proxy "http://<user>:<pass>@<ip>:<port>" --proxy-api "$KDL_API" --proxy-auth "<user>:<pass>"
   ```
   直连 worker 去掉 `--proxy/--proxy-api/--proxy-auth`。

## 六、运行中怎么验证策略生效

```sql
-- 1) 分桶是否生效：应看到多个 bucket，且同一 bucket 内间隔 >=3.5s
SELECT bucket, COUNT(*), MIN(datetime(started,'unixepoch','localtime')), MAX(datetime(started,'unixepoch','localtime'))
FROM requests WHERE host='mp.weixin.qq.com' GROUP BY bucket;

-- 2) 同一时刻是否有不同 bucket 并发
SELECT datetime(started,'unixepoch','localtime') t, COUNT(DISTINCT bucket) b FROM requests
WHERE host='mp.weixin.qq.com' GROUP BY t HAVING b>1 LIMIT 5;

-- 3) 是否被全局停批（只应在 rate_limited/needs_login 出现）
SELECT * FROM host_pauses;

-- 4) 轮换计数（进程退出后的日志）
--    "verification_rotations" / "error_rotations" / "proxy_rotations"
```

## 七、不变量（改代码时不要破坏）

1. 一个 worker 一个浏览器、一个 profile、一个出口；
2. 并行 worker 的 `--shard N/i` 中 N 必须相同；
3. 验证/错误轮换不得写全局 `host_pauses`（否则会拖停其他 IP）；
4. `collect_url` 必须拿到 `proxy`，否则 bucket 全部退化为 `direct`（等于没解除全局排队）；
5. 有界面运行；无头只做对照实验；
6. 密钥只从环境变量/`.env` 读取，不入库、不入 git。

## 八、已知边界

- 单 worker 的实际速度 ≈ `60 / max(3.5, 页面加载秒数)`；代理延迟高时页面加载是主瓶颈；
- 4 个 worker（3 代理 + 1 直连）实测 19–22.5 次/分钟；理论上限 4×17=68，受页面加载与验证率限制；
- 16 GB / 8 核机器最多 4–5 个有头 worker；
- 动态代理 IP 会过期；5 连错自动换 IP 依赖 `--proxy-api` 可用且白名单已放行。

---

# v0.7 更新（2026-12-11）：全局唯一指纹、按需换 IP、会话记录

## 一、当前策略（覆盖上文旧描述）

| 场景 | 动作 | 换 IP？ |
|---|---|---|
| 连续验证页（最近 10 次 >5 次，或连续 5 次兜底） | 关浏览器、销毁 profile、冷却 60 秒、**换一套全局唯一指纹**、继续抓后面的新 URL | **不换** |
| **连续 3 次浏览器错误**（`max_consecutive_errors=3`，隧道失效） | 关浏览器、销毁 profile、冷却 60 秒、**调提取 API 换 IP**、重建、重试失败项 | **换** |
| 单 URL 验证满 3 次 | 标记 `cooldown`，写入 `wx_url_cooldown` 冷却 6 小时 | 不换 |
| **同一会话对同一账号达到 `account_quota`（默认 50）** | 关浏览器、销毁 profile、冷却 60 秒、换新指纹，**不换 IP** | 不换 |
| 进程退出 | supervisor 10 分钟后重启；重启**不带** `--resume-browser --retry-failed` | — |
| `rate_limited` / `needs_login` | 全局停批留人工 | — |

## 二、浏览器指纹（v0.8：真实 Chrome 158 + macOS，语言/时区跟随出口）

**默认模式（推荐，不加 `--fingerprint-json` / `--fingerprint-family`）**：每次新建浏览器调用
`pick_fingerprint(repo, region)`，从数据库全局自增表 `wx_fingerprint_counter` 取序号，经
`fingerprint_from_index(seq, region)` 展开成一套指纹。

- 与真实机器一致：UA 固定 **Chrome 158**（本机实际版本）、platform `MacIntel`、
  mac UA 字符串；**不再伪造 WebGL**，让页面拿到真实 Apple GPU；
- 语言/时区跟随 `--fingerprint-region`：`cn` = `zh-CN`/`Asia/Shanghai`（空间 6,912 套），
  `us` = `en-US` + 美国 4 个时区（空间 27,648 套）；
- 序号先经 `(48271*seq+12345) mod FP_SPACE` 打散，相邻两次重建参数差异明显；
- 5 个 worker、反复重建共享同一个计数器，空间耗尽前不会撞同一套指纹。

参数维度（`cn` 默认）：

1. viewport（8 种 Mac 常见尺寸，1440×900…2560×1440）
2. deviceScaleFactor（2/1.5/1）
3. colorScheme（light/dark）
4. timezone（区域决定）
5. hardwareConcurrency（8/10/12）
6. deviceMemory（8/16）
7. screen 宽高（自动保证 ≥ viewport）
8. colorDepth/pixelDepth（24/30）
9. DNT 请求头（0/1）
10. sec-ch-ua / sec-ch-ua-platform / sec-ch-ua-mobile（与 UA、platform 同步）

### 账号级配额轮转（`account_quota`）

- 任务按公众号轮询排列（`_round_robin_by_account`），不会把一个号的 URL 连续堆在一起；
- 同一个浏览器会话（同一指纹 + 同一出口 IP）对同一个公众号最多尝试 `account_quota` 条，达到后
  返回 `account_quota_rotate`：销毁 profile、冷却 60 秒、换新指纹，**不换 IP**；
- 每次会话结束把每个账号的抓取条数写入 `wx_session_accounts(profile, fingerprint, account_id, count, created)`，
  可直接统计“一个指纹/IP 在一个号上抓了多少”；
- `account_quota=0` 关闭该功能，恢复旧行为；验证轮换规则仍然优先触发。

**`--fingerprint-family N` 仅用于对照实验（Windows 141–148 的旧极端族）；实测多 worker
共用 family 会撞指纹，**正常爬取不要再用**。

**每次新建浏览器写入 `wx_browser_sessions(profile, fingerprint, created)`**，可直接统计各指纹的使用次数与重建频率。

## 三、启动命令（当前可用模板）

```sh
CCNU_ACCOUNT_IDS='["<WXA-ID>", …]' caffeinate -dimsu -i python3.14 -X utf8 -u tools/ccnu_wechat_datax.py fetch \
  --config data/ccnu_wechat_datax/single-account-test/config-ccnu-main.json \
  --names <名单.json> --browser-limit 6000 --verify-wait 5 --article-timeout 20 \
  --shard 1/0 --profile /tmp/<worker> --fingerprint-region cn \
  --proxy "http://<user>:<pass>@<ip>:<port>" \
  --proxy-api "<巨量提取链接>" --proxy-auth "<trade_no>:<apikey>"
```

- **不要加指纹参数**：默认走全局唯一指纹；
- 首次启动可加 `--resume-browser --retry-failed` 把历史验证页/超时重置重试；**后续重启不要带**；
- 每个 worker 用不相交的公众号分组，`--shard 1/0` 跳过采集锁；
- 直连 worker 去掉三个 `--proxy*` 参数即可。

## 四、看门狗语义（supervisor 里的 watchdog）

| 条件 | 含义 | 动作 |
|---|---|---|
| 本轮请求 ≥200 且 `请求数/不同 URL 数 > 3` | 同一批 URL 被反复重试（死循环） | 停 |
| 本轮内**最近 100 次**请求 0 成功 | 当前 IP 全部失效/全验证 | 停 |

两个条件都**只统计本轮开始之后**的请求（早期版本漏了这个时间下限，会被上一轮的旧记录误触发，已修）。

## 五、验证页的递归回收方案（评估）

**做法**：每轮结束后，把 `needs_verification` 的 URL 收集为一个集合，重置为 pending 后单独跑一轮；重复直到集合不再缩小。

**结论：可行，但必须加约束**：

1. 每轮只处理该集合，**每个 URL 每轮最多尝试 1 次**，不要让验证轮换把同一 URL 反复重排（这是之前死循环的根源）；
2. 递归轮数上限（建议 5 轮）；每轮的转化率 = 本轮变成 done 的数量 / 集合大小，**转化率 < 10% 就停止**，说明剩余 URL 是结构性验证（文章本身触发风控）；
3. 每轮开始重置该批 URL 的 `attempts`/`cooldown`，轮内仍按"3 次验证进冷却"保护；
4. 监控 IP 提取额度：一轮 N 条验证页大约消耗 N 次请求 + N/10 次换 IP。

**历史数据支持**：上一轮 00:51 停下时 `needs_verification` 894 条，12:48 用 `--resume-browser` 重跑一轮后，大部分转为 done（本轮结束时仅剩 422 条是新一轮产生的），**单轮转化率约 90%**，说明这个递归是能收敛的。
