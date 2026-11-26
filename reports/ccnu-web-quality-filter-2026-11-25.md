# 华师知识库初期网页数据质量筛选报告

本筛选在进入打标和问答索引之前执行，只做**数据质量闸门**：过滤无法作为独立原始正文页的低质壳页、跳转页、附件占位壳、纯图集/媒体壳、栏目/题录索引页与去噪后纯重复副本；对实质有效但存在可修复瑕疵的网页予以保留并打标，避免误杀短通知、联系方式与待恢复标题/日期的正常页面。

## 一、总体分流结果

| 类别 | 判定结果 | 页数 | 占比 | 说明 |
| --- | --- | ---: | ---: | --- |
| 保留 | 保留-可直接用 | 69,842 | 83.94% | 正文有效且无明显模板污染或元数据阻塞缺陷 |
| 保留 | 保留-需清洗修复 | 10,021 | 12.04% | 实质正文有效，含可自动清洗/修复的模板噪声、标题或日期瑕疵 |
| 保留（隔离） | 保留-名单公示待隔离 | 2,367 | 2.84% | 有效网页，但属个人名单/成绩/拟录取等公示，建议与通用问答池隔离 |
| 过滤 | 过滤-附件承载壳 | 402 | 0.48% | 网页本身无独立正文，实质内容全在附件或内嵌 PDF |
| 过滤 | 过滤-纯重复副本 | 182 | 0.22% | 清洗模板噪声后与代表页正文完全一致的重复副本 |
| 过滤 | 过滤-栏目或题录索引 | 178 | 0.21% | 误入正文库的栏目列表、外部论文纯题录卡或软件下载壳 |
| 过滤 | 过滤-无效空壳 | 76 | 0.09% | 演示平台空壳、验证码拦截、测试灌水、空教师主页或仅复读标题 |
| 过滤 | 过滤-纯链接跳转 | 113 | 0.14% | 正文仅为跳转网址或外链导语，保留作来源线索 |
| 过滤 | 过滤-纯图集或媒体壳 | 26 | 0.03% | 纯图集/摄影署名/视频壳页，无独立纯文本正文 |

- **总网页数**：83,207 篇
- **过滤剔除（不能作为独立文本原页）**：**977 篇**（1.17%）
- **保留有效原页（含名单公示）**：**82,230 篇**（98.83%）
- **通用有效原页（剔除低质并隔离名单公示）**：**79,863 篇**（95.98%）

## 二、过滤原因明细

| 理由码 | 中文说明 | 页数 |
| --- | --- | ---: |
| `ATTACHMENT_WRAPPER_ONLY` | 附件承载壳（有附件记录） | 356 |
| `EXACT_DUPLICATE_AFTER_CLEANING` | 去模板噪声后完全重复副本 | 182 |
| `BIB_CITATION_CARD` | 外部论文纯题录卡 | 172 |
| `URL_POINTER_STUB` | 正文仅为外链跳转导语 | 65 |
| `TITLE_ECHO_ONLY` | 正文仅复读标题 | 51 |
| `URL_ONLY` | 正文仅为网址 | 48 |
| `PDF_VIEWER_FALLBACK_ONLY` | 仅含 PDF 阅读器回退提示 | 22 |
| `IMAGE_OR_VIDEO_ONLY_SHELL` | 纯图片/媒体壳页 | 15 |
| `ATTACHMENT_STUB_TEXT_ONLY` | 附件占位提示（无独立正文） | 13 |
| `PHOTO_CREDIT_OR_GALLERY_ONLY` | 仅摄影/编辑署名图集页 | 11 |
| `ATTACHMENT_LINK_ONLY` | 正文仅为附件下载地址 | 11 |
| `TEST_OR_SPAM_REPEAT` | 测试占位或重复灌水页 | 10 |
| `DEMO_PLATFORM_SHELL` | 演示平台空壳页 | 9 |
| `COLUMN_INDEX_LIST` | 栏目列表/索引页误入 | 5 |
| `EMPTY_FACULTY_PROFILE` | 空教师主页模板 | 4 |
| `CAPTCHA_OR_AUTH_SHELL` | 验证码/访问拦截壳页 | 2 |
| `SOFTWARE_TOOL_STUB` | 通用软件下载壳页 | 1 |

