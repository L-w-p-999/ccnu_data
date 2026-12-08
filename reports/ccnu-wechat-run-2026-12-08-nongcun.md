# 微信采集单次运行记录（可复现）

> 生成时间：2026-12-08 19:12　账号：中国农村研究院　范围：剩余待抓 20 篇

## 一、运行参数

| 项 | 值 |
|---|---|
| 开始时间 | 2026-12-08 19:07:01 |
| 提取 IP | 58.19.54.152:19249（出口 125.113.62.210） |
| 代理认证 | `<user>:<pass>`（从本机 .env 提供，未写入本文件） |
| 浏览器 | Google Chrome，有界面，独立 profile `/tmp/nongcun-20` |
| 全局间隔 | 3.5 秒 |
| 验证页等待 | 5 秒（超时切下一篇） |
| 单篇超时 | 20 秒 |
| 命令 | `fetch --config config-ccnu-main.json --names names-nongcun.json --browser-limit 20 --verify-wait 5 --article-timeout 20 --profile /tmp/nongcun-20 --proxy "http://<user>:<pass>@58.19.54.152:19249"` |

## 二、结果汇总

| 指标 | 值 |
|---|---|
| 尝试 | 20 |
| 成功（ok） | **15（75%）** |
| 验证页 | 5 |
| 超时 / 浏览器错误 | 0 / 0 |
| 正文字符合计 | 14,359 |
| 停止原因 | unresolved_non_crash（队列取完 20 篇即停） |

## 三、请求时间线（含间隔）

| # | 时间 | URL 尾号 | 结果 | 间隔(s) |
|---|---|---|---|---:|
| 1 | 2026-12-08 19:07:23 | fc8032b5 | browser:needs_verification | - |
| 2 | 2026-12-08 19:07:28 | 4f66707d | browser:ok | 5.0 |
| 3 | 2026-12-08 19:07:41 | 01554062 | browser:needs_verification | 13.0 |
| 4 | 2026-12-08 19:07:46 | ffcb9e9e | browser:ok | 5.0 |
| 5 | 2026-12-08 19:07:58 | 691d4430 | browser:needs_verification | 12.0 |
| 6 | 2026-12-08 19:08:04 | fdd2a624 | browser:ok | 6.0 |
| 7 | 2026-12-08 19:08:16 | 32202f8b | browser:ok | 12.0 |
| 8 | 2026-12-08 19:08:29 | 11346eb5 | browser:ok | 13.0 |
| 9 | 2026-12-08 19:08:42 | 8356b82b | browser:ok | 13.0 |
| 10 | 2026-12-08 19:08:55 | 3b829f95 | browser:ok | 13.0 |
| 11 | 2026-12-08 19:09:08 | 4cfa3514 | browser:ok | 13.0 |
| 12 | 2026-12-08 19:09:18 | 2cf2a2d0 | browser:ok | 10.0 |
| 13 | 2026-12-08 19:09:32 | 095c9b10 | browser:needs_verification | 14.0 |
| 14 | 2026-12-08 19:09:37 | 355db64d | browser:ok | 5.0 |
| 15 | 2026-12-08 19:09:49 | 30b466c2 | browser:needs_verification | 12.0 |
| 16 | 2026-12-08 19:09:55 | f50909d7 | browser:ok | 6.0 |
| 17 | 2026-12-08 19:10:06 | 854457ca | browser:ok | 11.0 |
| 18 | 2026-12-08 19:10:18 | 551d31fe | browser:ok | 12.0 |
| 19 | 2026-12-08 19:10:30 | 6e466402 | browser:ok | 12.0 |
| 20 | 2026-12-08 19:10:42 | 88b39bd9 | browser:ok | 12.0 |

## 四、成功文章（15 篇）

| 标题 | 发布 | 正文字符 | doc_id |
|---|---|---:|---|
| 讲座预告｜唐亮：后发国家的现代化与强势政府 | 2026-09-16 | 184 | WX-c7bef4ec6f2c5251 |
| 研启新程，笃行致远｜我院举行2026级新生开学典礼暨新生第一课 | 2026-09-13 | 2070 | WX-6ef8506e4b0ec025 |
| 成果推介 | 我院青年教师李立发文Journal of Chinese Po | 2026-08-25 | 691 | WX-12d19b53113d4106 |
| 喜报 | 研究院党委获评湖北省“高等学校先进基层党组织”荣誉称号 | 2026-07-13 | 541 | WX-cfda618cb4a3ae30 |
| 新闻动态 | 研究院举办 “中国农村观察（2026）”启动仪式暨专题培训会 | 2026-07-10 | 794 | WX-37469546e8e3ede9 |
| 新闻动态 | 研究院举行汉阳区委社会工作部实习实践活动暨“实践育人”计划第二 | 2026-07-10 | 1096 | WX-4b3fb215674df1e2 |
| 我院陈军亚教授应邀参加全省哲学社会科学高质量发展座谈会 | 2026-07-09 | 511 | WX-628fc626f0f4410c |
| 我院徐勇教授应邀参加高校党的创新理论研究阐释和中国哲学社会科学自主知识体系构 | 2026-07-08 | 637 | WX-01350e7543ec26b8 |
| 学术动态丨研究院举办第六期青年教师工作坊 | 2026-07-06 | 1097 | WX-5c88886429470517 |
| 喜报 | 我院徐勇教授成果荣获第十届高等学校科学研究优秀成果奖（人文社会科学 | 2026-07-02 | 753 | WX-5115fe77024fd723 |
| 毕业感言｜姜修海：在田野中体悟中国政治学的厚重与温度 | 2026-06-30 | 1603 | WX-84fc8427f3f98a90 |
| 毕业感言｜李浩然：走田野知行之路，赴荆楚实干之途 | 2026-06-30 | 1637 | WX-08ef4fb2ecfbc9a7 |
| 新闻动态｜湖北省社科联一行参观政治学学科馆 | 2026-06-29 | 686 | WX-e04c214355549c4a |
| 毕业寄语｜李立：在“田野”与“治理”的交汇处，去听大地的呼吸 | 2026-06-26 | 1455 | WX-62bc273d4add8df7 |
| 新闻动态丨贵州师范大学副校长刘瑾一行参观政治学学科馆 | 2026-06-26 | 604 | WX-bd1d5559a40114d5 |

## 五、配置快照

```json
{
  "db_path": "data/ccnu_wechat_datax/single-account-test/pilot.sqlite3",
  "accounts_path": null,
  "registry_path": null,
  "output_dir": "data/ccnu_wechat_datax/single-account-test/output",
  "names_path": "data/ccnu_wechat_datax/single-account-test/names-ccnu-main.json",
  "pipeline_config": "data/ccnu_wechat_datax/single-account-test/pipeline.json",
  "tabs": [
    "articles"
  ],
  "max_calls": 1,
  "max_spend": "0.02",
  "api_interval": 1,
  "browser_limit": 454,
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

## 六、给另一台设备的使用说明

1. 本包内 `run-requests.csv` 是逐次请求的完整记录（时间/URL/结果/间隔）；
2. `run-articles.csv` 是这 20 条任务的入库状态与正文长度；
3. `run-success-bodies.jsonl` 是 15 篇成功文章的完整正文（含 body 字段）；
4. 复现时的差异点：IP 会过期需重新提取；账号需在 `wx_accounts` 与 `wx_dx_inputs` 登记；
5. 对照方法：同 IP、同 URL 各 10 篇，比较 ok 比例，可区分"IP 质量"与"机器环境"差异。
