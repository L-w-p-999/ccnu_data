# 平安华大 DataX 线上试采（2026-12-02）

用户提供的DataX密钥已保存到本地`.env`，文件权限0600；Git忽略且不被跟踪。`.env.example`仅占位符。扫描167个可提交文件未发现真实密钥。没有推送远程操作。

- 精确账号：平安华大；原始ID `gh_80d568bb1321`；微信号 `hdbwc2024`。
- API返回主体名称：华中师范大学（服务返回值，非独立认证详情核实）。
- 搜索15页，末页`has_more=false`，仅一个精确名称ID；确认搜索结束后继续文章列表。
- 文章列表已读取10页，保存115条去重URL；仍有下一页，视频/图片标签尚未遍历，不能宣称全部历史或完整URL清单。
- 共25次成功付费调用，API返回费用合计USD 0.50；没有调用API正文接口或真实模型。
- 浏览器第一次访问触发微信安全验证；恢复过程中发现导航执行上下文更替，增加有界重试并通过RED→GREEN本地Chrome回归。
- 最后浏览器返回页面/context已关闭；本次正文成功0篇，未生成正式模型交付或更新正式LATEST。

真实API返回HTTP微信文章链接，新增仅对官方mp.weixin.qq.com域名升为HTTPS，保留provider_url原始值；通过新增回归，并离线重放已缓存响应恢复55条URL，重放网络调用为0，没有为修复重新计费。

文件在`data/ccnu_wechat_datax/single-account-test/`：`output/account_mapping.json`、`output/article_mapping.csv/jsonl`、`live_trial_result.json`、`pilot.sqlite3`。已保存响应与分页游标；无需重复账号搜索，后续链接抓取不消耗DataX费用。

下一步：用户在专用Chrome正常完成微信安全验证后继续正文试采；真实模型阶段另需DASHSCOPE_API_KEY。目前仅DataX密钥已配置。不能将本次URL发现成功描述成正文抓取成功。


## 用户补充后的修正

用户明确：搜索返回多条候选时，直接提取名称完全相等的账号原始ID，无需为了查全局同名翻完搜索页。已修改为命中当页即停止搜索（`matched`与搜索末页`complete`区分），未命中才翻页；文章列表依然全分页。新增回归验证首屏命中只调用一次搜索、一次文章列表，37项DataX及入库/发布测试通过。此前15页搜索属于不必要的额外工作，后续不会重复。

同时在本地模拟页验证人工验证图片误拦问题，允许开启人工等待时加载微信官方验证路径图片，正文图片仍不下载；程序不识别或点击验证码。测试夹具曾用302跳转误触真实验证地址，已改为全本地响应，最终本地验证用例通过。

## 单条URL诊断（用户要求暂停切换）

仅对已保存的第一条URL执行一次程序导航，未取新链接或切换其他文章，约64.4秒后返回needs_verification并结束。网络诊断前800个事件中，原文章路径和验证路径各出现37次文档请求，说明用户看到的快速变化确实存在，但发生在同一篇文章与验证页之间。脚本只调用一次goto，没有点击验证或执行验证码识别。

验证页请求`https://captcha.gtimg.com/TCaptcha.js`，当前worker资源白名单未包含该域，导致引导脚本被拦截。这是已证实的代码缺陷；尚不能据此排除微信服务端风控、网络或后续验证资源问题。修正仅允许人工等待期间、微信官方验证页加载该脚本，尚未对真实微信重试或证实正文成功。

诊断保存在`data/ccnu_wechat_datax/single-account-test/single-url-diagnostic/`（network.json、page.html、page.png、result.json）。现有115条URL保留：1条needs_verification、114条pending，正文0篇；host_pauses已保存暂停，不会自动继续批量。中断请求id9已更正为browser:interrupted。本次诊断没有新增DataX调用。

修正验证：新增本地Chrome回归先失败（验证脚本未执行），修正后worker 6/6通过；Python批量队列16/16通过，git diff --check通过。另行合跑旧browser.cjs测试时卡住约116秒后人工终止，不能声称浏览器全部测试通过；此次未改旧reader。真实文章仍未取得，不自动续跑。

