# 华师知识库 Agentic 数据层（M1）构建报告与数据字典

本产物是**数据层（M1）**面向下游存储/召回节点与 Agent 工具层交付的完整基础底座：基于初筛保留的 82,141 篇合并后有效网页与 SQLite 中的 8,220 份可读附件，完成正文深度清洗、坏标题/错日期恢复、分页合并、附件双向关联、版本链聚类、四池分层、上下文语义切块与全局知识库地图生成。

## 一、数据规模与四池分布

| 检索池 (`knowledge_pool`) | 文档数 | 占比 | 切块数 (`chunks`) | 用途与检索建议 |
| --- | ---: | ---: | ---: | --- |
| `core` | 9,028 | 9.99% | 43,890 | 默认主检索池：校/院规章制度、办事指南、联系方式、近几年事务通知及对应附件。 |
| `academic` | 6,508 | 7.20% | 15,270 | 学术与师资池：教师个人主页与学术讲座/会议信息。 |
| `news_archive` | 71,080 | 78.66% | 168,398 | 新闻与历史归档池：校园动态报道、历史旧通知与被新版本替代的往年文件，按需扩查。 |
| `publicity` | 3,745 | 4.14% | 16,030 | 个体名单公示隔离池：拟录取/成绩/获奖/招聘结果名单，默认与通用问答隔离。 |

- **统一文档总数**：90,361 条（合并分页后网页 **82,141** 篇 + 可读附件 **8,220** 份）
- **上下文切块总数**：243,588 块（每块均注入来源/类型/日期/标题/章节上下文头）
- **覆盖官网主机数**：123 个；识别跨年/多批次版本链 **1,334** 组

## 二、数据清洗与元数据修复统计

| 修复项 | 修复/处理数量 |
| --- | ---: |
| 模板控件/阅读器回退/窗体标记清洗 | 2,995 |
| 零宽字符/HTML与MSO标签/hex邮箱/乱码清洗 | 411 |
| 损坏/泛化标题规则恢复（HTML标题/正文首行/去异常连字符） | 1,115 |
| 缺失/错位日期自动恢复（HTML发布时间/正文/URL/落款） | 1,263 |
| 分页拆篇网页合并（`*_1.htm` 等并入主页面） | 89 |
| 从“附件承载壳”抢救入库的可读附件 | 368 |
| 从存档 HTML 补全父通知标题/日期的附件 | 2,456 |

## 三、文档类型与权威分级分布

| `doc_type` | 中文含义 | 文档数 |
| --- | --- | ---: |
| `news` | 校园动态 | 60,960 |
| `notice` | 事务通知 | 11,165 |
| `attachment` | 关联附件 | 8,220 |
| `seminar` | 学术讲座 | 6,178 |
| `publicity` | 名单公示 | 2,473 |
| `policy` | 制度办法 | 681 |
| `contact` | 机构与联系 | 265 |
| `guide` | 办事指南 | 241 |
| `faculty` | 师资简介 | 178 |

权威分级（`authority_tier`）：Tier 1 校级主站与职能部门 **29,845** 条、Tier 2 学部学院与科研机构 **52,302** 条、Tier 3 校媒与附属培训单位 **8,214** 条。

## 四、核心知识池来源覆盖前 15（节选自 `sources_catalog.json`）

