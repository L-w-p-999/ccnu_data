# 公众号URL导入结果：计算机学院（2026-12-04）

导入源：`/Users/liweiwei/Desktop/weread-mp-fetcher/out/ccnu-cs-catalog-all-862.json`（SHA-256 `c602863229128880d733086599fba107f804807692bf639950133680c923643b`）。

目标：`data/ccnu_wechat_datax/single-account-test/pilot.sqlite3`。

## 结果

源目录共 862 条记录：

- 58 条已有原文 URL，全部导入任务队列（`wx_jobs`，`status=pending`），`expected_account=WXA-1d402e28b5b7a40e`。
- 804 条无 URL（抓取端 `linkStatus=unresolved`、`resolveStopReason=missing_meta`），保留在 `wx_url_import_missing`，不生成猜测链接。
- 导入账号：华中师范大学计算机学院，`original_id=gh_3f257a5c306f`（项目 DataX 账号搜索核验，证据 `f90ce28d-159a-4b4c-9207-923feaa437bb`），`biz=MzkxMzIyNDg5Mg==`，`MP_WXS_3913224892`，项目 `wechat_account_id=WXA-1d402e28b5b7a40e`。
- 导入 `import_id=weread-catalog-c602863229128880`，写入 `wx_url_import_accounts` 1 条、`wx_url_import_articles` 58 条、`wx_url_import_missing` 804 条。
- 58 条 URL 与库内 `wx_jobs`、`wx_articles`、`wx_dx_articles`、既有导入包逐一比对，无重复；新增 58 条任务，任务总数 7168 → 7226。
- SQLite `quick_check=ok`；导入前数据库备份到归档目录。

## 校验

- 每条 URL 的 `__biz`、`mid`、`idx`、`sn` 均与目录字段一致，`__biz` 与账号 biz 一致。
- 发布时间与 Unix 时间戳逐条一致。
- 没有网络请求、付费调用、正文抓取、模型调用或身份伪造；正文导入 0 条。
- 微信读书目录列表已确认末页（`listFinished=true`、`list_stop_reason=empty_page`、`next_offset=480`），但 804 条无链接文章仍需后续解析，本批不视为已完成历史覆盖。

## 文件更新

- 数据库：`data/ccnu_wechat_datax/single-account-test/pilot.sqlite3`（账号、导入台账、58 条任务、804 条缺失记录）。
- 导入归档：`data/ccnu_wechat_imports/2026-12-04-weread-cs-catalog-862/`，含 `urls.txt`（58 条）、`articles.json/jsonl/csv`、`missing_urls.json`（804 条）、`accounts.json/csv`、`manifest.json`、`import-result.json`、源目录快照与导入前数据库备份。
- 归并导出：重新生成 `data/ccnu_wechat_datax/single-account-test/consolidated/accounts.csv`、`articles.csv`、`articles.jsonl`、`INTEGRITY_REPORT.md`。本次归并同时反映数据库当前已有的其他任务（7226 条任务、658 篇已采文章），不是本批导入新增正文。

## 后续

- 58 条已入队 URL 可在后续 URL 阶段按既有风控策略串行采集，本批未触发抓取。
- 804 条缺失 URL 需在后续通过其他枚举/解析途径补齐；不应伪造 URL 或标记为 DataX 枚举完成。