## 验证页循环保护

根据单URL诊断补充有界保护：同一次读取第三次导航进入官方验证页即返回needs_verification，后续由现有批量host_pauses暂停；监听器在读取结束后解除，正常文章不受影响。本地RED测试旧代码10秒超时，修正后约1.6秒通过。worker7项、阅读器URL/context两项、微信Python103项通过；没有再次访问微信，真实正文仍0篇。已确认API费用USD0.50，另有1条pending调用状态，不能当作API完整枚举。

- 单URL引导修正复测：耗时3.97秒，TCaptcha.js返回200，但captcha.gtimg.com/static/tcaptcha-frame.27858ccb.js与t.captcha.qq.com/tcaptcha-frame.27858ccb.js遭拦，证明只放行引导不足；循环保护在3次验证导航后停止。没有切换其他文章、没有DataX调用、正文仍0篇。
- 按观察到的两个精确验证域补齐HTTPS资源，仅人工等待期间且顶层是mp.weixin.qq.com/mp/wappoc_appmsgcaptcha时允许，支持其子框架图片；普通文章及任意其他域仍不放行。新增本地RED→GREEN测试验证组件脚本、子框架和图片、普通文章隔离；worker8/8通过。真实验证仍待人工进行，未宣称正文或正式模型发布成功。
- 本轮诊断目录归档名single-url-diagnostic-bootstrap-fix保存3.97秒复测。先前64.4秒文件已被同目录复测覆盖，37次原文章/验证页请求结论来自当时已查看的日志输出；不可将该归档误称原始64秒网络证据。

- 完整验证资源修正后再复测同一URL：124.61秒后needs_verification，正文0篇。文章与官方验证页各2次文档请求，未重现之前持续高速循环；TCaptcha.js、tcaptcha-frame组件、drag_ele挑战框架、tdc.js及cap_union验证相关接口均有HTTP200响应。200仅证明资源/接口响应，不能宣称人工验证通过。用户窗口操作情况尚未收到答复，不再次自动开窗，等待用户反馈。批量和DataX发现保持暂停。

## 浏览器环境异常与验证频繁排查

用户反馈当前验证提示过于频繁。检查已保存HTML，顶层为“环境异常，完成验证后即可继续访问”，验证码浮层明确显示“尝试太多了，2s后自动为您刷新验证码”。本地about:blank审计（没有请求微信）显示Chrome158.0.8127.89、navigator.webdriver=true、语言zh-CN/zh、时区Asia/Shanghai、cookieEnabled=true。自动化标记可能是平台风控输入之一，尚无证据证明它是触发原因；不修改navigator、不伪装指纹、不换IP尝试规避。

此前人工等待只识别顶层提示，未读取腾讯跨域验证子框架的频繁提示，导致页面可继续自动刷新。新增仅在验证场景读取已观察到的两个精确腾讯验证域子框架文本，遇“尝试太多了/操作或验证频繁”立即返回rate_limited，由既有批量停站机制保留暂停。RED旧代码返回needs_verification，GREEN本地worker9/9通过。此次没有访问真实微信或提交验证码，115条URL保留，正文仍0篇。

下一步需要在平台解除频繁限制后，对照用户平常的Chrome手动访问同一链接；若普通浏览器正常而专用自动化窗口异常，再判断会话/自动化环境差异。若两者均频繁，优先等待平台恢复并检查当前网络；不能给出无依据的固定解封时间。

## 用户要求复核列表接口是否包含正文

实际新增请求一页`wechat_mp.accounts.articles.list`，id=gh_80d568bb1321、tab=articles、view=full，request_id=fe7f9d99-a9a3-4790-88d6-4ef3680a2312，收费USD0.02，返回10条。首条text44字符，是消防宣讲活动的短摘要；其余text长度0/30/55等，没有body/content/html字段。与已保存官方文档一致，该接口提供digest而非全文。响应样例保存在`article-list-body-inspection.json`。未继续翻页、未运行浏览器；全文接口`wechat_mp.articles.get`尚未调用，本次请求不代表批准替换既有Playwright架构。
