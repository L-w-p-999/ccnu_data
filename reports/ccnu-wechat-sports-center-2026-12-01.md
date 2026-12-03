# 体育健康教育中心公众号文章试采（2026-12-01）

本次通过专用 Chrome 从公开微信文章链接重新在线抓取，2 篇均返回 HTTP 200 / browser:ok；保存 HTML、可读正文及采集元数据。未使用公众号后台文章列表接口。

| 发布日期 | 文章 | 正文字符数 | 已保存图片 |
| --- | --- | ---: | ---: |
| 2026-11-28 | [华中师范大学2026年12月《国家学生体质健康标准》测试补测通知](https://mp.weixin.qq.com/s/Hd4s2EKWavX1SgJPqdjsaw) | 703 | 7 |
| 2026-11-27 | [阳光组竞赛|逐梦绿茵，巾帼绽放！华师女足斩获全国联赛八强佳绩！](https://mp.weixin.qq.com/s/LK64auXBCnf8_N2N9cvjSA) | 1003 | 0 |

两篇文章页面显示发布账号均为“华中师大大学生体育健康教育中心”，解析 biz 均为 `Mzg4Njk0ODQ2NQ==`。第一篇从渲染 DOM 提取，第二篇从本次在线导航的公开 HTML 响应提取。

文件：

- 汇总正文：`data/ccnu_wechat_sports/trial-2026-12-01/文章正文汇总.txt`
- 机器结果（含抓取时间、正文路径、HTML 摘要及图片清单）：`data/ccnu_wechat_sports/trial-2026-12-01/results.json`
- 图片导出：`data/ccnu_wechat_sports/trial-2026-12-01/images/`

边界：本次证明已知公开文章链接可获取正文；没有取得最新发布清单，也不代表账号历史全量采集。女足报道的正文图片未下载，不能称图文完整。图片未做 OCR；认证主体未独立核验，文章保留 unverified，未自动加入正式知识库。

复现命令：

```sh
python3.14 tools/ccnu_wechat_pilot.py browser-fetch --config data/ccnu_wechat_sports/config.json --url 'https://mp.weixin.qq.com/s/Hd4s2EKWavX1SgJPqdjsaw' --allow-history
python3.14 tools/ccnu_wechat_pilot.py browser-fetch --config data/ccnu_wechat_sports/config.json --url 'https://mp.weixin.qq.com/s/LK64auXBCnf8_N2N9cvjSA' --allow-history
```
