# 华中师范大学知识库应用

接手项目请先读[当前交接文档](docs/HANDOFF.md)，其中包含重构后的数据流、公众号免费档实测和待验证事项。

官网与公众号是两个独立的采集渠道，分别运行 `web` 和 `wechat` 任务。两者实现同一套 `Channel.pull` 接口，统一写入 MySQL 的 `channel_articles` 表。`channel` 标识渠道，`publisher` 表示实际发文单位或账号。

首次安装执行 `uv sync --locked --all-extras`。将[空密钥模板](configs/config.yaml.example)复制为 `configs/config.yaml`，已有配置直接沿用。在 `application.database` 填写不带密码的地址，在 `secrets.MYSQL_PASSWORD` 填写应用账号密码。先准备空库和账号，详见[本地 MySQL 与运行手册](docs/应用架构与运行.md)。

```powershell
uv run --no-sync python -m ccnu_app config
uv run --no-sync python -m ccnu_app init
uv run --no-sync python -m ccnu_app status
uv run --no-sync python -m ccnu_app worker
```

`config` 只校验配置。`init` 初始化 MySQL 表。`worker` 默认每小时调度一次官网、每 7 天调度一次公众号，首次登记后等待一个周期。官网任务会联网。公众号清单非空且已配置 DataXAPI 密钥时，定时和手动采集都会发出可能计费的列表请求。可在第二个终端执行 `python -m ccnu_app stop`，当前任务结束后退出。

| 操作 | 入口 |
| --- | --- |
| 单独拉取官网 | `python -m ccnu_app run web` |
| 单独拉取公众号 | `python -m ccnu_app run wechat` |
| 查看各渠道接收、文档和切块数量 | `python -m ccnu_app status` |
| 手动处理待更新文章 | `python -m ccnu_app run publish` |
| 核对各渠道文档与切块 | `python -m ccnu_app run verify` |
| 从当前知识库生成评测题集 | `python -m ccnu_app run benchmark` |

常驻进程已启动时，用 `submit` 替代 `run` 提交任务。模板开启 `pipeline.auto_publish`，采集任务完成后按渠道处理新增或变化的文章。模型加工可能计费。关闭该项可只接收原文，稍后再手动加工。

### 维护采集来源

直接编辑 `configs/config.yaml` 的 `sources`，每行一个入口。旧配置升级时移除顶层 `registry` 字段，保留 `sources` 和其他运行配置。官网填 `url`，公众号填 `original_id`，已有 `biz_id` 时可填入用于核验链接归属，两者都可用 `name` 或 `owner` 标明来源。名称与机构不同时可同时填写。

```yaml
sources:
  web:
    - {owner: 本科生院, url: 'https://jwc.ccnu.edu.cn/'}
  wechat:
    - {name: 示例公众号, original_id: gh_example, owner: 示例学院}
```

移除一行即可取消该入口。某渠道没有来源时填 `[]`，历史文章保留。运行 `python -m ccnu_app config` 核对数量，常驻服务重启后读取新清单。模板的公众号列表为空，请把示例编号换成实际的原始 ID。

