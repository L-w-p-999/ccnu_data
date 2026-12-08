# Agent 提示词：代理抓取时的浏览器配置（照着对齐）

> 把本文件整段发给另一台机器上的 agent。目标：让那台机器的浏览器行为与当前机器一致，避免"同代码同代理却验证风暴"。
> 不含密钥；`<...>` 处按目标机器替换。

---

## 一、角色与目标

你是浏览器自动化工程师。当前机器用"本机 Google Chrome + 独立临时 profile + 独立代理出口"抓取微信文章，成功率约 70–80%。目标机器必须对齐下面每一项浏览器配置；任何一项不同都会显著改变微信的风控评分。

## 二、浏览器启动配置（逐项一致）

代码位置：`tools/ccnu_wechat/browser_worker.cjs`（`createWorker`）与 `tools/ccnu_wechat/browser.cjs`（`readArticle`）。

| 配置项 | 当前值 | 说明 |
|---|---|---|
| 浏览器 | 本机 **Google Chrome**，Playwright `launchPersistentContext`，`channel: 'chrome'` | 不是 Playwright 自带 Chromium；目标机器必须安装 Chrome |
| 界面 | `headless: false`（有界面） | 无头会显著提高验证率；未做 A/B 不要改 |
| 代理 | `launchOptions.proxy = {server, username, password}` | 浏览器全部流量走代理 |
| 视口 | 每 worker 不同：1200×900 / 1280×800 / 1366×768 / 1440×900 | 按分片序号轮换 |
| 自动化标记 | `--disable-blink-features=AutomationControlled`（即 `blink_automation_off: true`） | 去掉 `navigator.webdriver` |
| service worker | `serviceWorkers: 'block'` | |
| 下载 | `acceptDownloads: false` | |
| 浏览器超时 | 30 秒（启动 context） | |
| 页面默认超时 | 15 秒（`page.setDefaultTimeout`） | |

## 三、Profile 规则（最关键）

- 每个 worker **独立** profile，放在仓库外：`/tmp/cs5-0`、`/tmp/cs5-1`…（权限 0700）；
- 每次轮换**销毁旧 profile、新建**；代码会在换新时删除上一个 `.restartN` 目录；
- 不共享、不导出 cookie；新 profile 从零开始（文章页公开，不需要登录）；
- **不要**复用被风控时期留下的旧 profile——它会持续拉高验证率。

## 四、请求放行规则（资源层）

代码在 `context.route('**/*')` 中：

- 只放行 `https://` + 官方域：`mp.weixin.qq.com`、`res.wx.qq.com`、`res2.wx.qq.com`、`mmbiz.qpic.cn`、`mmbiz.qlogo.cn`、`wx.qlogo.cn`；
- 当前页是 `mp/wappoc_appmsgcaptcha` 时，额外放行 `captcha.gtimg.com`、`t.captcha.qq.com`（否则验证码显示不出来）；
- 其它域名、非白名单资源一律 `route.abort()`；
- 图片正常加载（未做屏蔽）；`font`/`media` 等非白名单资源被拦。

## 五、采集时序（与浏览器配合）

| 项 | 值 |
|---|---|
| 全局请求间隔 | 3.5 秒（SQLite `requests` 表预约，所有 worker 共享） |
| 验证页等待 | 5 秒后切下一篇（`--verify-wait 5`） |
| 单篇超时 | 20 秒（`--article-timeout 20`，覆盖配置里的 8 秒） |
| 连续 10 次验证 | 销毁 profile、冷却 60 秒、同 IP 重建；**第二轮再换 IP** |
| 连续 5 次浏览器错误 | 立即调代理 API 换 IP，并重试失败项 |
| 并发 | 每 worker 一个浏览器；每个 worker 一个独立代理 IP |

## 六、启动命令（代理 worker 示例）

```sh
CCNU_ACCOUNT_IDS='["<WXA-ID>"]' \
caffeinate -dimsu -i python3 -X utf8 -u tools/ccnu_wechat_datax.py fetch \
  --config data/ccnu_wechat_datax/single-account-test/config-ccnu-main.json \
  --names ~/wechat/names-<account>.json \
  --browser-limit 3000 --verify-wait 5 --article-timeout 20 \
  --resume-browser --retry-failed \
  --shard <N>/<i> --profile ~/wechat/profile-<i> \
  --proxy "http://<user>:<pass>@<ip>:<port>" \
  --proxy-api "$KDL_API" --proxy-auth "<user>:<pass>"
```

注意：
- **所有并行 worker 的 shard 总数 N 必须一致**；
- 每个 worker 的 `--profile` 和 `--proxy` 必须不同；
- Linux 上 `caffeinate` 换成 `systemd-inhibit` 或直接 nohup（确保不睡眠）。

## 七、目标机器上的对齐检查（逐条执行）

```sh
# 1) Chrome 存在且是有界面运行
ls "/Applications/Google Chrome.app" || echo "缺少 Google Chrome"
who                                  # 必须有 console 会话
ps -axo command | grep -i "chrome.*headless"   # 应该没有输出

# 2) blink 开关真的传进去了
ps -axo command | grep "ccnu_wechat_datax.py fetch" | grep -c blink-off   # 应 >= 1

# 3) 每个 worker 的 profile 与代理都不同
ps -axo command | grep "shard " | grep -o -- "--profile [^ ]*" | sort -u
ps -axo command | grep "shard " | grep -o -- "--proxy [^ ]*" | sort -u

# 4) 运行后在浏览器 DevTools 里确认
#    - chrome://version 的 Chrome 主版本与当前机器接近
#    - Network 面板：请求经过代理（remote address 为代理 IP）
#    - Console 执行 navigator.webdriver 应返回 false
```

## 八、导致"验证风暴"的差异清单（按嫌疑排序）

1. **无头运行**：`headless: true` 或没有图形会话；
2. **blink 开关没生效**：命令行没有 `--blink-off`、配置里 `blink_automation_off` 不是 true；
3. **多个 worker 共用一个代理 IP**：单 IP 请求密度翻倍；
4. **复用旧 profile**：从被限时期沿用，cookie/指纹历史一直被标记；
5. **抽到脏 IP**：共享池偶发；抽到后先跑 10 篇，< 50% 立刻换；
6. **Chrome 版本差异过大**：`chrome://version` 对比主版本。

## 九、快速 A/B 验证法

同一 IP、同一批 URL、每边 10 篇，错开时间：

- 两边成功率接近 → 问题在 IP 质量；
- 只有目标机器低 → 按第八节 1/2/4/6 逐项排查（无头、blink、profile、Chrome 版本）；
- 目标机器大量 `ERR_TUNNEL_CONNECTION_FAILED` → 代理失效，依赖 5 连错自动换 IP 或手动重提。

## 十、纪律

- 有界面运行；无头未经 A/B 不启用；
- 不自动解验证码；`rate_limited`/`needs_login` 立即停批；
- 代理凭据只从环境变量读取，不进 git；
- 换机器后先 10 篇小样本，再放量。
