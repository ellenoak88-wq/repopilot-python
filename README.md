# RepoPilot Python

项目页可提交清单、检索、回答和使用体验反馈。维护者在独立的[中央反馈后台](docs/feedback.md)查看和处理。通过 [Jaeger 链路与 Prometheus 指标](docs/observability.md) 可定位问答、检索和反馈阶段的耗时与错误。

开源项目上手助手的独立 Python 版本。输入公开 GitHub 仓库后，检索代码和文档，让 Agent 在回答中直接给出关键代码、配置值或文档原句，并在旁边标注可点击的文件名和行号。后端使用 **FastAPI、HTTPX 和 PostgreSQL**，通过 **Redis Pub/Sub** 通知各端同步已保存的回答。前端使用原生 JavaScript。

## 功能

- Rust 按模块、trait、impl 和函数切片，保留文档注释与属性；Java 按类、接口、record、构造器和方法切片；C/C++ 按命名空间、类型、模板及函数声明或实现切片，包含常见头文件；C# 按命名空间、类型、属性和方法切片。片段引用原始行号，长函数继续在语句边界拆分。已导入的文件会在升级时重新切片，向量输入发生变化的仓库需重建向量索引。此前被过滤的源码和头文件需要重新同步仓库才能导入。
- 项目上手清单在导入、重试或重新生成时使用对话框里选中的模型。单独切换模型会保留已有清单和勾选进度。
- 项目 Wiki 随导入、问答和同步在后台维护。切换对话模型后，后台用新模型编写、复核当前项目的自动专题。同一项目的会话共享这份 Wiki。系统从当前源码取证，归纳项目用途、配置、实现、测试与指南，建立带原因的关联与反向链接。后续问答也可借助 Wiki 找到相关文件。
- 每个专题每批选取最多五段当前源码。后台先用模型编写，再单独调用一次模型按原文复核。证据相同会复用结果，发生变化的专题会重新编写。此前已收录且仍能逐字核对的其他片段可继续保留。生成与复核会使用模型额度，未配置密钥时提供本地源码导览。模型失败后两分钟再次打开项目可重试。旧手动专题仍在「项目 Wiki」中单独可读。

- 按固定 commit 导入公开 GitHub 仓库，优先 README、入口代码和贡献指南；默认最多 1,000 个文本文件、合计 50 MB，每个不超过 80 KB；数量可配置至 5,000 个，显示部分索引提示。
- 聊天默认按事实查源码。Agent 将问题拆成要证明的事实，搜索固定快照中的原文行，打开相关文件后，沿读到的函数、调用方或测试断言继续查找。每项结论须关联已读原文中的引文；缺少证据的部分单独说明。此模式可在没有向量索引时使用。
- 按问题路由时，行为描述、路径、配置键和报错在源码中使用 grep。当前问题明确点名函数或方法且当前快照的符号索引有同名声明时，优先返回 Serena 定位的定义，并保留 grep 找到的调用点和其他源码片段。README.md 只走向量，配置和其他文档走 BM25 和向量，有明确字面线索时也走 grep。结果按 RRF 融合顺序返回，点名且匹配的函数或方法定义优先。应用聊天固定按事实查源码，其他策略供对照评测使用。两者的 search_code 补搜都可按缺失证据选择文件类型，使用全库 BM25、1.15 倍类型软加权和最多两个点名文件槽位，返回最多八条；纯 BM25 模式继续使用关键词检索。最多 4 轮只读工具调用。参见 [第五轮扩展说明](docs/upgrade-05.md)。
- 启用混合检索时会保留原问题并为常见中文概念补充英文检索词；指代明确的追问可带上同会话上一问。聊天首轮从融合结果取最多 5 个片段，执行记录显示实际检索方式和候选数。向量不可用时继续融合其余可用通道。规则重排器保留在离线对照实验中。
- Responses / Chat Completions 兼容接口，真实 SSE 流式输出、停止生成、引用核验与安全 Markdown 渲染。
- 内置 GPT-6.2 Sol、GPT-6.2 Astra、DeepSeek V4.1 Flash 和旧版 GPT 预设，支持思考强度、模型发现及手动输入。账号可用性由服务商决定。
- 源码阅读器、引用行高亮、文件内搜索、行号跳转、复制。
- 可折叠目录树、路径筛选与独立代码搜索，支持关键词和相关片段两种模式；无需调用模型。参见 [第二轮扩展说明](docs/upgrade-02.md)。
- 导入与同步在后台执行，进度显示在侧栏。可在其他项目打开会话并提问，完成通知保留当前对话。
- 从项目菜单新建会话，在侧栏项目下切换；每条会话右侧菜单支持置顶、取消置顶、重命名和删除。
- 会话自动摘要从当前索引下的较早问答中提取相关话题和近期话题，与最近 4 轮问答一同用于追问。较早话题的摘要由本地检索提取。每轮回答完成后，再用当前选定的模型压缩本轮问答和承接的短状态，最多额外调用一次。文件线索必须来自本轮实际引用。压缩超时、服务异常或格式无效时自动使用本地提取，回答和状态一同保存。聊天返回的 continuationStateMethod 标明 model 或 extractive。遇到“那它什么时候过期？”“有测试吗？”这类连续追问时，再带入同会话、同源码快照的一份短状态，包括主题、近期追问、上一答的进展或证据缺口，以及可用的引用文件。首轮检索可借主题和文件定位，回答时仍需核对本轮源码。
- 项目分区：创建、重命名、项目拖放归组与折叠显示；左侧项目和分区均有操作菜单，项目支持置顶、移动与删除本地数据。参见 [第七轮扩展说明](docs/upgrade-07.md)。
- 项目上手清单：根据仓库证据生成任务，支持完成进度、持久化备注、源码依据跳转与 Markdown 导出；索引变化时提示过期。参见 [第三轮扩展说明](docs/upgrade-03.md)。
- GitHub 项目发现：Trending 趋势榜与热门 Star 排行，语言/周期/主题筛选、手动刷新、缓存回退、一键导入与已有仓库直接打开。参见 [第四轮扩展说明](docs/upgrade-04.md)。
- 保留会话的仓库增量同步；历史回答绑定索引版本，旧引用保留原始摘录。
- 问答需要为所选模型配置 API Key，浏览源码和本地搜索可离线使用。PostgreSQL 持久化；已有 SQLite 数据可一次性迁入，包括问答、Wiki、分区和向量批次。

