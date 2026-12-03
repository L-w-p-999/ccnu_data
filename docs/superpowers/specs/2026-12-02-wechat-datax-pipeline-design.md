# DataX 公众号名称到正式知识库交付的完整链路

## 目标与用户已指定的链路

输入五十多个公众号名称，以 DataX 搜索接口精确匹配名称，取得公众号原始 ID，持久保存名称—账号映射；以该 ID 完整遍历文章列表并保存账号—URL 映射；复用 Playwright 取得文章 HTML，解析并写入 `pilot.sqlite3`；交给现有质量筛选、M1、模型 M2、M3 校验流程，产生交接指南约定的 `documents.jsonl.gz` 和自包含交付包。

名称清单、DataX key 尚待用户提供。实现不得用离线样例代替真实 API 的最终验收。

## 已核实的官方 API 契约（2026-12-02）

文档来源：

- https://dataxapi.com/apis/wechat/accounts/search.md
- https://dataxapi.com/apis/wechat_mp/accounts/articles/list.md
- https://dataxapi.com/openapi.json
- https://dataxapi.com/docs/billing.md
- https://dataxapi.com/answers/export-wechat-history-articles.md
- https://dataxapi.com/docs/pagination.md
- https://dataxapi.com/docs/requests.md

已读取的原文与摘要清单存于 `data/ccnu_wechat_datax/api_contract_2026-12-02/manifest.json`，供核对文档变更；未调用付费业务接口。

两者都为 GET，认证头为 `Authorization: Bearer <DATAXAPI_API_KEY>`。禁止将 key 写进 URL、映射表、日志、异常或跟踪配置；从环境变量或已忽略的项目 `.env` 读取。

| 接口 | 必填参数 | 可选参数 | 成功数据 |
| --- | --- | --- | --- |
| `/v1/wechat/accounts/search` | `query` | `cursor`, `view`, `fields` | `data.items[].id/name/username`；`view=full` 可有 `ext.owner_name` |
| `/v1/wechat_mp/accounts/articles/list` | `id`（搜索返回的原始 ID，不是名称或 biz） | `tab`, `cursor`, `view`, `fields` | `data.items[].id/url/title/published_at/author.id`；`text` 是摘要，不是全文 |

接口不接受 `limit`。`page.has_more=false` 是列表结束标记；有下一页时将 `page.next_cursor` 原样作为下一请求的 `cursor`，游标有效期 1 小时。页面大小不能用作终止依据：文档虽称通常约 10 条，但同时记录过单页 63 条。

当前文档价格均为每页 USD 0.02，包括成功空页。发送 `X-Max-Price: 0.02` 拒绝意外涨价，并逐页记录 `meta.billing`。首次线上验证先采用用户给出的一个账号、小额调用预算；正式全量运行采用显式调用/费用预算，预算耗尽记为未完成，可以续跑，不能假称全量。

发出请求前持久保存 `Idempotency-Key` 与精确请求参数；同请求失败重试/崩溃恢复复用该 key，官方保障 24 小时内不重复计费。超时、结算不明不生成新 key 重发。过期游标/过期幂等记录明确报告，提供显式重启遍历入口，从第一页重建本轮遍历证据并去重保留旧映射。

## 输入、持久状态与导出

支持 UTF-8 TXT（一行一个名称）、CSV（`account_name`）、JSON（名称数组或账号对象数组）。去除名称首尾空白，拒绝空名称，重复输入去重；不对名称做模糊替换。对象输入可额外携带已知 `organization_ids`、`org_group`、`authority_tier` 等项目元数据。

DataX 状态与映射使用 SQLite 扩展表，保存在同一个配置数据库中，以事务同时提交响应、当前页数据和下一游标。数据/浏览器 profile 继续存于 Git 忽略的 `data/`。

导出到配置的 DataX 输出目录：

- `account_mapping.json` / `.csv`：输入名称、实际名称、原始 ID、微信号、稳定项目账号 ID、身份状态和证据。
- `article_mapping.jsonl` / `.csv`：项目账号 ID、原始 ID、文章 ID、完整规范 URL、标题、日期、tab 和发现请求 ID。
- `discovery_status.json`：每号页数、条数、结束证据、错误、预算用量、完整性及恢复信息。
- 原始 API 响应/请求参数保存在 SQLite，保留核对依据，不保存 Authorization。

