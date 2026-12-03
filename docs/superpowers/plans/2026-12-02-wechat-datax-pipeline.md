# DataX 微信完整链路 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 从公众号名称经DataX账号与全量URL映射、Playwright正文入库到现有模型正式交付。
**Architecture:** SQLite保存请求幂等记录、分页进度、账号和文章映射；独立API客户端与发现器；流式浏览器worker；现有Repository及知识库流水线继续负责原件版本和交付。
**Tech Stack:** Python 3.11+标准库、SQLite、Node.js、Playwright、现有M1/M2/M3。
**Spec:** `docs/superpowers/specs/2026-12-02-wechat-datax-pipeline-design.md`，用户于2026-12-02批准继续编码。

## Global Constraints

- API严格使用已核实GET/query/id/cursor契约；Bearer只入请求头，不落日志。
- 三tab遍历至has_more=false；不传limit、不截断单页、不限制一年历史。
- 原始ID、biz、项目来源ID分别存储；名称唯一精确匹配后才选源。
- 来源选择与学校主体审核分开；不覆盖既有台账审核和权威等级。
- 浏览器全局串行至少5秒、复用context、逐篇落库；验证码/限流持久停批。
- SQLite为权威续跑状态；API调用前落幂等键；未完成默认不得发布。
- key与名称未提供前只验证离线/本地链路，不宣称线上全量验收。

## Review Focus

- 同名歧义、跨页才出现精确名称、返回重复ID：测试唯一身份选择和歧义停止。
- 游标重复/过期、坏条目、警告、崩溃：测试不虚报完整性和恢复不重复收费。
- 原始ID与文章作者不一致、已有审核撤回：测试不投影串源正文。
- 浏览器验证、超时、空媒体、进程崩溃：测试逐条提交和可恢复停批。
- 缺口、skip模型、不同数据库、正式指针：测试发布门槛和冻结账号目录。

### Task 1: DataX客户端与持久请求

**Files:** Create `tools/ccnu_wechat/datax_client.py`, `datax_state.py`; Test `tests/test_ccnu_wechat_datax.py`.
**Interfaces:** `DataXClient(db, api_key, *, send=None, max_calls, max_spend, ...)`; `call(endpoint, params) -> dict`。状态表只保存请求参数、幂等键、响应、审计，不保存认证头。
- [ ] 写失败测试：正确参数、头、拒绝重定向泄钥、预算、错误不含key、同请求恢复重用幂等键。
- [ ] 运行unittest观察RED。
- [ ] 实现客户端与SQLite状态；超时/结算未知持久待恢复，过24h拒绝自动重发。
- [ ] 运行测试观察GREEN，记录结果。

### Task 2: 名称与URL发现

**Files:** Create `tools/ccnu_wechat/datax.py`; extend Task1测试。
**Interfaces:** `load_names(path) -> list[dict]`; `discover(repo, client, names, tabs, restart=False) -> dict`; `export_mappings(repo, output) -> dict`。
- [ ] 写跨页搜索、同名歧义、三tab去重、末页、重复游标、损坏条目、断点续跑测试。
- [ ] RED后实现事务分页、持久候选与映射、明确覆盖状态及JSON/CSV导出。
- [ ] GREEN后继续入库接入。

### Task 3: 常驻浏览器队列

**Files:** Create `tools/ccnu_wechat/browser_batch.py`, `browser_worker.cjs`; Modify `browser.cjs` only where needed; Test `tests/test_ccnu_wechat_batch.py`, `test_ccnu_wechat_worker.cjs`。
**Interfaces:** `BrowserSession(profile, headless=False, verify_wait_seconds=0)` context manager; `.fetch(url) -> browser result`; `fetch_batch(repo, output, *, limit, session_factory=BrowserSession, ...)`。成功调用`Repository.capture`，输入队列按expected_account；成功项不重抓。
- [ ] RED：同context多篇逐篇入库、只正文、验证即停、超时保留旧正文。
- [ ] 实现逐行JSON协议和有界响应读取，复用readArticle；不自动绕验证码。
- [ ] GREEN：Python回归及真实本地Chrome测试；保留单篇旧行为。

### Task 4: 来源入库、目录与发布

**Files:** Modify `repository.py`, `kb.py`, `tools/ccnu_kb/eval_m3.py`; Create `tools/ccnu_wechat_datax.py`; Test `tests/test_ccnu_wechat_datax_pipeline.py`。
**Interfaces:** `source_selection=user_selected`与`identity_verified`独立于review_status；API文章映射核验原始ID与页面稳定身份。CLI阶段`discover/fetch/status/run`，run严格要求发现和抓取完成，再调用现有`pipeline.run_pipeline`，禁止skip。
- [ ] RED：无组织新来源可受证据约束入库、串源与撤销拒绝、历史保留、完整性发布门槛。
- [ ] 统一来源资格函数供Repository和验收器使用；冻结发现状态到账号目录。
- [ ] CLI配置、密钥安全读取、预算/重启/恢复参数和正式发布串联。
- [ ] GREEN：真实Repository→快照→质量→M1→M2导出→M3集成测试；模型仅外部边界替代。

### Task 5: 文档和最终验证

**Files:** Create `configs/wechat_datax.json`, `configs/wechat_names.example.txt`; Modify 微信说明和README；报告`reports/ccnu-wechat-datax-implementation-2026-12-02.md`。
- [ ] 记录命令、输入输出、费用、断点、身份与全量边界。
- [ ] 运行微信/知识库相关测试及完整套件，报告既有依赖失败；git diff --check和CLI dry-run。
- [ ] 独立整体验证；修复重要问题；保留未提交的既有用户改动，不擅自混合提交。
- [ ] 名称/key到齐后真实小批端到端；未到齐保持目标未完成。