## 三、保留网页的质量修复标记（可重叠）

以下网页已保留为有效原页，后续清洗管线按标记逐项修复即可：

| 标记码 | 问题说明 | 涉及保留页数 |
| --- | --- | ---: |
| `REFERS_TO_ATTACHMENT` | 正文有实质内容但同时依赖附件补充 | 4,446 |
| `BOILERPLATE_IN_BODY` | 正文混入上下篇/发布时间/下载次等模板噪声 | 2,903 |
| `DATE_MISSING_OR_SUSPECT` | 发布日期缺失、超界或疑似推荐区错日 | 2,864 |
| `INDIVIDUAL_PUBLICITY` | 疑似个人名单/成绩/拟录取/处分公示 | 2,367 |
| `GENERIC_OR_BAD_TITLE` | 标题复用站名或末尾带异常连字符 | 1,115 |
| `CHAR_OR_HTML_RESIDUE` | 含零宽字符、HTML实体/MSO标签、乱码或加密hex邮箱 | 427 |
| `SHORT_BODY_REVIEW` | 清洗后有效正文不足60字（建议抽检） | 253 |
| `PAGINATED_PART` | 分页拆篇网页（*_1.htm 等） | 93 |

## 四、被过滤页面最多的站点（前 15）

| 主机 | 被过滤页数 |
| --- | ---: |
| `ling.ccnu.edu.cn` | 217 |
| `houqin.ccnu.edu.cn` | 94 |
| `chem.ccnu.edu.cn` | 66 |
| `sim.ccnu.edu.cn` | 59 |
| `qlpl.ccnu.edu.cn` | 51 |
| `dge.ccnu.edu.cn` | 45 |
| `ty.ccnu.edu.cn` | 31 |
| `sfl.ccnu.edu.cn` | 30 |
| `kjc.ccnu.edu.cn` | 27 |
| `szdwyj.ccnu.edu.cn` | 23 |
| `jjh.ccnu.edu.cn` | 19 |
| `jc.ccnu.edu.cn` | 17 |
| `marx.ccnu.edu.cn` | 15 |
| `zb.ccnu.edu.cn` | 15 |
| `ec-vlab.ccnu.edu.cn` | 13 |

## 五、各类过滤结果抽样核对

按固定随机种子从每种过滤理由中抽取代表样例，便于快速复核是否存在误杀：

### `ATTACHMENT_LINK_ONLY` — 正文仅为附件下载地址（共 11 篇）

