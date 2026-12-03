# DataX 微信采集链路实现与验证

代码已实现，尚未使用真实DataX key、真实模型或用户指定账号做线上验收。用户要求代码完成后另行指定一个公众号测试，因此没有发起付费业务调用。

## 已实现

- `tools/ccnu_wechat_datax.py`：`discover/fetch/status/run/publish`，支持TXT/CSV/JSON名称输入、费用/调用预算、断点恢复、显式重启与部分发布。
- `tools/ccnu_wechat/datax_client.py`、`datax_state.py`：已核实的GET/Bearer接口，持久幂等键、24小时保障到期停止、成功响应缓存、限流停止后续请求、费用审计，禁止跳转泄露认证头。
- `tools/ccnu_wechat/datax.py`：跨页精确名称匹配、同名歧义、显式原始ID选择，默认三个tab遍历至明确末页，63条单页不截断、全历史无一年限制、逐页原子进度、原始ID与URL映射、CSV/JSON导出。
- `browser_batch.py`、`browser_worker.cjs`：一个常驻Chrome context、JSONL逐条返回、正文及HTML即时归档、禁图片下载、5秒导航间隔、有界通信/退出清理、来源过滤、成功项跳过、验证/限流持久停批、显式恢复及失败重排。
- `source_policy.py`、Repository：用户选源与学校认证分开；页面原始ID和列表映射核对、长URL与biz/mid/idx核对、来源撤回拒绝、错账号刷新保留旧正文、WX稳定ID和原件版本。
- 原知识库M1/M2/M3：冻结账号与DataX完整性/缺口、不可读媒体元数据到目录；要求正文投影与当前来源资格一致；DataX发布的模型覆盖不足为错误，阻止正式指针更新。发布目录绑定数据库、采集状态与正文哈希和模型参数，拒绝过期快照恢复。
- 配置 `configs/wechat_datax.json`、名称示例 `configs/wechat_names.example.txt`；使用说明在 `docs/微信公众号采集使用说明.md` 的DataX章节。

正式输出沿用交接指南：`05_delivery/documents.jsonl.gz`、`chunks.jsonl.gz`、`kb_catalog/`及SHA-256清单；只有验收通过后更新`LATEST.json`。原始采集数据仍在配置的`pilot.sqlite3`，不以CSV或TXT阅读包代替正式交付。

## 验证证据

2026-12-02运行并检查结果：

- 微信Python回归 **101/101通过**，含DataX API/发现、SQLite入库、批量协议、CLI实际调用和完整模型发布路径。
- 知识库Python回归 **14/14通过**。
- 本地真实Chrome worker回归 **4/4通过**：同context多篇、图片请求阻止、429受限、删除/纯图片识别、引用删除文字的正常文章仍可读。
- 原单篇Chrome兼容回归 **3/3通过**。
- 新代码compileall、`git diff --check`、CLI help及无网络dry-run通过。
- 完整套件169项：4 failures / 4 errors / 1 skipped。8个失败子项都位于未修改的附件/下载模块，单独执行这些模块同样复现；不能宣称全套绿色。

完整套件未通过项：

1. `test_initial_browser_batch_queues_multiple_sites_per_worker`，workers=4与6各一项：磁盘空间预算。
2. `test_tail_few_sites_fill_full_batch_limit_and_parallel_import_commits_cleanly`：磁盘空间预算。
3. `test_collect_attachments_and_browser_downloads_stage_inside_disk_folder`：磁盘空间预算。
4. `test_cross_subdomain_ccnu_attachments_scheduled_without_poisoning_parent_pause`：既有跨站附件路由断言。
5. `test_fetch_attachment_and_review_download_use_temp_staging_and_cleanup`：既有下载回退/网络环境行为。
6. `test_is_target_url_matches_only_expected_gs_download_links`：既有下载URL路由断言。
7. `test_project_dotenv_exists_and_loads_ds_api_env`：项目未提供.env。

临时虚拟环境安装requests/openpyxl/pypdf仅用于完整测试，不修改系统Python或项目密钥。日志存 `data/ccnu_wechat_datax/implementation-verification-2026-12-02/`。

独立审查后修复并增加RED→GREEN回归：累计缺口不能被超时覆盖、损坏嵌套响应不能崩溃、费用与重试计数、旧发布目录绑定、撤回来源的完成状态、长链接页面身份冲突、错账号不覆盖旧正文、模型失败不能更新正式指针。没有待保留的重要代码审查发现。

## 首次单号线上测试

等用户指定公众号并提供key后，先使用单号名称文件和独立试验数据库/输出/发布目录，避免修改正式来源与发布指针。先dry-run，再以明确费用预算执行发现，检查精确名称和原始ID、三tab末页与映射；之后抓正文并用现有模型加工，核验最终gzip及来源目录，再决定扩展五十多个账号。真实接口响应若与公开契约不同，需要按实际证据调整，离线通过不等于线上通过。

当前接口结束仅证明DataX返回列表已遍历，不证明被删除、隐藏或API未提供历史也已覆盖。图文中的图片文字不做OCR；无可读正文媒体保存原件与状态，不生成空文档。发现或抓取有待处理缺口时，默认停止正式发布。