## 本地运行

需要 Python 3.12+ 和可连接的 PostgreSQL（Docker 用户见下节）。先创建空数据库及其所有者，在 `.env` 填写 `DATABASE_URL`，或设置标准 `PGHOST`、`PGDATABASE`、`PGUSER`、`PGPASSWORD`。推荐使用 uv：

```powershell
Copy-Item .env.example .env
# 配置 PostgreSQL 连接；模型密钥按需填写
uv sync --frozen
uv run python -m repopilot
```

Windows 也可执行 `pwsh -File start.ps1`。没有 uv 时：

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install --require-hashes -r requirements.txt
.venv/Scripts/python.exe -m repopilot
```

访问 <http://127.0.0.1:3211>。默认仅监听本机。环境变量优先于 `.env`，API Key 只在服务端使用。

GPT-6.2 使用现有的 `OPENAI_API_KEY` 与 `LLM_BASE_URL`，通过 Responses API 调用。DeepSeek V4.1 Flash 的模型 ID 是 `deepseek-flash`。设置 `DEEPSEEK_API_KEY` 后，该模型会走 DeepSeek 官方接口，其余模型仍走现有服务商。若现有网关已支持 `deepseek-flash`，可直接使用网关配置。Docker 部署修改密钥后需重新创建容器。

## Docker

在 `.env` 设置随机的 `POSTGRES_PASSWORD`（数据库第一次初始化时使用）。Compose 会启动应用和仅在内部网络可访问的 PostgreSQL 17。

```powershell
docker compose up -d --build --wait
docker compose ps
docker compose logs --tail 50
```

容器名 `repopilot-python-app-1`，镜像 `repopilot-python:local`，默认端口 3211，与 Node.js 版 3210 独立。关系数据和向量保存在 PostgreSQL 命名卷，模型缓存及报告保存在 `./data`。CI 运行 Python 测试，生产镜像以非 root 用户启动，使用只读根文件系统。参见 [Docker 部署说明](docs/docker.md)。

## 数据迁移与备份

旧 Python 版升级前先停止旧应用写入，保留整个 `data` 目录（包括 SQLite 的 WAL）。首次启动发现 `data/repopilot.db` 时，自动在一个 PostgreSQL 事务中导入并逐表核对行数。已完成的迁移不会重复；目标已有业务数据但没有迁移记录时拒绝合并。导入失败会回滚并阻止启动，不会悄悄切到空库。原 SQLite 文件不会被改写。Node.js 版可先用原有 `repopilot.migrate` 命令创建独立、一致的 SQLite 快照，再迁入。

容器的业务数据和向量写入 `pgdata` 命名卷，模型文件、Serena 符号索引和评测报告仍在 `data/`。备份、还原和回退见 [Docker 运维说明](docs/docker.md)。测试环境专用的网页评测直接从 PostgreSQL 读取一致快照；以前的离线实验仍可用 `python -m repopilot.export_corpus Tencent/LoopForge --output corpus.db` 导出单仓库语料供 `--db` 使用，导出不包含对话或 Wiki。

## 开发与测试

```powershell
uv sync --frozen
uv run pytest -q
```

模块：`server.py` 提供 HTTP/SSE 接口；`agent.py` 编排 RAG 和工具调用；`stream.py` 解析模型流；`github.py` 导入仓库；`chunking.py` 根据文件结构切片，`retrieval.py` 执行 BM25；`store.py` 管理数据与会话；`models.py` 配置聊天模型；`embeddings.py` 运行本地向量模型；`hybrid.py` 管理向量索引和排名融合；`sections.py` 管理项目分区和归属。全部位于 `repopilot/`。

升级依赖后执行 `uv lock`，再用 `uv export --frozen --no-dev --no-emit-project --output-file requirements.txt` 和 `uv export --frozen --no-emit-project --output-file requirements-dev.txt` 同步 pip/Docker 锁定文件。

## 范围

本机模式使用单一工作区。生产配置通过 HTTPS 登录表单验证账号，为每个登录名建立独立工作区。只运行一个 Uvicorn worker，以保持导入和生成的操作锁；公网部署请使用生产 Compose 配置。导入的仓库内容仅作为不可信证据，不会执行其中的代码或命令。首页手动重新导入和项目页同步均保留旧会话；旧回答保留版本和摘录，不作为新版源码的当前上下文。「发现项目」入口会复用已导入仓库，保留现有会话和进度。

Go、Python、JS/TS 等代码按类型、函数、方法或测试用例切片。Markdown 按标题层级，工作流与 Compose 按任务或服务，JSON、TOML、Makefile、Dockerfile 按键、配置表、目标或构建阶段切片。超长单元优先在语句或段落边界续分，缺乏可识别边界时采用最多 65 行、重叠 12 行的窗口。检索带上符号名或标题路径，引用仍对应源文件的原始行。切片算法更新会使旧向量索引过期，已有会话引用保留原始行号。

项目可打开后会在后台为 Markdown（.md）构建语义索引。项目标题下的「管理」显示各类型文件数、预检和写入进度。JSON、YAML、TOML、TXT、RST 可单独授权。单个应用进程串行构建各类型索引，文件切片和本地模型推理在线程中运行，聊天与索引管理可同时使用。取消构建会保留许可并等待手动重试；关闭类型会同时清除该类型向量，清除全部会关闭全部许可。关闭类型时，升级前无法按类型拆分的混合索引也会清除。已就绪的类型可供文件搜索及下一轮聊天的 search_docs_semantic 使用，Agent 打开原文后引用。服务重启可继续处理排队任务。

关键词检索使用 BM25；混合检索使用本地 FastEmbed 模型，部署时向量存入 PostgreSQL，无需外部向量数据库。首次建立向量索引需下载模型权重，缺失或过期时自动检索继续使用可用的 BM25 和 grep 通道，README.md 在向量恢复后才可被自动召回；代码导入默认最多 1,000 个文件及 50 MB 文本，可通过 `REPO_MAX_FILES`（1–5,000）与 `REPO_MAX_TOTAL_BYTES`（1,000,000–200,000,000）配置；构建前使用模型分词器预检窗口总数，默认上限为 150,000（`REPO_MAX_VECTOR_WINDOWS`）。向量分批写入数据库，只有全部成功才切换索引版本；失败可重试。查询按批读取，新旧格式均可检索。原生前端和第三方 Markdown 库来自 Node.js 版；第三方许可证保留在 `public/vendor/`。


## 导入容量

文件数和文本总量共同限制导入，按 README、入口、源码与文档优先级选择文件，继续过滤敏感文件、依赖目录和二进制文件。界面显示实际配置；部分索引提示区分数量限制、字节预算、下载失败与目录树不完整。修改 `.env` 后执行 `docker compose up -d --no-build --force-recreate` 应用配置。

新限制对之后的导入生效，不自动重建已有仓库。可以通过项目页“同步仓库”按新上限扩容，会话与原有清单均保留；变化后的清单和向量索引会提示过期。导入与同步会按本项目的许可在后台建立文档索引。首次导入时，若服务端已配置模型，会自动生成带中文项目介绍的上手清单；无模型时页面提供配置指引和本地生成选项。

## 聊天中补全已定位的 Go 函数

按问题路由的源码召回和聊天里的函数边界补全共用同一份快照符号索引。当排名前五的某个代码片段只覆盖已索引的 Go、Python、JavaScript 或 TypeScript 函数或方法的一部分时，RepoPilot 可按 Serena 的声明边界补齐源码。保留原行区间与顺序，单条最多新增 24 行，一次检索最多新增 40 行；超过预算或 9,000 字符引用上限则跳过。聊天轨迹显示实际新增行数。

符号索引绑定已经导入的仓库快照。主服务和 Docker 直接读取数据目录中的索引。首次导入或同步到新快照后，可用独立的 serena-agent==2.1.0 环境生成符号索引。Go 使用 Go 与 gopls，Python 使用 Pyright（需要 uv/uvx），JavaScript、JSX、TypeScript 和 TSX 共用 TypeScript 语言服务器（需要 Node.js 与 npm）。索引按语言独立发布，已有 Go 索引可直接复用。缺少适配的索引时，默认源码查询继续走 grep。若容器更改了数据挂载目录，请将同一目录传给 --data-dir。项目当前 Windows 环境示例：

```powershell
$env:PATH = "$(Resolve-Path work/serena-go);$(Resolve-Path work/serena-go/go/bin);$env:PATH"
.\.venv\Scripts\python.exe -m repopilot.serena_index Tencent/LoopForge --python work/serena-env/Scripts/python.exe --data-dir data
# 只更新 Python 和 JS/TS，保留当前 Go 索引
.\.venv\Scripts\python.exe -m repopilot.serena_index Tencent/LoopForge --python work/serena-env/Scripts/python.exe --languages python typescript
```

单文件声明和方法边界可以从现有导入快照提取。Rust 的 Cargo 功能与宏展开、Java 的模块与类路径、C/C++ 的头文件与编译宏、C# 的项目引用都依赖额外构建上下文。这几种语言本轮使用 Tree-sitter 切片和现有源码检索。语言服务器能力见 [Serena 官方说明](https://oraios.github.io/serena/01-about/020_programming-languages.html)。

### GitHub 榜单的 Redis 缓存

Docker Compose 默认启用内部 Redis，原生启动时可选配置 `DISCOVERY_REDIS_URL`；在 `.env` 中显式设为 `DISCOVERY_REDIS_URL=` 即可只用 PostgreSQL。该开关仅影响 `/api/discover` 的 Trending 和热门榜单。会话、消息、Wiki 和榜单的持久快照仍由 PostgreSQL 保存。

同一来源、语言、有效周期和主题共用一份公开榜单。快照从 GitHub 抓取起一小时内有效；从 PostgreSQL 回填 Redis 时只使用剩余时间。每次请求单独查已导入仓库 ID。手动刷新绕过 Redis，沿用每个筛选条件一分钟一次的冷却。Redis 不可达时直接读 PostgreSQL；若榜单已过期且 GitHub 也不可用，有快照则返回旧榜单及警告，没有快照则返回 503。Redis 不映射主机端口，不持久化，缓存上限 32 MB。

**复测**：准备可连接的测试 PostgreSQL 和 Redis，设置 `REPOPILOT_TEST_PG_DSN`、`REPOPILOT_TEST_REDIS_URL` 及 `REPOPILOT_DISCOVERY_BENCH_REPORT=docs/discovery-redis-benchmark.json`，执行 `python -m pytest tests/test_feed_cache.py -q`。测试使用单独的数据库 schema 和随机 Redis key 前缀，结束时清理。查看[本次实测报告](docs/discovery-redis-benchmark.json)。每组 300 次预热后的顺序请求，两组交替；固定 30 个项目，统计 ASGI 接口响应耗时和每条 SQL 的实际执行次数。该基准不测公网 GitHub、并发吞吐或聊天接口。
首页支持按项目名搜索公开仓库：输入 `LoopForge` 后回车，按 Star 数降序展示最多 30 个候选，包括完整的 `owner/repo`、简介和 GitHub 链接。选中后可导入，已导入的仓库会直接打开。输入完整仓库名或 GitHub 地址仍直接导入。

## 后台问答与暂停

默认支持 20 个会话同时提问，同一会话内按顺序处理。公网访问采用独立的 Nginx 容器提供 HTTPS，后端通过 HttpOnly JWT Cookie 和 Redis 验证设备会话，配置示例见[部署说明](docs/docker.md)。

从对话发送问题后，问答继续在服务端运行。离开会话、关闭页面或网络断开只会结束当前订阅。返回会话会重新订阅，浏览器自动按最后收到的事件编号补读；若任务已经完成，可在会话历史查看答案。

点击「暂停」后，当前模型调用或工具步骤可以完成，任务会在下一个步骤边界暂停并释放运行名额。点击「继续」复用本次已读原文和工具结果；如果项目已同步到不同版本，请停止旧任务后重新提问。「停止」结束本次任务。

后台问答的任务、已完成步骤和 SSE 事件保存在 PostgreSQL。所有 Web 实例指向同一 PostgreSQL 和会话 Redis 后，均可查询、暂停、继续或停止任一任务。Redis 只通知有新事件，重连按事件序号从数据库补读。终态的实时事件保留 24 小时，最终答案继续保存在会话历史。

Compose 的 `chat-worker` 消费独立的 `chat` 队列，和榜单 Worker 共用 Celery broker。Web 实例定期补投排队任务及租约到期的任务。Worker 中断后，可从最近完成的模型轮次或工具步骤恢复，故障时尚未提交的模型轮次可能重试。暂停后释放 Worker，继续可由另一 Worker 执行。直接运行 Python 且未配置 `CELERY_BROKER_URL` 时，应用进程会执行持久化队列中的任务。

## 多端会话同步

连接同一个 RepoPilot 服务，打开同一仓库下的同一会话。在 A 端发送问题，回答保存后，B 端会自动显示完整回答和可点击的源码引用。重新生成会更新原回答。正在输入的草稿仅保存在当前页面。

### 同步原理

1. **写入与通知。** A 端生成回答后，服务端在同一个 PostgreSQL 事务内写入回答及源码引用，并递增该会话的 `history_revision`。事务提交后，服务端向该会话专属的 Redis Pub/Sub 频道发布 `changed` 通知。[写入实现](repopilot/store.py) · [通知实现](repopilot/session_updates.py)
2. **读取与合并。** B 端通过 HTTP 长轮询请求 `GET /api/sessions/updates`，携带已读修订号 `revision` 和最后一条消息 ID `after`。修订号变化时，服务端从数据库返回增量。查询包含 `after` 对应的那一条，因为重新生成会沿用原消息 ID。前端按 ID 合并，同一回答可以原位更新，换会话时会取消旧请求。[同步接口](repopilot/server.py) · [客户端游标](public/session-sync.js)
3. **断线与补读。** Redis 通知可能在断线时错过。服务端在订阅确认后和等待期间都会复查数据库修订号。已打开的页面重连后沿原游标分页补读，每页最多 20 条，读完最后一页才推进修订号。重新打开页面时，初始加载最近 20 轮。Redis 不可用时，服务端在长轮询期间每 2 秒检查一次数据库。[补读与降级实现](repopilot/session_updates.py)

**验证。** 双浏览器测试使用模拟模型回答，验证了另一端收到回答及引用、重新生成覆盖原消息、网络恢复后补读，以及输入草稿保留。接口测试还覆盖了一次离线积累 25 条新消息的分页补读，并检查其他会话的数据不会混入。[同步回归测试](tests/test_session_updates.py)

### 跨设备使用

Compose 默认复用内置 Redis。`SESSION_REDIS_URL` 可指定会话通知使用的 Redis 地址，设为空字符串会切换为数据库轮询。

在另一台电脑使用时，连接运行同一服务的主机。默认部署仅监听本机，可在已配置 SSH 访问的另一台电脑上执行以下命令并保持连接，然后两端都打开 http://127.0.0.1:3211 并选择同一会话。将用户名和主机名替换为实际值。

```shell
ssh -N -L 3211:127.0.0.1:3211 USER@HOST
```

### 后台更新

Docker Compose 的 beat 按北京时间派发任务。每小时整点刷新 GitHub Trending 综合日榜，以及曾在推荐页加载过的语言日榜。每两小时的第 5 分钟检查所有已导入的真实仓库。项目旁出现「有更新」后，可在项目菜单点击「同步源码」。检查失败时会保留上次已知的远端提交，已有问答继续使用本地源码。

原有 Redis 继续负责榜单缓存和会话通知。Celery 的 worker 和 beat 连接独立的 celery-redis，队列启用 AOF 并保存在 celery-queue 卷。检查时间、远端提交和请求 ETag 保存在 PostgreSQL。运行 `docker compose up -d --build` 启动这些服务；可用 `docker compose logs worker beat` 查看执行记录。
