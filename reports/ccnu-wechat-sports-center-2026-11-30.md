# 体育健康教育中心公众号线上采集

- 页面发布账号：**华中师大大学生体育健康教育中心**（用户所指账号的完整显示名称）。
- 文章：[“俱乐部杯”系列赛| 绳采飞扬，跃动华师—首届“俱乐部杯”跳绳比赛圆满收官！](https://mp.weixin.qq.com/s/n7EIcgBr4xZ8gdy0M-VatQ)
- 发布时间：2025-05-27。
- 发现来源：[体育学院官网体育俱乐部栏目](https://ty.ccnu.edu.cn/dxty/tyjlb.htm)。
- 采集结果：专用浏览器线上 HTTP 200，`browser:ok`，正文 474 字符。
- 输入仅为 URL，没有使用用户预存 HTML、Cookie 或公众号后台权限。
- 文档 ID：`WX-67f6032807aa1dcf`。
- 正文：`data/ccnu_wechat_sports/browser_articles/WX-67f6032807aa1dcf.txt`；同目录保存渲染 HTML 与结果 JSON。
- 机器核验：`data/ccnu_wechat_sports/validation_result.json`。

本次取得文章正文，图片未完整保存，不宣称图文完整。账号认证主体尚未独立核验，保持 `unverified`，可读学习文本已导出，未自动加入正式学校来源白名单。文章已超出近一年窗口，命令显式使用 `--allow-history`。

```sh
python3.14 tools/ccnu_wechat_pilot.py browser-fetch --config data/ccnu_wechat_sports/config.json --url 'https://mp.weixin.qq.com/s/n7EIcgBr4xZ8gdy0M-VatQ' --allow-history
```

同栏目另一篇腰旗橄榄球报道首次尝试返回 HTTP 200 但没有可读正文，未标为成功。当前成功不代表所有文章均可稳定无人值守取得。
