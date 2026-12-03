# 公众号URL导入结果（2026-12-03）

导入源：/Users/liweiwei/Documents/Codex/2026-12-02/https-mp-weixin-qq-com-s-3/outputs/公众号URL导入包/

目标：data/ccnu_wechat_datax/single-account-test/pilot.sqlite3（当前已有平安华大正文和采集队列的数据库）。

已校验导入包manifest中7个数据文件的字节数和SHA-256，JSON与JSONL一致，逐条核对URL格式、biz公众号归属、重复项和现有任务冲突；事务新增852条wx_jobs，并在wx_url_import_accounts/articles/missing保留完整来源元数据。

- 华中师大大学生体育健康教育中心：237条。
- 华中师范大学本科招生办：555条，另1篇缺URL单独保留，不生成猜测URL。
- 华中师范大学：60条。

共3个新来源；导入包没有gh原始ID，不将微信读书ID当作原始ID，不伪造身份或学校认证，因此这些新来源保留未核验状态，后续发布仍须补齐身份核验。该条件不影响本次URL归档和入队。未使用wx_dx_articles伪造DataX来源/枚举完成记录。

原始导入包、项目账号/文章映射及导入结果归档：data/ccnu_wechat_imports/2026-12-03-weread-url-package/。修改前数据库已备份到该目录pilot.before-import.sqlite3。

导入后967条任务、4个来源，已采正文仍1篇，保留原有任务状态和已完成单篇模型交付。852条映射全部与队列及预期来源一致；SQLite quick_check=ok。没有网络请求、付费调用、正文抓取或重新模型加工。