| 权威级 | 主机 | 机构名称 | `core` 文档数 | 总文档数 | 附件数 | 覆盖年份 |
| :---: | --- | --- | ---: | ---: | ---: | --- |
| T1 | `kjc.ccnu.edu.cn` | 科技处 (先进技术研究院) | 348 | 1,056 | 282 | 2019–2026 |
| T1 | `skc.ccnu.edu.cn` | 社科处 | 342 | 1,630 | 73 | 2008–2026 |
| T1 | `youth.ccnu.edu.cn` | 校团委 | 314 | 3,680 | 33 | 2017–2026 |
| T1 | `pxzx.ccnu.edu.cn` | 培训中心（职业与继续教育学院） | 298 | 743 | 209 | 2017–2026 |
| T1 | `dge.ccnu.edu.cn` | 国际合作部、港澳台事务办公室 | 255 | 1,825 | 155 | 2007–2026 |
| T1 | `zizhu.ccnu.edu.cn` | 学生资助 | 235 | 709 | 4 | 2011–2026 |
| T1 | `zjy.ccnu.edu.cn` | 培训中心（职业与继续教育学院） | 202 | 762 | 243 | 2016–2026 |
| T1 | `lab.ccnu.edu.cn` | 实验室与设备管理处 | 175 | 614 | 81 | 2017–2026 |
| T1 | `hr.ccnu.edu.cn` | 人事处、人才工作办公室 | 168 | 683 | 86 | 2016–2026 |
| T1 | `zs.ccnu.edu.cn` | 本科生院 | 157 | 1,056 | 183 | 2006–2026 |
| T1 | `hosp.ccnu.edu.cn` | 校医院 | 152 | 1,252 | 43 | 2014–2026 |
| T1 | `jsjyxy.ccnu.edu.cn` | 教师教育学院 | 148 | 1,319 | 65 | 2015–2026 |
| T1 | `www.ccnu.edu.cn` | 华中师范大学 | 147 | 2,114 | 50 | 2016–2026 |
| T1 | `houqin.ccnu.edu.cn` | 后勤保障部 | 134 | 1,245 | 30 | 2017–2026 |
| T1 | `bwc.ccnu.edu.cn` | 保卫处 | 120 | 770 | 52 | 2005–2026 |

## 五、数据盲区披露（供 Agent 诚实兜底）

- **采集暂停主机**：3 个（`eisr.ccnu.edu.cn`(HTTP 403)、`gs.ccnu.edu.cn`(验证码)、`jwc.ccnu.edu.cn`(验证码)）
- **核心服务站首轮正文偏少（<50 篇）**：`career.ccnu.edu.cn`(就业工作处 0篇)、`gs.ccnu.edu.cn`(研究生院 (专业学位管理中心) 11篇)、`jwc.ccnu.edu.cn`(本科生院 13篇)、`nisc.ccnu.edu.cn`(信息化办公室（校务服务中心） 5篇)
- **附件链接总计**：16,962 条，其中已可读入库 **8,220** 份，其余明细见 `kb_catalog/coverage_gaps.json`。

## 六、下游存储与召回层数据契约（字段说明）

### 1. `documents.jsonl.gz`（每行一篇完整文档，网页与附件同构）
- **标识与溯源**：`doc_id`（`DOC-...` / `ATT-...`）、`url`、`host`、`source`、`content_hash`（供增量 upsert）
- **标题与简介**：`title_raw`（权威原名，引用用）、`title_clean`、`title_normalized`（M2 精加工覆盖此字段）、`summary`、`summary_source`（M1 为 `rule`，M2 升级为 `ollama:...`）、`body_clean`
- **路由与排序先验**：`knowledge_pool`（`core`/`academic`/`news_archive`/`publicity`）、`doc_type`、`semantic_type`、`authority_tier`（1/2/3）、`org_group`、`published_date`、`temporal_type`（`evergreen`/`annual`/`ephemeral`）、`visibility`（`public`/`public_isolated`/`project`，召回前必过滤）
- **Agentic 关联图谱**：`attachments[]`（子附件清单及可读状态）、`parent_doc_id` / `parent_url` / `parent_title`（附件回溯父通知）、`series_id` / `series_size` / `is_latest_in_series` / `latest_in_series_doc_id`（跨年版本链）、`outbound_doc_ids[]`（正文引用的校内文档）、`merged_part_urls[]`（已合并的分页 URL）

### 2. `chunks.jsonl.gz`（每行一个语义切块，直接入 ES / 向量库 / Reranker）
- `chunk_id`（`<doc_id>#C000`）、`doc_id`、`chunk_index`、`chunk_total`、`section_heading`、`char_start`、`char_end`
- `text`（纯块正文）、`embed_text`（带 `[来源 | 类型 | 日期 | 标题 | 章节]` 上下文头的增强文本，推荐直接送 Embedding 与 Reranker）
- 继承父文档路由字段：`knowledge_pool`、`doc_type`、`authority_tier`、`published_date`、`temporal_type`、`is_latest_in_series`、`visibility`、`parent_doc_id`

### 3. `kb_catalog/`（Agent 全局地图）
- `kb_manifest.json`：库总览、四池规模、推荐工具路由
- `sources_catalog.json`：全校 123 个站点职能映射、各池文档数与核心样例标题
- `coverage_gaps.json`：暂停主机、薄弱服务站与附件缺口清单