映射的 JSON/CSV 是便于查看的导出；SQLite 是续跑状态的权威来源，导出失败不能造成重复网络请求。

## 名称精确匹配与账号身份

按用户2026-12-02补充要求：每次收到搜索结果后，扫描当页 `name == 输入名称` 的候选，按原始 ID 去重；发现唯一精确匹配立即保存原始ID并停止搜索分页，不为全局同名唯一性继续收费翻页。当前页没有精确匹配才查下一页；零匹配且搜索结束标 `not_found`，当页多个不同ID精确同名时标 `ambiguous`。显式提供原始ID时必须同时匹配名称与该ID。停止匹配状态为 `matched`，不伪装成搜索末页。文章列表仍必须完整分页。

原始 ID 与项目账号 ID、biz、用户可见微信号必须分别保存；不把 `gh_...` 或显示名称当成 biz。项目账号 ID 对同一原始 ID 稳定，尽量复用已有已确认台账。

用户明确提供名称用于采集，表示选择这些来源；身份核验与“认证主体是华中师范大学”分别记录。DataX 唯一精确匹配、列表 `author.id`、文章 `user_name`/biz/长链接等证据用于核验文章属于选定账号；不凭名称推断学校主体。可选 owner 原文按服务返回保存，不冒充独立核验。

**已批准的实现规则：** 为使仅有名称的输入也能走完整链路，增加独立字段 `source_selection=user_selected` 和 `identity_verified=true`：唯一精确匹配和文章稳定身份核对成功后，准许作为用户选定来源进入知识库，不将用户选择写成学校归属“审核通过”。保留现有台账账号审核规则；没有组织映射的新来源 `organization_ids=[]`、默认 `authority_tier=3` / `affiliated_or_media`，不虚构学校组织或学校认证。正式来源目录和验收器识别这一有证据的选择方式，不能放开其他 `unverified` 文章入库。已存在的通过审核和权威等级不得被搜索覆盖。

## 全量 URL 遍历与覆盖证据

默认完整遍历接口的 `articles`、`videos`、`images` 三个 tab 并取并集，以覆盖“所有推文”；允许用户显式配置只取某个 tab，报告明确记录实际范围。每页保留全部返回条目，不只取头条、不因发布日期超过一年而丢弃、不把单页条数上限写死。所有 URL 走现有域名/路径规范化与别名归并。图片/视频帖子没有可读文字时也保留 URL、原件和明确的不可读或待OCR状态，不伪造全文，不生成空正文文档。

每条列表记录的 `author.id` 必须与选定原始 ID 一致。无 URL、非法 URL、跨账号条目、缺失 author、重复游标、非布尔 has_more、部分响应、丢弃条目警告等都应保留错误并使该号完整性不成立，不能静默跳过后报完成。不能通过手工拼接 mid/sn 猜测未出现的文章。

逐号完成列表发现再进入耗时正文抓取，避免每页之间抓正文导致下一游标过期。可断点续跑：已成功页不再次收费请求，已抓正文不重复抓取；用户显式刷新另开一轮。

`api_enumeration_complete` 仅在本轮第一页到明确末页的链条连续、所有请求成功且无数据损失时为真。`history_coverage_complete` 独立保留为未证明：API 文档没有承诺返回已删除、隐藏或平台未公开的全部历史文章。目标是取尽此 API 可返回的所有推文 URL，报告最早/最晚日期、条数、末页证据和缺口，不把接口完成等同于全平台终身历史无遗漏。

## Playwright 批量采集与 SQLite 兼容入库

增加常驻 Node/Playwright 工作进程，以逐条消息协议串行消费队列，复用一个独立 Chrome context；单篇结果及时交给 Python 入库，不能将数千篇 HTML 一次性堆在内存或等全部抓完才提交。默认只取正文与 HTML，不滚动下载图片；保留图片引用并按现有 `partial` 规则表达未 OCR 的图文缺口。

复用现有 `readArticle`、原始响应备用解析、URL 校验及 `Repository.capture`，不另造与主库不兼容的文章表。保留原有单篇 `browser-fetch` 兼容行为。批量正文不受旧的 100 篇单轮 HTTP 预算限制，采用单独批量预算；微信导航间隔至少 5 秒。

验证、登录、403/429、频率限制时持久停批，下次默认不自动恢复；删除、超时、无正文、账号不匹配分别记录，保留旧有效正文和原件。可显式续跑失败项，但不得无限循环重试。