- [重点实验室2012-2015年度论文成果汇总-心理与行为教育部重点实验室](<https://cpsy.ccnu.edu.cn/info/1097/1574.htm>)（青少年网络心理与行为教育部重点实验室 · 清洗后 66 字 · 附件 1（可读 1 / 缺件 0））— 正文仅为附件下载地址，无独立网页正文
- [华中师范大学教育发展基金会](<https://jjh.ccnu.edu.cn/article/2254>)（教育发展基金会 · 清洗后 81 字 · 附件 1（可读 0 / 缺件 1））— 正文仅为附件下载地址，无独立网页正文
- [华中师范大学教育发展基金会](<https://jjh.ccnu.edu.cn/article/2255>)（教育发展基金会 · 清洗后 81 字 · 附件 1（可读 0 / 缺件 1））— 正文仅为附件下载地址，无独立网页正文
- [重点实验室2011-2015年度著作出版情况-心理与行为教育部重点实验室](<https://cpsy.ccnu.edu.cn/info/1097/1576.htm>)（青少年网络心理与行为教育部重点实验室 · 清洗后 66 字 · 附件 1（可读 1 / 缺件 0））— 正文仅为附件下载地址，无独立网页正文

### `ATTACHMENT_STUB_TEXT_ONLY` — 附件占位提示（无独立正文）（共 13 篇）

- [华中师范大学系统用户操作手册-分散采购](<https://zb.ccnu.edu.cn/portal/documentView.do?method=view&id=4067901>)（招标管理办公室 · 清洗后 36 字）— 正文仅为附件名或“详见附件”占位提示，无独立正文
- [各单位政府采购负责人及联系人表格](<https://zb.ccnu.edu.cn/portal/documentView.do?method=view&id=3950704>)（招标管理办公室 · 清洗后 30 字）— 正文仅为附件名或“详见附件”占位提示，无独立正文
- [政府采购供应商质疑函范本](<https://zb.ccnu.edu.cn/portal/documentView.do?method=view&id=3927831>)（招标管理办公室 · 清洗后 26 字）— 正文仅为附件名或“详见附件”占位提示，无独立正文
- [文科综合国家级实验教学示范中心（华中师范大学）面向全校师生开放实验室清单-文科综合国家级实验教学示范中心（华中师范大学）](<https://etca.ccnu.edu.cn/info/1003/1454.htm>)（国家级文科综合教学实验示范中心 · 清洗后 40 字）— 正文仅为附件名或“详见附件”占位提示，无独立正文

### `ATTACHMENT_WRAPPER_ONLY` — 附件承载壳（有附件记录）（共 356 篇）

- [心理学院2019年博士研究生招生各专业成绩](<https://psych.ccnu.edu.cn/info/1059/3741.htm>)（心理学院 · 清洗后 46 字 · 附件 2（可读 1 / 缺件 1））— 附件承载壳（无独立正文），关联 2 份附件（可读 1 / 缺原件 1 / 待OCR 0）
- [青少年网络心理与行为教育部重点实验室开放课题申请书（2018-2019）-心理与行为教育部重点实验室](<https://cpsy.ccnu.edu.cn/info/1117/2169.htm>)（青少年网络心理与行为教育部重点实验室 · 清洗后 40 字 · 附件 1（可读 0 / 缺件 1））— 附件承载壳（无独立正文），关联 1 份附件（可读 0 / 缺原件 1 / 待OCR 0）
- [社会学院2026年硕士研究生招生社会工作（非全日制）调剂复试名单](<https://shxy.ccnu.edu.cn/info/1207/21685.htm>)（社会学院 · 清洗后 83 字 · 附件 1（可读 0 / 缺件 1））— 附件承载壳（无独立正文），关联 1 份附件（可读 0 / 缺原件 1 / 待OCR 0）
- [国家文化产业研究中心2021年博士研究生综合考核分数-国家文化产业研究中心](<https://nrcci.ccnu.edu.cn/info/1029/5131.htm>)（国家文化产业研究中心 · 清洗后 67 字 · 附件 1（可读 0 / 缺件 1））— 附件承载壳（无独立正文），关联 1 份附件（可读 0 / 缺原件 1 / 待OCR 0）

### `BIB_CITATION_CARD` — 外部论文纯题录卡（共 172 篇）

- [文化软实力传播过程中的输出性与渗透性研究——以孔子学院为例](<https://ling.ccnu.edu.cn/info/1059/1136.htm>)（语言与语言教育研究中心 · 清洗后 65 字）— 纯外部论文书目题录卡（仅篇名/作者/来源，无摘要与正文）
- [副词“倒”及相关副词的语义功能和历时演变](<https://ling.ccnu.edu.cn/info/1054/2027.htm>)（语言与语言教育研究中心 · 清洗后 46 字）— 纯外部论文书目题录卡（仅篇名/作者/来源，无摘要与正文）
- [基于认知神经科学的儿童二语习得关键期研究](<https://ling.ccnu.edu.cn/info/1059/1139.htm>)（语言与语言教育研究中心 · 清洗后 46 字）— 纯外部论文书目题录卡（仅篇名/作者/来源，无摘要与正文）
- [广西非物质文化遗产保护与各民族语言保护](<https://ling.ccnu.edu.cn/info/1056/2150.htm>)（语言与语言教育研究中心 · 清洗后 46 字）— 纯外部论文书目题录卡（仅篇名/作者/来源，无摘要与正文）

### `CAPTCHA_OR_AUTH_SHELL` — 验证码/访问拦截壳页（共 2 篇）

- [华中师范大学科研仪器设备采购项目认定表](<https://zb.ccnu.edu.cn/portal/documentView.do?method=view&id=3907126>)（招标管理办公室 · 清洗后 18 字）— 下载验证码或访问拦截壳页
- [新版采购管理系统用户单位操作-操作视频](<https://zb.ccnu.edu.cn/portal/documentView.do?method=view&id=4059362>)（招标管理办公室 · 清洗后 18 字）— 下载验证码或访问拦截壳页

### `COLUMN_INDEX_LIST` — 栏目列表/索引页误入（共 5 篇）

- [华中师范大学](<https://vlab.ccnu.edu.cn/yhxz/>)（校虚拟仿真实验室 · 清洗后 87 字）— 栏目列表/索引页误入正文库，非单篇原始文档
- [华中师范大学](<https://vlab.ccnu.edu.cn/hpzy/>)（校虚拟仿真实验室 · 清洗后 312 字）— 栏目列表/索引页误入正文库，非单篇原始文档
- [华中师范大学](<https://vlab.ccnu.edu.cn/rmzy/>)（校虚拟仿真实验室 · 清洗后 81 字）— 栏目列表/索引页误入正文库，非单篇原始文档
- [华中师范大学](<https://vlab.ccnu.edu.cn/xwdt/>)（校虚拟仿真实验室 · 清洗后 431 字）— 栏目列表/索引页误入正文库，非单篇原始文档

### `DEMO_PLATFORM_SHELL` — 演示平台空壳页（共 9 篇）

- [2026年安徽省硕士研究生招生考试(初试)公告](<https://career.ccnu.edu.cn/news/view/aid/717436/tag/tzgg>)（就业数智一体化服务平台 · 清洗后 0 字）— 演示平台空壳页，去控件后无正文
- [考研需要关注些什么](<https://career.ccnu.edu.cn/news/view/aid/717437/tag/tzgg>)（就业数智一体化服务平台 · 清洗后 0 字）— 演示平台空壳页，去控件后无正文
- [2025年“才聚荆楚·共建支点，职引未来·就在金秋”全省高校毕业生秋招系列服务活动华中师范大学专场招聘会成功举办](<https://career.ccnu.edu.cn/news/view/aid/717256/tag/tzgg>)（就业数智一体化服务平台 · 清洗后 0 字）— 演示平台空壳页，去控件后无正文
- [出国留学需要注意哪些事项](<https://career.ccnu.edu.cn/news/view/aid/717438/tag/tzgg>)（就业数智一体化服务平台 · 清洗后 0 字）— 演示平台空壳页，去控件后无正文

### `EMPTY_FACULTY_PROFILE` — 空教师主页模板（共 4 篇）

- [华中师范大学教师主页 田元 Home Home](<https://faculty.ccnu.edu.cn/tianyuan1/en/index.htm>)（教师个人主页平台 · 清洗后 280 字）— 教师主页无个人简介内容（空模板或仅加密邮箱）
- [华中师范大学教师主页 王少卿 Home Home](<https://faculty.ccnu.edu.cn/wangshaoqing/en/index.htm>)（教师个人主页平台 · 清洗后 280 字）— 教师主页无个人简介内容（空模板或仅加密邮箱）
- [华中师范大学教师主页 赵亮 Home Home](<https://faculty.ccnu.edu.cn/zhaoliang/en/index.htm>)（教师个人主页平台 · 清洗后 536 字）— 教师主页无个人简介内容（空模板或仅加密邮箱）
- [华中师范大学教师主页 王建梁 Home Home](<https://faculty.ccnu.edu.cn/wangjianliang/en/index.htm>)（教师个人主页平台 · 清洗后 73 字）— 教师主页无个人简介内容（空模板或仅加密邮箱）

### `EXACT_DUPLICATE_AFTER_CLEANING` — 去模板噪声后完全重复副本（共 182 篇）

- [2021年（计算机学院）跨学院转专业考试安排](<https://cs.ccnu.edu.cn/info/1056/1272.htm>)（计算机学院 · 清洗后 359 字 · 代表页：https://cs.ccnu.edu.cn/info/1056/1271.htm）— 清洗模板噪声后与代表页正文完全重复（保留 https://cs.ccnu.edu.cn/info/1056/1271.htm）
- [全国高校思想政治工作网2025-09-25：华中师范大学后勤保障部党委：践行服务育人理念，讲好舌尖上的思政课](<https://houqin.ccnu.edu.cn/info/1150/79713.htm>)（后勤保障部 · 清洗后 1303 字 · 代表页：https://houqin.ccnu.edu.cn/info/1107/79723.htm）— 清洗模板噪声后与代表页正文完全重复（保留 https://houqin.ccnu.edu.cn/info/1107/79723.htm）
- [颜晓东、李郁、刘波新媒体艺术沙龙与讲座在逸夫国际会议中心举行](<https://art.ccnu.edu.cn/info/1082/1870.htm>)（美术学院 · 清洗后 1199 字 · 代表页：https://art.ccnu.edu.cn/info/1082/1884.htm）— 清洗模板噪声后与代表页正文完全重复（保留 https://art.ccnu.edu.cn/info/1082/1884.htm）
- [2014-36期 Catalysis - A Key Technologyfo](<https://chem.ccnu.edu.cn/info/2011/50351.htm>)（化学学院 · 清洗后 283 字 · 代表页：https://klpcb.ccnu.edu.cn/info/1099/1608.htm）— 清洗模板噪声后与代表页正文完全重复（保留 https://klpcb.ccnu.edu.cn/info/1099/1608.htm）

### `IMAGE_OR_VIDEO_ONLY_SHELL` — 纯图片/媒体壳页（共 15 篇）

- [华中师范大学学生社团联合会送来感谢信](<https://houqin.ccnu.edu.cn/info/1107/10209.htm>)（后勤保障部 · 清洗后 0 字）— 去模板控件后无正文（HTML 含 1 张图/媒体），属纯图集或视频页
- [物业防疫消杀突击队在行动（四）](<https://houqin.ccnu.edu.cn/info/1014/8217.htm>)（后勤保障部 · 清洗后 0 字）— 去模板控件后无正文（HTML 含 14 张图/媒体），属纯图集或视频页
- [物业防疫消杀突击队在行动（七）](<https://houqin.ccnu.edu.cn/info/1014/8251.htm>)（后勤保障部 · 清洗后 0 字）— 去模板控件后无正文（HTML 含 8 张图/媒体），属纯图集或视频页
- [物业防疫消杀突击队在行动（三）](<https://houqin.ccnu.edu.cn/info/1014/8215.htm>)（后勤保障部 · 清洗后 0 字）— 去模板控件后无正文（HTML 含 14 张图/媒体），属纯图集或视频页

### `PDF_VIEWER_FALLBACK_ONLY` — 仅含 PDF 阅读器回退提示（共 22 篇）

- [桂香园三楼教工施工装饰设计与施工epc项目委托造价咨询中标通知书](<https://sjc.ccnu.edu.cn/info/1035/3258.htm>)（审计处 · 清洗后 0 字）— 正文仅为在线 PDF 阅读器回退提示，实质内容在内嵌 PDF
- [老年人的自我整合与超越（谷传华）](<https://lgc.ccnu.edu.cn/info/1016/1394.htm>)（离退休工作处（科教仪器厂离退休职工管理办公室） · 清洗后 0 字）— 正文仅为在线 PDF 阅读器回退提示，实质内容在内嵌 PDF
- [华中师范大学信息管理学院 2024 年博士研究生“申请-考核” 制招生综合考核工作方案](<https://sim.ccnu.edu.cn/info/1113/14793.htm>)（信息管理学院 · 清洗后 32 字 · 附件 1（可读 1 / 缺件 0））— 正文仅为在线 PDF 阅读器回退提示，实质内容在内嵌 PDF
- [华中师范大学2023学年收费目录清单](<https://cwc.ccnu.edu.cn/info/1049/6023.htm>)（财务处 · 清洗后 0 字 · 附件 1（可读 0 / 缺件 1））— 正文仅为在线 PDF 阅读器回退提示，实质内容在内嵌 PDF

### `PHOTO_CREDIT_OR_GALLERY_ONLY` — 仅摄影/编辑署名图集页（共 11 篇）

- [科研动态｜LHCb团队在电荷宇称对称性破缺和电弱玻色子性质研究中取得新进展](<https://qlpl.ccnu.edu.cn/info/1251/1760.htm>)（夸克与轻子物理教育部重点实验室 · 清洗后 42 字）— 正文仅含摄影/美编/文字/审核等署名或极短图注，无实质正文
- [华中师范大学美术学院2026届毕业创作/设计作品展](<https://art.ccnu.edu.cn/info/1186/17297.htm>)（美术学院 · 清洗后 48 字）— 正文仅含摄影/美编/文字/审核等署名或极短图注，无实质正文
- [武汉摄影实践第四日作品](<https://jc.ccnu.edu.cn/info/1136/2732.htm>)（新闻传播学院 · 清洗后 73 字）— 正文仅含摄影/美编/文字/审核等署名或极短图注，无实质正文
- [摄影采风作品展示：动物园里有什么？](<https://jc.ccnu.edu.cn/info/1136/4037.htm>)（新闻传播学院 · 清洗后 193 字）— 正文仅含摄影/美编/文字/审核等署名或极短图注，无实质正文

### `SOFTWARE_TOOL_STUB` — 通用软件下载壳页（共 1 篇）

- [PDF阅读器AdbeRdr70](<https://archives.ccnu.edu.cn/info/1048/1634.htm>)（档案馆（校史馆） · 清洗后 101 字）— 通用阅读器/软件下载说明壳页

### `TEST_OR_SPAM_REPEAT` — 测试占位或重复灌水页（共 10 篇）

- [Learn From Teacher Li Fang's Deeds and Strive to be a Qualified-School Of Law ,Central China Normal University](<https://fxy.ccnu.edu.cn/info/1056/1005.htm>)（法学院英文站 · 清洗后 312 字）— 测试占位页或重复短语灌水页
- [无锡制售假羊肉案嫌犯否认用老鼠肉做原料](<https://ling.ccnu.edu.cn/info/1047/1862.htm>)（语言与语言教育研究中心 · 清洗后 247 字）— 测试占位页或重复短语灌水页
- [无锡制售假羊肉案嫌犯否认用老鼠肉做原料](<https://ling.ccnu.edu.cn/info/1047/1863.htm>)（语言与语言教育研究中心 · 清洗后 152 字）— 测试占位页或重复短语灌水页
- [Study the Spirit of the National Education Conference, the Removal of Evil-School Of Law ,Central China Normal University](<https://fxy.ccnu.edu.cn/info/1058/1001.htm>)（法学院英文站 · 清洗后 504 字）— 测试占位页或重复短语灌水页

### `TITLE_ECHO_ONLY` — 正文仅复读标题（共 51 篇）

- [IOPP Forum：柯志明, "The spinodal instability in baryon-rich quark matter", Room 9409, 2019.6.6](<https://qlpl.ccnu.edu.cn/info/1250/1519.htm>)（夸克与轻子物理教育部重点实验室 · 清洗后 0 字）— 正文仅重复标题，未提供额外正文信息
- [IOPP Forum：柯志明, "The coalescence model for particle production", Room 9409, 2019.6.5](<https://qlpl.ccnu.edu.cn/info/1250/1490.htm>)（夸克与轻子物理教育部重点实验室 · 清洗后 0 字）— 正文仅重复标题，未提供额外正文信息
- [IOPP Forum：Larisa Bravina, "Spatial sub-separation of strangeness from anti-strangeness in heavy-ion collisions at energies of FAIR and NICA", Room 9409, 2019.11.14](<https://qlpl.ccnu.edu.cn/info/1250/1505.htm>)（夸克与轻子物理教育部重点实验室 · 清洗后 0 字）— 正文仅重复标题，未提供额外正文信息
- [IOPP Forum：廖益, "Effective field theory approach to lepton number violating kaon decay: short-distance contribution", Room 9409, 2019.10.28](<https://qlpl.ccnu.edu.cn/info/1250/1509.htm>)（夸克与轻子物理教育部重点实验室 · 清洗后 0 字）— 正文仅重复标题，未提供额外正文信息

### `URL_ONLY` — 正文仅为网址（共 48 篇）

- [加拿大埃德蒙顿康考迪亚大学中国语言文化中心主任方欣欣教授：据沧海而观众水，江河之会归可见——缅怀恩师邢福义先生](<https://ling.ccnu.edu.cn/info/1121/6836.htm>)（语言与语言教育研究中心 · 清洗后 49 字）— 正文仅为跳转网址或简短外链导语，保留作来源线索
- [中南民族大学邵则遂教授：春风化雨滋桂子 学林精英入汗青——忆邢福义先生](<https://ling.ccnu.edu.cn/info/1121/6928.htm>)（语言与语言教育研究中心 · 清洗后 49 字）— 正文仅为跳转网址或简短外链导语，保留作来源线索
- [中国社会科学院语言研究所张振兴研究员：深切怀念我的师友邢福义教授](<https://ling.ccnu.edu.cn/info/1121/6920.htm>)（语言与语言教育研究中心 · 清洗后 49 字）— 正文仅为跳转网址或简短外链导语，保留作来源线索
- [中国驻蒙特利尔总领馆赵江平总领事在魁北克城应邀出席由拉瓦尔大学与中国华中师范大学联合举办的“中西文化交流学术研讨会”开幕式-国际合作部-港澳台事务办公室](<https://dge.ccnu.edu.cn/info/1371/18781.htm>)（国际合作部、港澳台事务办公室 · 清洗后 58 字）— 正文仅为跳转网址或简短外链导语，保留作来源线索

### `URL_POINTER_STUB` — 正文仅为外链跳转导语（共 65 篇）

- [华师大“爱之音”圆梦服务队希望小学支教活动受到多家媒体报道](<https://music.ccnu.edu.cn/info/1070/7421.htm>)（音乐学院 · 清洗后 438 字）— 正文仅为跳转网址或简短外链导语，保留作来源线索
- [武汉市人民政府关于印发武汉市进一步加快创新发展若干政策措施的通知](<https://kjc.ccnu.edu.cn/info/1041/2370.htm>)（科技处 (先进技术研究院) · 清洗后 84 字）— 正文仅为跳转网址或简短外链导语，保留作来源线索
- [华师原创歌舞作品登上央视舞台](<https://www.ccnu.edu.cn/info/1422/36537.htm>)（华中师范大学 · 清洗后 107 字）— 正文仅为跳转网址或简短外链导语，保留作来源线索
- [武汉市科技局关于征集2022年生态环境保护先进适用技术的通知](<https://kjc.ccnu.edu.cn/info/1041/2369.htm>)（科技处 (先进技术研究院) · 清洗后 74 字）— 正文仅为跳转网址或简短外链导语，保留作来源线索

