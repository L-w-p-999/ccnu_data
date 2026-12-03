# DataX 微信完整链路实施前核对

核对时间：2026-12-02。本文记录当前代码与用户目标的差距，不是完成报告。

## 逐项证据

| 用户要求 | 当前权威来源 | 核对结果 |
| --- | --- | --- |
| 确认两个接口的调用方式 | `data/ccnu_wechat_datax/api_contract_2026-12-02/manifest.json` 及其中7份官方原文 | 文档已读取并保存摘要；GET、Bearer、query/id、cursor/has_more 规则已确认，付费接口未实测 |
| 输入五十多个公众号名称 | 用户输入及项目 DataX 目录 | 未收到本批名称清单 |
| 精确匹配名称，保存原始ID映射 | `tools/ccnu_wechat_pilot.py`、`tools/ccnu_wechat/repository.py` | 现有代码没有 DataX 客户端和名称解析入口，尚未实现 |
| 按原始ID获取所有推文URL并保存映射 | 同上及官方分页文档 | 尚未实现；必须遍历到明确末页、持久保存游标及缺口，不能以单页或20条作为成功 |
| Playwright获取HTML和正文 | `tools/ccnu_wechat/browser.py`、`browser.cjs` | 已有单篇入口；批量复用浏览器和持久消费队列尚未实现 |
| 转换后写入pilot.sqlite3 | `tools/ccnu_wechat/repository.py` 的 `capture` / `_project` | 已有兼容正文投影，但组织审核规则会阻止仅输入名称的新来源进入正式正文；新来源规则尚待设计确认 |
| 原始数据经模型转换并保存正式documents.jsonl.gz | `tools/ccnu_kb/pipeline.py`、`builder.py`、`enrich_m2.py` | 主流水线已具备M1/M2/M3与原子发布；DataX完整性门槛及串联入口尚未实现 |
| 遵循交接指南的交付格式 | `docs/飞书交接文档-华师知识库数据层交付与对接指南.md`，统一文档与切块章节 | 已对照字段；保留文档正文、来源、日期、权限、哈希、模型语义字段及WX来源元数据，不用CSV阅读包代替正式交付 |
| 真实端到端验收 | 真实DataX响应、Chrome采集日志、数据库、模型调用结果、正式交付校验 | 无本批DataX key及名称，尚不能执行 |

## 本轮独立复核

- 当前工作区仍为含既有未提交改动的 `main`，没有发现新增 DataX 产品实现，不能声称已完成接入。
- 项目 `.env` 与进程环境均未配置非空 `DATAXAPI_API_KEY`；检查仅输出是否配置，没有输出任何密钥内容。
- 既有微信回归基线50项通过；全套基线94项中两个附件相关模块因缺 `requests` 无法导入，另1项跳过。这是实现前状态。
- 已独立审阅的设计位于 `docs/superpowers/specs/2026-12-02-wechat-datax-pipeline-design.md`，尚未收到用户对文档的明确批准。

## 下一步依赖

设计批准后先完成客户端、映射与分页、批量Chrome、入库和模型发布串联的实现及离线/本地集成验证；名称与key可后补，不应把缺少key当成所有实现工作的阻塞。

目前实施受已引用 brainstorming 技能的设计批准门槛约束。自动继续指令不作为用户已批准三tab默认、user_selected来源规则和完整性发布门槛的证据。待批准后继续实施，不将本目标标为完成。