本链路按用户要求采集历史，默认不使用旧 365 天裁剪。原 HTML 写 `wx_versions`，解析结果写 `wx_articles`，通过账号身份和来源选择检查后投影到现有 `pages/documents/fulltext`，保留稳定 `WX-*` ID、版本、SHA-256、采集时间和 API 发现证据。

## 现有模型加工与正式交付

现有格式依据 `docs/飞书交接文档-华师知识库数据层交付与对接指南.md`。采集写 SQLite 基础字段，不直接伪造 M2 摘要。沿用现有快照、质量筛选、M1、M2、M3；以单一入口串起发现→抓取→加工，支持阶段命令和重启。

最终交付仍为 `05_delivery/documents.jsonl.gz`、`chunks.jsonl.gz`、`kb_catalog/`、`checksums.sha256` 等。文档保留 `doc_id/url/source/title_raw/title_normalized/published_date/body_clean/content_hash/visibility`、模型生成语义字段和微信 `source_kind/source_id/wechat_account_id/organization_ids/content_status`。账号目录补充发现完整性证据，不能静态地全为 false 或因成功抓几篇就变 true。

模型 key 缺失、M2 覆盖不达标或交付校验失败必须报告并停止正式发布，不以 `skip` 假装模型处理成功。现有质量筛选可能排除非知识正文；目录应区分发现 URL 数、抓取成功数、实际保留/发布数及原因。`LATEST.json` 仅在现有严格验收通过后原子更新。

默认完整运行的发布门槛：所有输入账号均已唯一匹配、所有配置 tab 的 API 遍历有完整结束证据、每个发现 URL 均取得可读正文或确定的终态（明确删除/无文字媒体并保留状态）、没有待重试/验证/身份冲突，然后才进入模型及正式发布。预算耗尽、分页异常、抓取超时等保留中间结果并返回未完成，不更新正式指针。只有用户显式指定 `--allow-partial-publish` 才允许有缺口的发布；交付目录必须带上缺口清单，部分发布不得把全量目标标为完成。质量规则正常排除的文章保留原因，不算抓取失败。

## 验证与完成条件

1. 先跑真实现有微信相关回归作为基线：已完成 50/50 通过。
   全套基线另运行 94 项：2 个测试模块因当前 Python 未安装 `requests` 无法导入（`test_ccnu_attachments`、`test_ccnu_download`），1 项跳过；这发生在实现前，不能称全套通过。执行阶段在隔离依赖环境中补足现有声明依赖后再验证，不通过修改旧测试隐藏失败。
2. API 边界测试覆盖真实文档形状、Bearer/idempotency/max-price、搜索跨页精确匹配/同名歧义、分页末页/重复游标/过期/损坏响应/警告、计费预算、崩溃恢复与去重。
3. 本地真实 Chrome 测试证明批量同一 context、多篇结果逐篇落库、只正文不下载图片、验证即停和恢复不重复成功项。
4. 集成测试从名称输入和受控 API HTTP 响应，经真实 Repository、快照、质量、M1/M2 导出到 gzip 文档，核验字段、账号串源、历史正文和交付校验。模型仅在外部网络边界替代，单独声明离线测试范围。
5. 提供用户可运行的命令、输入例子、key 配置说明、映射文件位置、预算/异常/续跑说明。
6. 取得用户实际名称和 key 后，以小批真实 API→Playwright→SQLite→模型→正式交付验收；再按用户范围扩展五十多个账号。缺 key 或名称时不宣称线上端到端完成。

## 工作区与未决事项

当前 `main` 有大量此前未提交的微信实现和主流水线改动，不能从 HEAD 的新 worktree 直接获得这些基础。保留并在现有工作区做针对性改动是默认建议；任何清理、覆盖或提交必须避免混入用户既有改动。

用户于2026-12-02明确批准按设计继续编码。名称清单和 `DATAXAPI_API_KEY` 由用户在代码完成后提供，用一个公众号进行线上测试；当前不调用付费接口。

## 独立设计审阅（2026-12-02）

审阅提出三个重要问题：发布是否允许缺口、是否覆盖图片/视频 tab、用户选择与学校审核如何区分。已在上文明确默认三 tab、完整性发布门槛与独立来源选择字段。以上设计已获用户批准，进入实现；实际进度见实施计划的 Execution ledger。
