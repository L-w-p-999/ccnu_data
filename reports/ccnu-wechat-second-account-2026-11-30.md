# 第二个微信公众号线上采集验证

验证时间：2026-11-30（北京时间）。使用现有 `browser-fetch`，输入仅为公开文章 URL，未提供本地 HTML、账号 Cookie 或后台权限。

## 成功样本

- 发布账号：**武汉公积金**，不是此前“华中师范大学”账号。
- 文章：[想知道附近哪里有业务办理网点？教您轻松查询！](https://mp.weixin.qq.com/s/OY56hLHWV6X90u-cbpc1rA)
- 日期：2021-10-22。
- 线上审计：HTTP 200，`browser:ok`。
- 正文：376 字符，包含查询网点的三步操作、关键词及区域筛选说明，结尾完整。
- 身份：`biz=MzAwNDM3OTI0OQ==`、`user_name=gh_824c50f0c746`，与学校主号不同。
- 17 个图片引用，0 张图片原件保存；验证通过范围为正文，不宣称图文完整。
- 文档 ID：`WX-7af1f85bc82fbf49`。

链接来自项目已有的学校财务处公积金办事指南引用。武汉公积金属于校外办事账号，本次只作跨账号兼容性验证，未升级为学校官方来源；独立库中为 `unverified`，学习文本可以直接读取。

## 文件与复现

- 正文：`data/ccnu_wechat_other/browser_articles/WX-7af1f85bc82fbf49.txt`
- 原始渲染 HTML 和结果 JSON：同目录同名文件。
- 校验记录：`data/ccnu_wechat_other/second_account_validation.json`。
- 数据库：`data/ccnu_wechat_other/pilot.sqlite3`，创建时为空，首次请求成功。

```sh
python3.14 tools/ccnu_wechat_pilot.py browser-fetch --config data/ccnu_wechat_other/config.json --url 'https://mp.weixin.qq.com/s/OY56hLHWV6X90u-cbpc1rA' --allow-history
```

## 其他尝试

学校主站引用的九派新闻文章 `1YP4QXburwvghCUduVZJ5A` 返回 HTTP 200，但未取得可读正文，记录为 `unavailable`，没有伪报成功。说明线上可取性仍依文章或会话不同而变化。

学工部官网当前直接引用的文章 `_hi6Rg-BAhXnifpx_QvfRQ` 也返回 HTTP 200、正文不可读；因此尚未证明第二个校内公众号成功。已确认成功的第二账号为上述“武汉公积金”。相关官网发现证据保存在 `data/ccnu_wechat_online/other_account_discovery.json`。
