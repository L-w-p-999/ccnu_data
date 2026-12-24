# 华师官网采集试点实施计划

**目标** 采集三个已核验的官网栏目，建立可离线搜索的网页样本和附件清单。

**技术方案** 使用 Python 标准库和 SQLite FTS5。采集器每站跟进两页栏目，12 篇正文为上限。请求单线程，间隔至少 2 秒，每站至多 16 次请求（含 robots.txt）。正文页和历史列表页交替取样。遇访问控制时暂停该主机，暂停随数据库保留。

- [x] 验证 robots 禁止、403/429/验证码判型和停站、正文和附件解析、深页、续跑及全文命中。
- [x] 完成访问保护、站群正文解析和三站栏目调度。
- [x] 保存请求、持久队列、原 HTML、正文和附件关系。
- [x] 加入官网种子深度优先遍历、精确主机白名单和隔离的无头浏览器渲染。
- [x] 验证公开内嵌 PDF 响应并提取全文，保留父通知。

本地命令

```powershell
uv run --no-sync python -B -m ccnu_app admin web dfs
uv run --no-sync python -B -m ccnu_app admin web dfs --seed https://www.ccnu.edu.cn/ --browser
uv run --no-sync python -B -m ccnu_app admin web search '在校期间不安排学校宿舍'
```

也可反复使用 `--seed` 指定多个已经列入官网台账的主机。DFS 默认最多三层，每次至多 10 次请求，每主机至多 6 次。持续采用相同种子和模式即可按队列续跑。浏览器模式需要 Node.js、Playwright 和 Edge，页面依赖站外或同站外部脚本时，离线渲染覆盖有限。

在其他开发机上，进入 `ccnu_app/collectors/website` 后运行 `npm ci --ignore-scripts` 安装浏览器模式的依赖。PDF 提取依赖 `pypdf`。

已获准取得的本地 PDF 可用 `import-pdf 父通知链接 --file 本地文件` 导入。同一父通知内的普通附件按清单文件名匹配。
