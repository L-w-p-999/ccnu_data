# 华师知识库打标前网页筛选实施方案

**目标**　从全量网页中筛出内容完整、可以独立引用且能定位原文证据的材料，把人工与模型标注集中在有用、可验证的内容上。

**架构**　只读快照 → 证据提取 → 资格判定 → 去重与复核 → 按预算导出。主题、规则、特征提取器和复核结果分别版本化。每个页面都有可追溯的筛选理由。

**首版环境**　Python 3、SQLite、JSON 和 CSV。以独立目录运行筛选，使用仓库中已有的采集库与网页解析器。

## 进度交接（2026-11-25）

**当前任务**　为 83,207 篇已冻结网页做打标前质量筛选。用户确认的标准是网页是否有完整、可独立引用的信息。以网页表达的主体事实和必要限定为准，保留原文证据。实际用户提问尚无观测数据，早先配置的 11 个问题只用于回归验证。附件采集由另一条工作线处理。

### 已完成和验证

| 工作 | 结果与用途 |
| --- | --- |
| 数据质量审计 | 已核实标题错位、发布与截止日期混淆、表格行列与业务入口丢失、附件或图片承载正文、名单权限等问题。具体案例和统计见 [数据质量审计](../../../reports/ccnu-knowledge-data-quality-2026-11-24.md)。 |
| 输入快照 | 已冻结 83,207 篇网页的 URL、标题、正文、日期与来源。后续评估和重跑共用同一份 [快照清单](../../../data/ccnu_web_topics/snapshot-2026-11-24/snapshot.json)。 |
| 自动聚类 | 83,093 篇归入 128 个簇，完整回放的产物哈希一致。最大簇有 14,489 篇，包含多种内容及 81 篇旧规则首批候选。聚类用于辅助抽样和发现主题。 [主题簇报告](../../../data/ccnu_web_topics/run-2026-11-24-k128/topics.md) |
| 问题级证据试跑 | 11 个问题中 9 个找到符合配置的证据，共 8 篇唯一候选，14 段原文定位核对通过，回放产物哈希一致。 [问题级证据](../../../data/ccnu_screening/trial-evidence-v2/selection.md) |
| 全库通用规则试跑 | 1,752 篇匹配强格式规则，5,243 篇有单项证据，74,801 篇待评估，1,220 篇专用资料待核，134 篇需回原页，57 篇为纯链接来源。60 篇优先复核样本的 181 段原文切片已与冻结正文比对。全量原样回放哈希一致，31 项仓库测试已通过。 [全库筛选清单](../../../data/ccnu_screening/intake-v2-2026-11-24/triage.csv) · [运行清单](../../../data/ccnu_screening/intake-v2-2026-11-24/run.json) |