公众号按原始 ID 直接请求 DataXAPI 文章列表。默认只查文章，其他栏目可通过 `pipeline.wechat_tabs` 选择。列表用于发现链接，正文单独读取微信公开原文页。使用说明和费用范围见[运行手册](docs/应用架构与运行.md#两条采集任务如何共用接收表)。

模拟官网、公众号和模型的测试使用独立的本机 MySQL 空库。请先按[回归测试说明](docs/应用架构与运行.md#回归测试)配置连接，未提供测试库时集成测试会跳过。

## 一、增量更新流程

```text
官网定时任务 ── MySQL 网页、队列和附件 ──┐
                                         ├─ channel_articles 按渠道和文章编号去重
公众号定时任务 ── 账号游标和详情复查 ────┘          │
                                            只读取 pending=1
                                                   │
                              清洗、分池、切块、语义加工、验收
                                                   │
                         同一事务中更新 documents、替换相关 chunks、清除待处理标记
```

- 每篇文章只保留当前正文。采集时间变化时只推进进度，内容未变的文章不会重复加工。附件变更会让所属通知重新进入处理队列。
- 以 `(channel, doc_id)` 关联文档和切块。按内容摘要复用 MySQL 中的 `processing_cache`。批次失败会回滚，已提交的文章继续可读。
- 常驻服务和 `run publish` 直接写入 MySQL，批次结束即清理临时工作目录。`run build` 还会先从同库的官网原文表补读数据。手工离线导出可用下方的 `admin pipeline` 命令。

## 二、快速上手（uv 依赖管理 + 一键运行）

### 1. 安装依赖（统一使用 `uv` 管理 Python 虚拟环境与锁文件）
```powershell
# 安装核心运行依赖（数据层流水线、附件解析、扫描 PDF 渲染与云端 OCR）
uv sync

# 使用 python -m ccnu_app admin topics 时需安装 topics 扩展组
uv sync --extra topics
```

### 2. 在本地 YAML 中填写密钥

在 `configs/config.yaml` 的 `secrets` 区域填写凭据。密钥是本地明文，值请用引号包住。Git 已忽略此文件，请勿打包分享。团队协作时只同步 [config.yaml.example](configs/config.yaml.example)。

| 字段 | 用途 |
| --- | --- |
| `MYSQL_PASSWORD` | MySQL 应用账号密码 |
| `DATAXAPI_API_KEY` | 公众号文章列表，留空跳过。原文请求不使用该凭据 |
| `DASHSCOPE_API_KEY` | 百炼实时推理、批处理与附件 OCR |

百炼只需一份密钥和一个 `pipeline.dashscope_url`。语义加工默认使用 `m2_model` 指定的 `qwen-flash`，附件文字识别使用 `ocr_model` 指定的 `qwen-vl-ocr`。两者可按任务分别调整。

常驻任务和手动导出共用 MySQL 的 `processing_cache` 表。`admin pipeline run`、`admin m2` 和百炼批处理的准备与回填都需要连接 MySQL。更换输出目录也能复用已完成的语义加工和 OCR 结果。

`admin m2` 实时试跑可能产生费用。只生成请求分片可使用 `admin batch prepare` 或 `admin m2 --export-batch-dir`。`admin pipeline run --dry-run` 只预览计划，无需数据库连接。

非空的同名终端环境变量优先。入库、查询和校验需要 MySQL 账号密码，无需百炼密钥。修改配置后请重启 `worker`。

### 3. 一键全流程自动化运行
> 提示：使用 `uv run` 会自动激活受 `pyproject.toml` 与 `uv.lock` 锁定的项目 `.venv`（含 `pymupdf` 等全部依赖），无需手动激活虚拟环境。

```powershell
# 检查模型、切块和密钥配置状态，不写入数据
uv run python -X utf8 -m ccnu_app admin pipeline run --dry-run

# 从官网原文表补读数据，处理两个渠道的待更新文章。
uv run python -X utf8 -u -m ccnu_app run build

# 手工从官网原文表构建、验收并导出文件，任务目录命名为 example
uv run python -X utf8 -u -m ccnu_app admin pipeline run --run-id example

# 等待当前原库的采集锁释放后再开始构建
uv run python -X utf8 -u -m ccnu_app admin pipeline run --wait-for-crawl

# 单次执行官网采集与离线文件构建。
uv run python -X utf8 -u -m ccnu_app admin pipeline run --run-crawl

# 从任务目录继续未完成的导出
uv run python -X utf8 -u -m ccnu_app admin pipeline run --resume outputs\exports\example
```

### 4. 状态查看、独立校验与队友离线打分
```powershell
# 查看数据库类型、离线导出根目录和采集锁状态
uv run python -X utf8 -m ccnu_app admin pipeline status

# 校验任意交付包的 SHA-256、计数、切块上限与覆盖率
uv run python -X utf8 -m ccnu_app admin pipeline verify --delivery outputs\exports\example\05_delivery

# 离线重建题集时，指定交付目录外的输出位置，保留原包校验值
uv run python -X utf8 -m ccnu_app admin pipeline eval-build --delivery <delivery> --out-dir outputs\eval_fixed\<run-id> --count 60 --seed 20261126

# 召回结果每行包含 case_id、retrieved_doc_ids，附件题另填 parent_doc_id，盲区题填 disclosed_gap
# 缺答不会计为隔离通过。版本题要求最新文档排在前三且高于旧版
uv run python -X utf8 -m ccnu_app admin pipeline eval-score --benchmark outputs\eval_fixed\<run-id>\golden_benchmark.jsonl --predictions preds.jsonl -k 5
```

---

## 三、可选离线导出目录结构（移交存储/检索层队友）

应用直接读写 MySQL。手工导出的文件位于 `pipeline.export_root` 下，默认为 `outputs/exports/<任务名>/05_delivery/`。任务目录中的 `pipeline_state.json` 会在验收通过后记录 `stages.m3.delivery_dir`。

| 文件 | 说明 |
| :--- | :--- |
| `documents.jsonl.gz` | 全量统一文档（网页 + 可读附件同构，含 M2 规范标题、简介、受众、主题词、关键事实与双向关联） |
| `chunks.jsonl.gz` | 上下文语义切块（`embed_text` 自动注入来源/类型/日期/标题/章节/主题词，直接入 ES 与向量库） |
| `kb_catalog/kb_manifest.json` | 知识库总览、四池规模、M2 覆盖与 Agent 推荐工具路由 |
| `kb_catalog/sources_catalog.json` | 全校各官网站点权威分级（T1/T2/T3）与职能画像 |
| `kb_catalog/coverage_gaps.json` | 验证码/403/收录偏少站点盲区清单（供 Agent 诚实拒答） |
| `kb_catalog/topics_catalog.json` | 全校高频 Top 120 主题词与目标受众分布 |
| `eval/golden_benchmark.jsonl` | 按真实候选和覆盖盲区抽题，目标 60 题，缺额记录在 benchmark_summary.json |
| `DATA_LAYER_HANDOFF.md` | 下游存储/检索与 Agent 4 工具对接契约手册 |
| `pipeline_audit_report.md` | 当次导出的质量审计与费用报告 |
| `checksums.sha256` | 文档、切块、目录与评测题集的 SHA-256 校验清单 |

---

## 四、代码结构与回归测试

日常排查可按下表找到入口。每一行从左往右是建议的阅读顺序。

| 想看什么 | 从哪里读起 |
| --- | --- |
| 应用如何启动、定时执行和重试 | [命令入口](ccnu_app/cli.py) → [应用组装](ccnu_app/app.py) → [常驻执行器](ccnu_app/core/runtime.py) |
| 官网如何采集 | [定时与初采入口](ccnu_app/collectors/website/service.py) → [链接规则](ccnu_app/collectors/website/links.py) → [队列与并发请求](ccnu_app/collectors/website/bfs.py) |
| 公众号如何采集 | [账号同步与正文去重](ccnu_app/collectors/wechat.py) → [DataXAPI 分页校验](ccnu_app/collectors/datax.py) |
| 两个渠道如何共用 MySQL | [文章与渠道接口](ccnu_app/models.py) → [统一接收](ccnu_app/services/knowledge.py) → [增量写入](ccnu_app/storage/repository.py) → [表结构](ccnu_app/storage/database.py) |
| 文章如何清洗、切块、调用模型 | [加工流程](ccnu_app/services/pipeline.py) → [切块](ccnu_app/processing/chunker.py) → [百炼实时与批量请求](ccnu_app/processing/bailian.py) |

- 使用 `python -m ccnu_app admin --help` 查看专项命令，参数和使用场景见[运行手册](docs/应用架构与运行.md)。

完整回归测试需要 Node.js 和主题聚类扩展。在新环境执行 `npm ci --prefix ccnu_app/collectors/website` 安装浏览器辅助程序依赖。

```powershell
uv run --extra topics python -X utf8 -m unittest discover -s tests
```

只运行核心数据层测试

```powershell
uv run python -X utf8 -m unittest tests/test_ccnu_kb_pipeline.py tests/test_ccnu_kb_rescue.py tests/test_ccnu_kb_m2.py tests/test_ccnu_kb_m1.py tests/test_ccnu_quality_filter.py -v
```
