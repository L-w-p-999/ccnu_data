# 微信文章线上采集验证

本次目标是直接访问文章 URL 并自动取得正文，非用户预先保存 HTML 的导入验证。

## 结果

- URL：https://mp.weixin.qq.com/s/2pU-23vNvIkRePZ8wa2bPQ
- 普通 Python HTTP 请求返回 302，Location 为微信 `wappoc_appmsgcaptcha` 验证页，未返回正文。
- 正常 Chrome 重新加载后可见文章；随后新增的专用 Playwright Chrome 采集器取得 HTTP 200，提取 3,398 字符正文并自动保存。
- 用全新 `data/ccnu_wechat_online/pilot.sqlite3` 和新专用浏览器配置再次验证，第一条审计请求为 `HTTP 200 / browser:ok`，输入仅为 URL，未传入或读取旧 HTML。
- 页面显示账号“华中师范大学”，标题《6所部属师范大学联席会议！共话教师教育高质量发展》，发布日期 2025-11-23。
- 文本在 `data/ccnu_wechat_online/browser_articles/WX-8d1c0aacf1c835c5.txt`；HTML 和 JSON 同目录。账号未审核时仍导出学习文本，但保持 `unverified`，不进入正式知识库正文投影。
- 后续连续重复请求中出现一次加载超时、两次空正文。因此仅证明该文章在当前环境下能通过专用有界面浏览器取得，不保证每次成功、无头可用或公众号历史全量发现。

## 执行命令

```sh
npm ci --prefix tools/ccnu_pilot
python3.14 tools/ccnu_wechat_pilot.py browser-fetch --config data/ccnu_wechat_online/config.json --url 'https://mp.weixin.qq.com/s/2pU-23vNvIkRePZ8wa2bPQ' --allow-history
```

已在当前机器安装锁定 Node 依赖。需要 Python 3.11+、Node 和 Google Chrome。命令自动打开专用窗口，取得 HTML 后直接解析、归档和导出文本，无需逐篇手工保存。遇到验证时，添加 `--verify-wait 180`，由用户正常完成验证；程序不会自动识别或解验证码。专用 profile 在数据库同级 `wechat_browser_profile/`，不读取个人 Chrome 数据。

默认 `fetch` 仍沿用 HTTP/robots 路线；`browser-fetch` 是用户显式指定单篇文章的在线浏览器阅读入口，不自动枚举、无限翻页或并发抓取。文章超过一年，因此本例显式使用 `--allow-history`。

## 验证

真实 Chrome 下两个 Node 回归通过，含“第三方资源未完成时，正文已可读即可采集”。完整 Python 套件仍有既有附件模块的失败（磁盘空间、缺 .env 及旧路由断言），此前缺 Playwright 的一项测试在安装后已通过。浏览器采集未成功时退出码为 2，不能只凭 CLI 进程结束判断成功。