**当前阻碍**　通用规则高度偏向条款、显式办理材料和固定字段。命中数 1,752 只用于定位优先复核页。全库可独立引用的数量尚未估计。已确认漏筛《校园网使用指南》，它给出了校园网登录方式和密码重置入口。新闻、赛事、讲座、人物简介和论文摘要中也能看到可以独立摘出的事实或观点。内容是否完整、时效是否适用、能否对外发布和是否值得用精标预算，需要分别记录。 [校园网指南样例](https://art.ccnu.edu.cn/info/1195/13287.htm)

### 正在进行的分层复核

已用固定哈希种子抽出 **108 篇**，并随机打乱展示顺序。已查看正文摘录并发现反例，逐页结论还未定稿，也未用样本外推全库。交接清单保留网址、分层与样本权重所需的分母、正文摘要及空白复核列，可以直接续做。 [108 篇盲抽样本](../../../reports/ccnu-web-citation-audit-sample-2026-11-25.csv)

| 层 | 总页数 | 样本数 |
| --- | ---: | ---: |
| 未命中且原始正文不足 150 字符 | 2,057 | 16 |
| 未命中且正文为 150–499 字符 | 15,641 | 20 |
| 未命中且正文至少 500 字符 | 57,103 | 40 |
| 单项证据 | 5,243 | 16 |
| 优先候选 | 1,752 | 12 |
| 回查原页 | 134 | 4 |

抽样口径为冻结正文的字符长度，含空白与换行。每层按 `SHA256("20261124-quote-audit-v2|" + url)` 升序截取样本，再按 `SHA256("20261124-blind-order-v2|" + url)` 升序混排并从 1 编号。专用资料和仅含纯链接的来源页另列，本轮抽样未覆盖。复核时可隐藏规则来源和分层列，减少已知机器判定对结论的影响。

### 接手后怎么继续

1. 按样本网址从同一快照还原全文。为每篇记「主旨完整可引用」「仅有部分可引用事实」「题录或导引」「需查原始 HTML、图片或附件」。原文证据建议保存引用段落或稳定字符位置。名单等权限问题单独记，往年资料也单独标历史时点。
2. 按层计算通过率和漏筛，按层总页数加权，连同样本量与不确定性报告。用复核结论对比规则，先量化漏掉的页面类型，再决定如何扩规则或优化解析。维护固定复核集，便于对比新旧版本。 
3. 只把已确认的空壳、跳转、模板和重复来源用于节省初始标注。对有实质内容的网页按信息完整性核查；优先保留来源，证据缺失的送补证。1,752 篇和 60 篇样本都保持候选身份。

现有可重跑入口和目录位于本方案下文。通用筛选使用 `tools/ccnu_screen_content.py`，核心规则在 `tools/ccnu_selection/intake.py`。沿用冻结快照，输出到新目录。筛选运行产物与附件采集库独立。

## 1. 筛选目标和当前基线

2026 年 11 月 24 日 16:54（北京时间）的低成本规则试跑覆盖 **83,207 篇**网页。结果为首批候选 1,128 篇、待复核 1,623 篇、专用资料 2,516 篇、仅作来源 132 篇、暂缓 77,808 篇。候选占网页数的 1.36%、正文字数的 2.31%。抽样还发现往年通知和内部制度混入候选。这些结果用作分布基线和测试样本，原试跑仅留筛选结果，无法从 CSV 精确还原当时的输入及运行配置。 [试跑结果](../../../reports/ccnu-web-labeling-triage-2026-11-24.csv) · [数据审计](../../../reports/ccnu-knowledge-data-quality-2026-11-24.md)

| 首轮主题 | 用户问题 | 优先文档 |
| --- | --- | --- |
| 教务 `academic_affairs` | 如何休学、复学、补考、申请成绩证明？ | 教务与研究生院的办事指南、学籍规定、操作通知 |
| 学生资助 `student_aid` | 哪些人能申请？材料、办理入口和截止日期是什么？ | 资助政策、申请指南、申报通知 |
| 校园办事 `campus_services` | 学历核实怎么代办？怎么报销、办卡、申请住宿？ | 档案、校医院、后勤、信息化部门的办事流程 |
| 招生 `admissions` | 哪些人能报名？在哪申请？提交什么材料？ | 简章、报名须知、更正通知 |

每个主题的配置填写典型问题、合格与排除样本、发布单位、适用对象和最低证据。活动报道、科研、招聘、采购和校史资料可以在各自专题中重新评分，复用同一份网页快照。

### 全库的前置筛选以原文完整性为准

全库筛选入口从网页本身找原文证据，逐条检查能否说清对象、事实和必要限定。源码固定通用线索，如有明确动作的制度条款、要提交的材料、受理渠道和有日期的具体安排。截断的句段、需要查看附件或附表的材料留作补查。抽取正文只有导航或标题的页面回原页核验，纯链接页保留为来源。初筛候选抽样时限制同站和标题年度系列的重复，网页原有判定仍分别保留。

冻结快照试跑扫描 83,207 篇网页。1,752 篇命中首轮窄规则，列作优先复核；5,243 篇命中单项证据；74,801 篇尚未做内容判定。本次只测了规则命中量，全库可引用比例需要分层抽样单独估计。核对确认，正文含登录办法和密码重置入口的校园网指南，在本次规则下仍列为「正文待评估」。首轮按证据类型和来源抽 60 篇。候选仅表示规则发现了可定位证据，仍需按原件核对事实对象、限定条件、现行效力与发布范围。其余正文留作低成本抽查和新规则回放。 [全库分流](../../../data/ccnu_screening/intake-v2-2026-11-24/triage.csv) · [首轮原文证据](../../../data/ccnu_screening/intake-v2-2026-11-24/review.md)

~~~powershell
py -3 -X utf8 tools/ccnu_screen_content.py --snapshot data/ccnu_web_topics/snapshot-2026-11-24 --out data/ccnu_screening/intake-new --sample-limit 60
py -3 -X utf8 tools/ccnu_screen_content.py --replay data/ccnu_screening/intake-new --out data/ccnu_screening/intake-new-replay
~~~

具体校园问题可以在全库初筛之后用于证据回归和专题取样。已保存的 11 问仅用于试验这一环节。 [问题配置](../../../configs/ccnu-screening/evidence-questions-v2.json) · [问题级证据试跑](../../../data/ccnu_screening/trial-evidence-v2/selection.md)

### 可回放的主题发现

主题产生采用两层。全库网页用无监督聚类发现主题候选，筛选主题配置负责记录确认后的业务范围、用户问题与最低证据。四项首轮业务范围用于核查聚类结果，算法训练不使用这些标签。

1. 使用 `snapshot` 冻结 URL、标题、正文和来源。所有页面按 URL 排序，压缩快照及统计量记录内容摘要。
2. 使用 `cluster` 提取标题与正文头尾的中文 2–4 字片段和英文单词。用 TF-IDF 生成稀疏特征，再通过 MiniBatchKMeans 生成主题簇。相同有效输入合并训练，逐页归属仍分别输出。
3. 查看每簇的代表篇目、候选主题词与边界样本。将同一具体事项的簇关联到同一业务主题。站群模板簇、新闻簇和语义混合簇记录分流或复核理由。模型距离和分差辅助抽样。
4. 每次确认主题时记录簇 ID、运行摘要、代表证据、适用范围和版本。簇 ID 只在一次运行的空间内解释，长期主题使用独立 ID。改变簇数或特征参数触发新运行，再按共同 URL 比较归属。
5. 使用 `replay` 验证冻结快照、源码、依赖、簇数和种子后重算。同输入同版本的归属清单、主题摘要和样本报告须逐字节一致。

聚类程序依赖固定版本的 [Python 包](../../../tools/ccnu_topics/requirements.txt)，使用 [主题发现入口](../../../tools/ccnu_web_topics.py) 运行。三个输出目录应为新目录。

~~~powershell
py -3 -X utf8 tools/ccnu_web_topics.py snapshot --db data/ccnu_web_pilot/pilot.sqlite3 --out data/ccnu_web_topics/snapshot-a
py -3 -X utf8 tools/ccnu_web_topics.py cluster --snapshot data/ccnu_web_topics/snapshot-a --clusters 128 --seed 20261124 --out data/ccnu_web_topics/run-a
py -3 -X utf8 tools/ccnu_web_topics.py replay --run data/ccnu_web_topics/run-a --out data/ccnu_web_topics/replay-a
~~~

聚类读取限长的词面特征，无法把所有同义或跨页事项自动归并。纯链接及特征不足的页面保留在归属表里并标明原因。聚类输出供筛选，证据、可见范围和标注预算仍按本文判定规则执行。

## 2. 输入、证据和产物

### 输入快照

- 源库 `data/ccnu_web_pilot/pilot.sqlite3` 的 `documents` 定义网页集合。`pages` 提供原始 HTML、哈希与抓取时点，`jobs` 提供来源和父级发现关系，`attachment_links`、`attachment_versions`、`pdf_documents` 提供附件和可用证据。当前业务范围以该已入库网页集合为分母。
- `snapshot` 用只读连接和 SQLite 备份接口生成独立、一致的副本。备份完成后关闭源连接，在副本上核对必要表和记录，下游全部读取该副本。快照清单记录时间、数据模式、网页与附件数、源标识及副本 SHA-256。校验通过后原子发布目录。快照是受控数据，保留原有访问边界。
- 回放依赖的主题配置、来源与权限字典、复核结果和模型缓存均固定版本或文件哈希。文档证据用到的原始字节来自快照或同清单的不可变文件。源库持续写入时，运行中的筛选只读取已完成的快照。

### 一页一条决策

| 字段 | 契约 |
| --- | --- |
| `document_id` | 由来源 ID 和规范化 URL 生成。仅剔除片段和已确认的跟踪参数，保留业务参数和原始 URL |
| `document_version_id` | 文档 ID 与输入内容指纹组合。指纹覆盖用于判定的正文、原始 HTML、元数据和引用附件版本 |
| `decision`、`reason_codes`、`theme_ids` | 单一主状态、稳定排序的理由码与主题 ID。保留规则冲突及命中信息 |
| `url`、`visibility` | 原始网页 URL 与可见范围。证据片段和标注包沿用该范围，子证据适用更严格限制时以子证据为准 |
| `evidence_refs` | 指向文档版本与原文定位。HTML 用节点路径和文本偏移，PDF 用页码，表格用工作表和行列，链接带原锚文字和目标。保留规范化文本到原文的位置映射 |
| `group_id`、`representative_id` | 重复组及代表文档。每个成员仍独立保留来源、版本和权限 |
| `score`、`selected`、`review_status` | 整数优先级、预算包标志、复核结果。只有 `CANDIDATE` 状态可被选入标注包 |
| `snapshot_id`、`policy_version`、`extractor_version`、`as_of` | 可还原判定时的输入、规则、提取器与业务基准日。运行 ID 存在外层清单 |

产物为 `decisions.jsonl`、`triage.csv`、`review_queue.csv`、`labeling_candidates.csv` 和 `manifest.json`。JSONL 是判定依据，CSV 带理由和定位，不导出整篇正文。标注器仅在授权范围内读取相应证据片段。每轮统计分流量、代表页量、证据字符数、复核量和模型调用数。

## 3. 先用低成本信号确定送标资格

### 证据提取

1. 从 HTML 恢复真正标题、正文节点、表格行列、锚点和图片。按模板识别导航、页脚和打印按钮，用去除控件后的内容计算证据。纯链接保留目标，附件页保留父子关系。
2. 扫描业务事实类型，至少覆盖 `eligibility`（对象与资格）、`materials`、`procedure`、`deadline`、`service_link`、`fee`、`contact`、`article_clause`。证据必须能回定位。多处重复同一句只算一个事实。报道中只提及召开评审会时，不产生申请条件证据。
3. 提取业务周期、明确的生效或截止日期及其类型。缺发布日期的老制度保留候选资格。对失效、终止、延期等只使用原文可证的状态。
4. 图片、缺原件、待 OCR 或表格失去行列时，记录证据依赖。网页本身能回答问题时保留已证实的部分，附件后续可单独补证。

### 判定表

按顺序匹配第一条适用规则。命中理由码采用稳定标识，显示文字独立维护。

| 主状态 | 命中条件 | 理由码示例和去向 |
| --- | --- | --- |
| `SPECIAL` | 身份权限不适用于当前工作区；确认是含个人名单、个体处分或送达等事项 | `ACL_SCOPE_RESTRICTED`、`INDIVIDUAL_DECISION`。专用范围内复核，通用包无正文访问 |
| `SOURCE_ONLY` | 确认是演示模板，或仅有跳转链接、去控件后无有效正文且没有图片、表格、附件等实质载体 | `LINK_ONLY`、`TEMPLATE_EMPTY`。保留原始 URL、跳转和发现关系 |
| `DEFERRED` | 已确认是主题外的动态、内部事务或已经结束的一次性事项，或标题与正文都缺少主题信号 | `OUT_OF_SCOPE`、`HISTORICAL_EVENT`、`THEME_NOT_MATCHED`。保留理由，以便主题回放和漏筛抽样 |
| `NEEDS_EVIDENCE` | 明确匹配在用主题，但必要信息位于未取得附件、须 OCR 的图像或待恢复的表格 | `ATTACHMENT_MISSING`、`OCR_REQUIRED`、`TABLE_LAYOUT_MISSING`。进入补证队列 |
| `REVIEW` | 实际标题待恢复、权限未核、主题有冲突、可能有办事价值但证据类型不足 | `GENERIC_TITLE`、`SCOPE_UNCERTAIN`、`INSUFFICIENT_EVIDENCE`。进入预算内复核 |
| `CANDIDATE` | 明确匹配一个实际问题，满足文档类型的最低证据要求，当前工作区可访问 | `ACTIONABLE_GUIDE`、`POLICY_EVIDENCE`、`SERVICE_CONTACT`。参与候选去重与预算排序 |

权限不明时锁定正文导出及模型调用，直到复核通过。仅命中长数字的公示作为候选信号，人工核对其是否为个人编号。短文可凭具体事实入选。`THEME_NOT_MATCHED` 表示当前规则没有识别出用途。该类页独立抽样，以发现规则覆盖不到的业务和站点。

### 最低证据

| 类型 | 最低条件 |
| --- | --- |
| 办事流程 | 有明确事项、受众，且能定位至少两个不同的要素，例如办理材料和步骤，或资格和地点 |
| 政策制度 | 有明确主题和至少一处可定位条款或适用范围。用作现行问答时核验效力 |
| 一次性办事通知 | 有适用对象、业务动作，且可定位一个可执行条件，例如期限、材料或入口。更正页明确变更项目和关联 |
| 服务信息 | 有明确部门或服务对象，且能定位对应电话、地址、时间或有效入口 |

### 去重、复核与预算

- 先用规范化正文与证据哈希对候选做精确聚合。群组需匹配可见范围、业务周期、适用对象、办理条件、截止日期、链接和引用附件。证据缺失的字段不能证明等价。取有正式来源、证据齐全、可定位原件的版本为代表，同等条件以 `document_id` 决定。
- 近重复只提交候选对复核。招生年度、校区、办理对象、收费和附件版本不同的页面分别保留。转载和更正各自记录关系。
- 边界复核只回答「该页能支持哪个真实问题」和「原文证据在哪里」。必须返回明确的主题、原文定位及允许范围。有授权时可以替换为轻量分类步骤，模型最多收到已获准的证据片段。规则模式可完成全部首轮筛选。
- 对通过资格的代表页打分。主题与典型问题匹配记 30 分，明确条款、材料、步骤或入口记 20 分，主责来源记 15 分，可复用的办事内容记 15 分，有额外适用对象与时间条件记 10 分。每项只加一次。按主题轮转，组内按分数降序及 `document_id` 升序挑选。跨主题文档用配置顺序确定主主题。页面或证据字符预算不能容纳时标记 `BUDGET_DEFERRED`，可继续选择适合剩余额度的页面。超额页面保留候选状态。

首轮配置示例。160 页和 20 万证据字符是控制成本的起步值，可由使用方调节。

~~~json
{
  "schema_version": 1,
  "policy_version": "ccnu-student-services-v1",
  "as_of": "2026-11-24",
  "themes": ["academic_affairs", "student_aid", "campus_services", "admissions"],
  "budgets": {
    "label_pages": 160,
    "label_evidence_chars": 200000,
    "review_pages": 120,
    "model_calls": 0
  },
  "sampling_seed": 20261124,
  "duplicate_mode": "exact_only",
  "external_inference": false
}
~~~

### 单页结果示例

下例为契约夹具，定位与版本号为示例值。档案馆一页含两种适用情形，标注器可按证据位置生成对应的问答。

~~~json
{
  "document_id": "doc-archives-degree-verification",
  "document_version_id": "doc-archives-degree-verification-v1",
  "snapshot_id": "pilot-01",
  "policy_version": "ccnu-student-services-v1",
  "extractor_version": "dom-v1",
  "as_of": "2026-11-24",
  "url": "https://archives.ccnu.edu.cn/info/1071/1974.htm",
  "decision": "CANDIDATE",
  "reason_codes": ["ACTIONABLE_GUIDE"],
  "theme_ids": ["campus_services"],
  "visibility": "public",
  "evidence_refs": [
    {"kind": "materials", "locator": {"table": 1, "row": 5}, "applies_to": "本人办理"},
    {"kind": "materials", "locator": {"table": 1, "row": 6}, "applies_to": "委托代办"}
  ],
  "group_id": null,
  "representative_id": null,
  "score": 80,
  "selected": true,
  "review_status": "not_required"
}
~~~

## 4. 版本、回放及故障恢复

- **固定输入。** `manifest.json` 记录快照文件、配置、提取器与依赖版本、抽样种子、人工复核、模型缓存和产物的哈希。输入摘要按字段排序。决策按 `document_id` 序列化，运行时刻与输出绝对路径置于外层清单。业务判断从配置读取 `as_of`。
- **原样回放。** 使用同一快照、规则、提取器、基准日和复核输入。相同输入要得到相同逐页决策摘要。启用模型时保存精确输入、模型和提示版本、响应及校验结果。原样回放只读取固定响应。缺少依赖、缓存或文件哈希不符时停止并报告原因。
- **规则对比。** 在同一快照下执行新规则。输出逐状态迁移、入选退出 URL、原因变化、正文证据预算变化，以及固定测试集的查准和找回差异。新增主题的效果也通过相同流程对比。
- **人工复核。** 独立记录 `document_version_id`、主题、结论、证据定位、理由与核查人。仅在文档版本、目标主题和适用范围一致时自动复用复核结果。复核文件以哈希进入快照运行清单。
- **幂等和限额。** 一轮结果先写独立临时目录，对记录数、唯一键、证据位置、预算及哈希校验后再原子发布。留失败日志，重跑以相同输入摘要复用已确认产物。标注包使用稳定的包标识；同一文档版本与标注任务重复提交时去重。

## 5. 扩展方式

| 要扩什么 | 实施方式 |
| --- | --- |
| 同 CMS 的新站 | 注册来源、权限、主责部门和已有模板规则，增加真实正例与模板反例 |
| 不同 HTML 模板或新文件格式 | 新增特征提取器，统一输出证据类型和定位契约。与旧快照回放对照 |
| 新业务主题 | 添加主题、典型问题和最低证据。复用已存原件与特征，重跑范围与排序 |
| 新筛选信号或第二阶段分类器 | 增加稳定规则 ID，版本化评分及门槛。用旧、新运行对比后启用 |
| 新标注平台 | 实现包导出与结果回填。复用文档版本、证据位置、权限与包标识 |

现有特征字段以可选方式扩展。改变字段含义或决定顺序时升级契约或策略版本，并保留旧版本供回放。

## 6. 实施任务、命令和验收

### 实施任务

| 任务 | 目标文件 | 完成条件 |
| --- | --- | --- |
| 1. 快照和数据契约 | `tools/ccnu_screening/snapshot.py`、`tools/ccnu_screening/contracts.py` | 活跃写入条件下可生成一致副本，输入计数与文件哈希可校验 |
| 2. 网页证据提取 | `tools/ccnu_screening/features.py` | 可定位标题、表格、正文链接、附件状态，站点模板可独立配置 |
| 3. 路由、去重与排序 | `tools/ccnu_screening/policy.py`、`tools/ccnu_screening/duplicates.py`、`configs/ccnu-screening/student-services-v1.json` | 状态及理由完整，精确合并有代表，关键字段冲突保留独立记录 |
| 4. 执行和包交付 | `tools/ccnu_screening/run.py`、`tools/ccnu_screening_cli.py` | 可生成、复核、对比和导出，重复运行无重发，包内证据可回溯 |
| 5. 验收与校准 | `tests/test_ccnu_screening.py`、`reports/ccnu-screening-evaluation.md` | 通过固定样例与回放验证，报告查准、查漏、权限和成本 |

实施分成五个可单独验收的任务。每个任务先写对应夹具、实现最小功能、运行相关测试。处理逻辑按责任拆文件，代码留清楚的中文注释。

下列为实施后的命令接口。退出码 0 代表成功，2 代表参数、输入校验或回放依赖失败，3 代表运行失败。

~~~powershell
py -3 -X utf8 tools/ccnu_screening_cli.py snapshot --db data/ccnu_web_pilot/pilot.sqlite3 --out data/ccnu_screening/snapshots/pilot-01
py -3 -X utf8 tools/ccnu_screening_cli.py run --snapshot data/ccnu_screening/snapshots/pilot-01 --policy configs/ccnu-screening/student-services-v1.json --out data/ccnu_screening/runs/baseline
py -3 -X utf8 tools/ccnu_screening_cli.py run --replay data/ccnu_screening/runs/baseline/manifest.json --out data/ccnu_screening/runs/replay
py -3 -X utf8 tools/ccnu_screening_cli.py compare --baseline data/ccnu_screening/runs/baseline --candidate data/ccnu_screening/runs/replay
py -3 -X utf8 tools/ccnu_screening_cli.py package --run data/ccnu_screening/runs/baseline --out data/ccnu_screening/labeling/pilot-01
py -3 -X utf8 -m unittest discover -s tests -p "test_ccnu_screening.py"
~~~

同版本回放预期状态迁移为 0，逐页决策摘要一致。边界样例以状态码、理由码和定位共同验收，任务中的错误输入以退出码和日志验收。

当前仓库可直接验证已有试跑清单。预期为 83,207 条，总表的「首批候选」为 1,128 条。

~~~powershell
$trial = Import-Csv -LiteralPath 'reports/ccnu-web-labeling-triage-2026-11-24.csv'
$trial | Group-Object 筛选结果 | Select-Object Name, Count
$trial | Where-Object 筛选结果 -eq '首批候选' | Measure-Object
~~~

### 固定验收案例

| 案例 | 预期 |
| --- | --- |
| 学历学位核实办理流程 | 可入候选；本人办理和委托代办材料各自定位到对应表格行 |
| 招标制度纯外链、就业站确认模板空页 | `SOURCE_ONLY`；保留来源和原链接 |
| 后勤服务指南正文在待 OCR 的内嵌 PDF | `NEEDS_EVIDENCE`，生成待处理依赖 |
| 报名系统地址只存在于 HTML | 能恢复锚点和目标；往届简章按已确认的周期暂缓 |
| 实践课缴费延期通知 | 识别延期的新时点，并与原通知保持两条可追溯记录 |
| 名单、个体决定、权限变化 | 进入专用核查，通用标注包对这些记录不暴露正文 |
| 办公时间或联系方式短页 | 有明确部门和服务事实即可入候选 |
| 截止、金额、校区或办理对象不同的同名页 | 分别保留，禁止精确合并 |

实际样本取自[网页扩展审计](../../../reports/ccnu-knowledge-data-quality-2026-11-24.md)，另用脱敏夹具复现权限和边界状态。

### 首轮放行指标

| 指标 | 建议门槛和测法 |
| --- | --- |
| 数据完整 | 快照中的每个网页恰有一条决策，漏页与重复均为 0，所有路由有理由码 |
| 候选查准 | 按主题、来源和页面类型抽 100 页，以有实际问题、原文可定位、权限和时效适切为通过标准。建议至少 90 页通过 |
| 查漏 | 从暂缓、仅作来源及待复核按主题、页面形态和正文长度抽样，并预先标注独立正反例集。固定重点正例至少 95% 进入候选或待复核。遗漏高频事项时补规则及反例后重跑 |
| 权限与证据 | 测试包中越权记录为 0，入选页的证据定位全部可还原，截止日和材料字段能回查原文 |
| 去重和回放 | 同输入决策摘要一致，中断恢复后没有重复包条目，重要字段冲突样本均保留 |
| 成本 | 页面、证据字符和调用预算均达标。报表给出每万页运行耗时、每个通过样本的复核消耗与预算外候选 |

固定样本上的命中率用于回归测试。全库漏筛率通过代表性抽样估计，并随样本数和分层结果一起报告。通过首轮验收后，将 `labeling_candidates.csv` 交给打标环节，余下页面按主题留待回放。
