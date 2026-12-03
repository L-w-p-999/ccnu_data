# 微信公众号真实文章样本验证

验证日期：2026-11-30（北京时间）。输入为用户通过浏览器保存的 HTML 和配套资源，未在线请求微信文章，未调用付费模型或 OCR。

## 样本及结果

- 原文：https://mp.weixin.qq.com/s/2pU-23vNvIkRePZ8wa2bPQ
- 标题：6所部属师范大学联席会议！共话教师教育高质量发展
- 页面显示公众号：华中师范大学
- 发布时间：2025-11-23 10:09；正文提及会议日期为 11 月 21 日，两者未混淆。
- 账号内部标识：`gh_cb514a0f955c`；`biz=MzA4MjUyMjYxMA==`。
- 文章身份：`mid=2650080410`、`idx=1`；稳定文档 ID：`WX-8d1c0aacf1c835c5`。
- 原始 HTML 5,444,344 字节；提取正文 3,398 字符，知识库清洗后 3,367 字符。
- 去空白后与独立 HTML 遍历获得的 `#js_content` 全文一致；六校名称、华师发言及文章结尾均保留。发布时间与原始 `ct` 时间戳一致。
- 生成 1 篇知识库文档、6 个切块，归入 `news_archive`；切块保留同一账号来源，最长正文块 723 字符。
- 重复导入不新增正文、FTS 记录或版本；本次修复空图片占位计数前曾产生一个版本，验证库共保留两个版本。
- 21 个有效图片引用，浏览器实际保存并导入 2 张，其余 19 张未落盘；保留 `partial` 状态，未宣称图文完整。
- 最终交付验收 `ok=true`，8 个文件摘要通过，errors/warnings 均为空。M2 使用 `skip`、覆盖告警阈值为 0，这证明数据链路和结构完整性，不证明模型精加工质量或图片完整性。

## 复现产物

所有样本及独立验证库保存在 `data/ccnu_wechat_validation/`：

- `article_text.txt`：可读正文，供人工核对。
- `parsed_article.json`：元数据、有序文本及图片引用。
- `content_checks.json`、`validation_result.json`：核对指标。
- `article-validation.sqlite3`：原件、版本、正文、FTS、图片。
- `kb_config.json`：无模型调用的独立流水线配置。
- `releases/real-article-20261130/05_delivery/`：文档、切块、账号目录及校验清单。

```sh
python3.14 tools/ccnu_wechat_pilot.py import-html --config data/ccnu_wechat_validation/config.json --url 'https://mp.weixin.qq.com/s/2pU-23vNvIkRePZ8wa2bPQ' --file 'data/ccnu_wechat_validation/6所部属师范大学联席会议！共话教师教育高质量发展.html'
python3.14 tools/ccnu_kb_pipeline.py verify --delivery data/ccnu_wechat_validation/releases/real-article-20261130/05_delivery --min-coverage 0
```

## 本次发现并修复的问题

1. 浏览器保存的页面超过在线响应 5 MiB 限制，原报错误称验证/登录页面。现在本地导入单独支持 32 MiB，并保留具体失败原因，网络限制不变。
2. 空 `<img>` 占位误计图片。现在忽略无来源占位，自动导入浏览器实际保存于同目录中的图片，阻止目录越界，不发网络请求。
3. Python 3.14 中 CLI 帮助文本未转义 `%` 导致所有子命令启动失败，现已修复并有回归测试。

## 实际限制与下一步

- 此次验证的是“用户保存的真实文章 → 本地导入 → 知识库交付”，不能据此声称微信 HTTP 自动采集已可用。此前实测微信 robots 不允许 `/s/`。
- 文章已经超过默认近 365 天的自动回填窗口；手动导入允许历史样本，本次未修改正式回填策略。
- 文末推荐文章、编辑署名和投稿邮箱仍被保留；主要正文完整，但尚不是完全去推荐后的净文。
- 账号审核配置仅在独立验证库启用，依据用户选择及页面账号信息；没有取得认证主体，也未将该配置同步正式账号台账。
- 如需验证全部配图，可在浏览器滚动至底部让图片加载后重新保存完整网页。纯文本导入验证无需进一步操作。

## 回归验证

41 项微信测试通过；连同官网、质量、M1/M2、流水线等相关测试共 82 项通过。完整套件 109 项，仍为此前在原始 HEAD 复现的 5 failures / 4 errors / 1 skipped（既有附件逻辑及环境依赖）；没有新增失败。`git diff --check`、compileall 和真实交付包独立校验通过。
