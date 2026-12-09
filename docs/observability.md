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

本机 Compose 仅向回环地址发布端口。Jaeger 使用内存存储，重启会清空链路；Prometheus 的命名卷保留 7 天指标。埋点记录固定操作名、状态、耗时和计数，问题正文、模型回复、源码、密钥及异常消息不作为 span 属性。后台 Wiki 等脱离前台的任务及 Celery 调度不在这版端到端覆盖范围内。


## 查看一次回答的执行过程

在回答上方展开「执行过程」，选中某一轮的模型请求、工具调用或校验步骤。模型请求的「输入」展示压缩后发出的消息，默认优先展示新增消息，可切换到完整输入。工具的「结果」显示执行返回值。「回填给模型」在结果经过加行号或追加纠正要求时出现。点击关联步骤可对照下一轮请求，点击回答来源旁的「查看读取过程」可回到原文读取记录。

历史回放读取当前会话在运行时保存的快照。详情每页最多 6,000 字符，每个内容块最多保存 131,072 字符，界面会标明截断位置。相同内容块在同一任务内共享存储，删除会话会级联删除快照。旧版回答沿用原有的步骤和工具预览。展开详情不会发起模型请求。