## Execution ledger

- 2026-12-02 用户明确批准设计并要求编码；在包含既有未提交微信基础的当前工作区实施，不创建缺失基础代码的HEAD worktree，不覆盖或提交既有改动。
- Baseline: 微信50项通过；全套94项，2模块缺requests导入失败，1 skipped。

- Task1/2: 客户端、持久请求、三tab分页、输入与导出已实现；受控API测试已观察RED→GREEN。独立审查发现缺口被超时覆盖、嵌套响应类型、费用汇总三项，已分别增加失败回归并修复。
- Task4: 来源规则、SQLite投影、账号目录与正式发布CLI已实现；真实Repository→快照→质量→M1→受控M2→M3→LATEST测试通过。发布目录增加DataX输入摘要，拒绝混用不同数据库或旧快照。
- Ruling: 用户2026-12-02明确要求代码完成后另行指定单号线上测试；当前不请求API key、不调用付费DataX或真实模型，目标保留线上验收待办。
- Ruling: 使用当前工作区增量实施，不提交或搬移大量既有未提交基础；代码文件与测试为可审阅结果。
- 测试清理：去除测试类继承导致的重复执行，聚焦DataX及发布28项独立行为测试通过。
- Task3: 常驻worker、Python通信、终态原件、来源作用域、显式resume/retry_failed已实现；主代理补齐CLI参数集成和恢复测试。批量/协议16项通过，真实Chrome worker4项、原单篇3项通过。
- Task4 final fixes: 来源撤销后完成检查、长链接稳定身份一致、wrong-account刷新保留旧正文、M2覆盖不足阻止DataX发布。重要审查项均有RED→GREEN回归。
- Task5: 配置、输入示例、README和使用说明已更新。最终微信101/101、知识库14/14；完整169项有既有附件4failures/4errors/1skip，详见实现报告。compileall/diff/CLI dry-run通过。
- Code deliverable ready for user-selected single-account live test. Live DataX→Chrome→actual model acceptance remains pending user account/key; no paid calls made. Do not mark whole goal complete yet.

- 用户补充2026-12-02：搜索页命中精确名称立即取ID并停止继续搜索；未命中才翻页，文章列表仍全分页。新增测试观察旧逻辑继续请求cursor失败，修改后24项DataX测试通过；本次改动未调用付费API。

- Live test: 已取得平安华大精确原始ID及115条去重URL；用户要求仅消费已有URL后已停止DataX发现。25次已确认成功调用共USD0.50，另1条pending记录不视为成功/完整，未重新收费续跑。
- Browser diagnosis: 单URL64.4秒诊断记录文章↔验证页反复跳转，并确认captcha.gtimg.com/TCaptcha.js遭worker路由拦截。仅放行人工等待期间微信验证页的该引导脚本；真实验证码后续依赖仍未验证。
- Ruling: 同一readArticle读取第三次进入官方验证页即返回needs_verification，由现有批量host_pauses持久停止；避免站点脚本循环造成持续文档请求。基于单URL实测循环证据，非速度阈值推测；不自动解决验证码、不自动重试真实微信。
- Browser loop RED→GREEN: 本地模拟文章↔验证页，旧代码10秒超时；修正后约1.6秒通过。worker7/7、阅读器URL与context恢复2/2、微信Python103/103通过；知识库回归见/tmp/ccnu-kb-loop-regression.log；diff和Node语法检查通过。
- Goal audit: 接口契约、本地映射、分页、来源入库、导出发布门槛已有代码和受控集成证据。真实样本正文0篇、API枚举未完、真实模型发布未运行，因此整体目标未完成。115条URL与暂停状态保留；不得恢复全量发现或批量浏览，除非用户重新要求。

- 单URL引导修正复测：耗时3.97秒，TCaptcha.js返回200，但captcha.gtimg.com/static/tcaptcha-frame.27858ccb.js与t.captcha.qq.com/tcaptcha-frame.27858ccb.js遭拦，证明只放行引导不足；循环保护在3次验证导航后停止。没有切换其他文章、没有DataX调用、正文仍0篇。
- 按观察到的两个精确验证域补齐HTTPS资源，仅人工等待期间且顶层是mp.weixin.qq.com/mp/wappoc_appmsgcaptcha时允许，支持其子框架图片；普通文章及任意其他域仍不放行。新增本地RED→GREEN测试验证组件脚本、子框架和图片、普通文章隔离；worker8/8通过。真实验证仍待人工进行，未宣称正文或正式模型发布成功。
- 本轮诊断目录归档名single-url-diagnostic-bootstrap-fix保存3.97秒复测。先前64.4秒文件已被同目录复测覆盖，37次原文章/验证页请求结论来自当时已查看的日志输出；不可将该归档误称原始64秒网络证据。

- 完整验证资源修正后再复测同一URL：124.61秒后needs_verification，正文0篇。文章与官方验证页各2次文档请求，未重现之前持续高速循环；TCaptcha.js、tcaptcha-frame组件、drag_ele挑战框架、tdc.js及cap_union验证相关接口均有HTTP200响应。200仅证明资源/接口响应，不能宣称人工验证通过。用户窗口操作情况尚未收到答复，不再次自动开窗，等待用户反馈。批量和DataX发现保持暂停。
