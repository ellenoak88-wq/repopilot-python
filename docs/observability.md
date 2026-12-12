# 请求追踪与运行指标

打开 [Jaeger](http://localhost:16687)，在 Service 选择 `repopilot`，在 Operation 选择 `chat.answer`，点击 **Find Traces**。点开一次提问，横轴显示各阶段的起止时间。展开 `chat.answer` 可以看到每轮模型请求、工具调用和上下文压缩。定位慢请求时，先看耗时最长的子节点；父节点耗时已包含子节点。提交任务的 POST /api/chat/runs 单独记录入队耗时。

| 想调查的问题 | 在 Jaeger 查看 |
| --- | --- |
| 模型调用慢，还是查代码慢？ | 比较 `llm.round`、`agent.search_lines`、`agent.read_file`。结构化输出走 `llm.structured`。 |
| 哪轮开始缺少证据？ | 按时间查看 `agent.plan_search`、搜索、读文件、`agent.review_facts` 的顺序。原始证据通过获得授权的反馈附件查看。 |
| 导入或清单生成慢在哪里？ | 展开导入请求的 `import.fetch`、`import.persist`，或清单的 `checklist.generate`。 |
| 用户反馈是否送到中央后台？ | 查 `POST /api/feedback`，展开主应用的 `feedback.forward`、`expense-review-feedback` 的接收请求和 `feedback.persist`。 |

回答和清单在已采样时保存操作的 Trace ID。提交反馈时可附上这个编号，在后台详情点击追踪链接可打开**生成该内容时**的链路。反馈提交请求本身另有 Trace ID，记录在其响应头 `X-Trace-Id`。已有历史内容仅在生成时启用追踪才有编号。

## 启用本机 Docker 环境

1. 运行 `docker compose -f compose.observability.yaml up -d`。Jaeger 的 OTLP/HTTP 入口映射到宿主机 14318；Prometheus 使用 19091。
2. 在主服务的 `.env` 和expense-review-agent 的 `.env` 设置下列两项。在 expense-review-agent 的 `.env` 另设 `JAEGER_UI_URL=http://localhost:16687`，地址应从维护者浏览器可达。

   ```dotenv
   OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://host.docker.internal:14318/v1/traces
   OTEL_EXPORTER_OTLP_METRICS_ENDPOINT=http://host.docker.internal:19091/api/v1/otlp/v1/metrics
   ```

3. 运行 `docker compose up -d --build app` ，并在 expense-review-agent 目录运行 `docker compose --profile feedback up -d --build api feedback-worker`。本机直接运行 Python 时将上述两个采集地址的主机改为 `127.0.0.1`。
4. 完成一次问答或提交反馈。Jaeger 批量接收已结束的节点，Prometheus 通常在约 10 秒后收到首批指标。清空对应 endpoint 再重建服务可单独关闭某项导出。

## 本机查看 Langfuse 问答追踪

在仓库根目录执行以下命令。第一次启动 RepoPilot 时，先在项目的 `.env` 中设置 `POSTGRES_PASSWORD`。初始化脚本将本机 Langfuse 的连接信息写入该文件，重复运行会沿用已有凭据。

```powershell
docker compose up -d --build app chat-worker
python deploy/init_local_langfuse.py
docker compose --env-file .env.langfuse -f compose.langfuse.yaml up -d --wait
docker compose up -d app chat-worker
```

打开 [本机 Langfuse](http://localhost:3300)，使用 `admin@repopilot.local` 和仓库根目录 `.env.langfuse` 中的 `LF_LOGIN_PASSWORD` 登录。进入 RepoPilot 项目的 **Tracing**，在网页发起一次新问答，再按问答的 Trace ID 查找。展开 `chat.run → chat.answer`，查看 `llm.round` 的输入、输出和用量，或打开 `agent.read_file` 查看模型读了哪个文件、哪些行。最近结束的问答可能需要等待一次批量写入。

新问答以 run ID 作为 LangGraph 的执行标识。工作进程接管时复用已写入数据库的步骤结果，追踪中以 `checkpoint.replay` 标识；中断时尚未保存的调用可以再次执行。Redis 负责投递与通知，PostgreSQL 保存执行检查点。提交最终回答后清理临时检查点，历史回答的执行详情仍可查看。升级前已经创建的任务使用其原有执行器完成。

两个导出器复用同一套 OpenTelemetry 埋点。本机初始化默认开启 Langfuse 内容记录，会保存经过字段脱敏的用户问题、模型公开输出和工具结果，单字段超过 16,000 字符时标记截断。若只想记录耗时和用量，把 `LANGFUSE_CAPTURE_CONTENT` 改为 `false` 并重建 app、chat-worker 容器。Jaeger 导出器不附加这些内容。Langfuse 数据保存在独立 Docker 命名卷中，浏览器入口仅绑定本机回环地址。

## 指标查询

打开 [Prometheus 查询页](http://localhost:19091/query)，输入 PromQL 并选择 Graph。下表的频率和分位数需要时间窗口内有请求及足够的采样点。单次验收可直接查 `repopilot_operations_total`。

| 指标 | PromQL |
| --- | --- |
| 回答生成 P95，单位秒 | `histogram_quantile(0.95, sum by (le) (rate(repopilot_operation_duration_seconds_bucket{operation="chat.answer"}[15m])))` |
| 各阶段每秒完成次数 | `sum by (operation, outcome) (rate(repopilot_operations_total[5m]))` |
| 问答执行错误占比 | `(sum(rate(repopilot_operations_total{operation="chat.answer",outcome="error"}[15m])) or vector(0)) / sum(rate(repopilot_operations_total{operation="chat.answer"}[15m]))` |
| 各方向累计模型用量 | `sum by (direction) (repopilot_llm_tokens_total)` |
| 每批检索平均返回条数 | `sum by (channel) (rate(repopilot_retrieval_results_sum[15m])) / sum by (channel) (rate(repopilot_retrieval_results_count[15m]))` |
| 每个完成回答平均引用来源数 | `sum(rate(repopilot_answer_citations_sum[15m])) / sum(rate(repopilot_answer_citations_count[15m]))` |

Token 仅统计服务商返回的 usage。检索条数和引用数衡量线上行为，黄金证据召回率仍由离线评测计算。SSE 开始后，HTTP 可以返回 200，随后模型调用仍可能失败；排查此类问题查看 `chat.answer` 和 `llm.round` 的 outcome。

本机 Compose 仅向回环地址发布端口。Jaeger 使用内存存储，重启会清空链路；Prometheus 的命名卷保留 7 天指标。埋点记录固定操作名、状态、耗时和计数，问题正文、模型回复、源码、密钥及异常消息不作为 span 属性。问答工作进程可通过操作编号关联原始请求。定时任务的调度日志也可通过对应容器查看。


## 查看一次回答的执行过程

在回答上方展开「执行过程」，选中某一轮的模型请求、工具调用或校验步骤。模型请求的「输入」展示压缩后发出的消息，默认优先展示新增消息，可切换到完整输入。工具的「结果」显示执行返回值。「回填给模型」在结果经过加行号或追加纠正要求时出现。点击关联步骤可对照下一轮请求，点击回答来源旁的「查看读取过程」可回到原文读取记录。

历史回放读取当前会话在运行时保存的快照。详情每页最多 6,000 字符，每个内容块最多保存 131,072 字符，界面会标明截断位置。相同内容块在同一任务内共享存储，删除会话会级联删除快照。旧版回答沿用原有的步骤和工具预览。展开详情不会发起模型请求。

## 从用户反馈定位生产故障

在用户的反馈窗口勾选「原操作编号」和「操作诊断记录」。维护者在反馈后台打开反馈详情即可看到提交时的诊断快照，也可以按操作编号查找关联反馈。快照最多包含最近 24 个里程碑。用户可以在提交前预览或取消勾选。

| 编号 | 用法 |
| --- | --- |
| 原操作编号（operation_id） | 识别一次问答、导入、清单生成或按类型建索引。问答断线重连和工作进程接管沿用原编号。导入派生的任务可按 parent_operation_id 关联。 |
| HTTP 请求编号（request_id） | 响应头 X-Request-ID 标识一次 HTTP 往返。新请求有新编号。Nginx 在收到上游响应时记录相同编号。 |
| 追踪编号（trace_id） | 开启采集后，用它在 Jaeger 或 Langfuse 查看已导出的节点。没有采集器时，操作编号和工作区里的诊断记录仍可使用。 |
| 反馈编号（number） | 用户提交后得到的工单号。查看反馈详情或按业务日志中的 feedback_number 找回原操作。 |

例如用户反馈「清单安装部分显示待确认」。先按工单找到操作编号，在 ECS 的生产目录执行以下只读命令，把引号里的占位符换成实际编号。

```bash
cd /root/repopilot-prod
./dc logs --since 24h --no-color app chat-worker nginx | grep -F '粘贴操作编号'
```

找到 `checklist.validation_failed` 后查看 task、reason_code 和来源行范围，再看同一编号的 `checklist.repair_finished` 和最后一条 `checklist.finished`。首次失败、补写成功、局部回退和整次失败有各自的记录。对于问答，先看 `chat.queued`、`chat.claimed` 和 `chat.finished`。浏览器断开时会产生 `stream.disconnected`，最终状态以工作进程提交的结果为准。

在已登录的原工作区请求 `GET /api/operations?id=<操作编号>`，可取回最近 64 个持久化里程碑。后台按 30 天窗口清理活动工作区的记录。日常业务 JSON 日志只接收白名单字段，模型调用记录工具名、耗时和服务商报告的计数。查看原文使用用户授权的反馈附件或相应工作区的执行详情。生产 Compose 默认关闭 Langfuse 正文采集。确有需要时可显式设置 `PRODUCTION_CAPTURE_CONTENT=true` 并重新创建 app、chat-worker。

## 告警、磁盘与保留期

观测栈启动后，打开 [Prometheus 告警页](http://localhost:19091/alerts)。六条规则分别监测问答失败、清单部分成功、排队延迟、模型限流、索引构建失败和 Docker 所在文件系统容量。按上面的 OTLP 配置启用指标导出；仅启动 Prometheus 不会产生应用数据。若在 Linux ECS 部署采集器，应用容器须能访问采集器的私网地址或同一个 Docker 网络，回环绑定的宿主机端口仅供维护者访问。规则状态可在页面查看，外部通知渠道需在运维侧配置。

问答排队直方图只统计入队和恢复后等待领取的时间。接管单独统计，`repopilot.chat.takeover` 记录租约到期至接管的秒数，`repopilot.chat.takeovers` 记录次数，`repopilot.chat.execution` 按每次工作进程执行记录秒数。服务启动恢复的文档索引任务也上报业务指标。配置变更审计使用系统身份，工作区编号单独记录。

生产 Compose 为每个业务栈容器设置 Docker local 日志轮转，每份 10 MB、最多 5 份。使用 `docker compose logs` 或部署包的 `./dc logs` 查询。重建容器会替换该容器的本地日志，需要跨实例或跨发布长期留存时，应在发布前配置集中日志接收端。工作区数据库中的业务里程碑独立于容器日志。

磁盘告警需要额外挂载探测目录。在 ECS 用 `docker info --format '{{.DockerRootDir}}'` 找到数据目录，在同一文件系统上创建一个专用空目录，把绝对路径写入 `REPOPILOT_DISK_PROBE_DIR`。在现有生产 Compose 文件组合末尾加入 `-f compose.disk-monitor.yaml` 并重建 app。探针只读挂载该空目录，报告整个文件系统的使用百分比。可在 Prometheus 查询 `repopilot_docker_disk_percent` 验证。数据库备份、容器日志和指标各有独立保留期。

部署前可在仓库根目录执行 `docker run --rm -v "${PWD}/deploy/observability:/checks:ro" -w /checks --entrypoint promtool prom/prometheus:v3.13.5 test rules alerts.test.yml`。夹具同时验证部分失败触发告警和修复成功不触发该告警。
