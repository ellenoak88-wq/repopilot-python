# LoopForge 跨文件最终答案配对实验

2026-11-21。本轮保留现有补搜。Graphify 只用于离线对照。主样本中的两个问题，现有补搜已经全部答全；在另设的函数诊断题上，图候选还挤掉了一处实现依据。

| 样本 | 现有补搜答全 | Graphify 答全 | 新增 / 丢失完整题 | 每组最终证据 token 合计 | 每组累计模型输入 token |
|---|---:|---:|---:|---:|---:|
| 开发集必须跨文件的题 | 2/2 | 2/2 | 0 / 0 | 6,629 | 10,014 |
| 点名函数的诊断题 | 4/4 | 3/4 | 0 / 1 | 11,649 | 18,010 |

**计分方法。** 逐份阅读最终回答，核对每项所问事实和紧邻引用，要求引用在模型实际可见的行内支持结论。主样本从 26 道可回答开发题中选取：各黄金事实的可选来源文件没有共同交集，至少要读两个文件才能覆盖全部事实。四道诊断题按源码构造，专门检查从函数追到另一文件的能力，不属于独立保留集。两组首轮来源完全相同，仅各做一次生成，不能由此推断其他仓库的收益。

| 题目 | 现有 → 图 | 每组可读 token | 最终答案与同一提交源码的核对 |
|---|---|---:|---|
| LF-008，越界 HTTP 端口 | 全 → 全 | 3,458 | 两组都引用端口大于 65535 的拒绝条件和 65536 / 70000 的测试。首轮没有函数锚点，两组最终输入相同。[实现](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/config/endpoints.go#L74-L78) · [测试](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/config/endpoints_env_test.go#L17-L42) |
| LF-032，两种安装入口 | 全 → 全 | 3,171 | 两组都引用 npm 的 bin/loopforge.mjs 和 Python 的 devflow_cli.cli:main。首轮虽有 Go main，未找到可用跨文件候选，最终输入相同。[npm](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/local/package.json#L27-L29) · [Python](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/local/pyproject.toml#L27-L28) |
| D1，status 状态文件 | 全 → 全 | 1,987 | 两组都引用 ReadState 解释根目录下 state.json 缺失和 JSON null 的不同行为，引用 runCLI 解释输出。图没有增加所问事实。[读取](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/managedcli/manifest.go#L47-L69) · [输出](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/cmd/agentflow/cli.go#L33-L38) |
| D2，输入文件相对路径 | 全 → 全 | 3,196 | 两组都引用输入目录前缀，以及 clean == p 和排除 ../ 的判定。[调用方](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/outputs.go#L60-L66) · [校验函数](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/domain/runner.go#L659-L665) |
| D3，前端事实采集 | 全 → 全 | 2,866 | 两组都引用 ReportOutputs 条件、写入 Facts 的动作，以及空路径和不可读路径的不同返回值。[采集](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/outputs.go#L87-L99) · [检测](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/domain/preview_detect.go#L117-L124) |
| D4，归档中的隐藏路径 | 全 → 部分 | 3,600 | 两组都答对先恢复再清理、失败时以 %w 包装。基线引用逐段检查点前缀及底层错误的实现。图组引用测试，可证明 .git/config 和 sub/.env 两例，缺少一般规则的实现依据；另外正确引用了上层任务失败状态。若只要求举例说明拒绝行为，此题两组均可得分，图仍未增加完整题。[恢复校验](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runtime/workspace_artifacts.go#L22-L31) · [包装错误](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/outputs.go#L28-L32) |

## 图带回的八个片段

在上述提交的 GitHub tree 中核对了全部 2,828 个索引文件的 Git blob SHA，且确认建图输入逐字节相同。下表每行是一次候选出现，重复文件在不同题上的作用单独计入。八处调用关系都能由源码证实。可读行已扣除逐片与总预算截断，链接指向实际调用点。

| 题 / 图来源 | 实际可读行 | 调用点与内容 | 最终引用 |
|---|---|---|---|
| D1 S6 | 83–105 | 缺失根目录下 status 仍输出合法 JSON。[main_test.go L93](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/cmd/agentflow/main_test.go#L93) | 否 |
| D1 S7 | 43–70 | CLI 管理测试检查输出及错误，不能单独解释 JSON null。[main_test.go L66](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/cmd/agentflow/main_test.go#L66) | 否 |
| D2 S6 | 228–252 | 测试确实调用 writeInputFile，但调用在第 262 行，超出可读范围。[edges_cases_test.go L262](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/edges_cases_test.go#L262) | 否 |
| D2 S7 | 219–250 | 测试已存在目录作为输入文件时的错误，没有给出路径规范化规则。[exec_edges_cases_test.go L235](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/exec_edges_cases_test.go#L235) | 否 |
| D3 S6 | 47–78 | 测试触发输出收集，关注工作区文件类型。[outputs_test.go L69](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/outputs_test.go#L69) | 否 |
| D3 S7 | 808–836 | executeInvocation 确实调用收集函数，但第 868 行未进入可读窗口。[daemon.go L868](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/daemon.go#L868) | 否 |
| D4 S6 | 219–250 | 测试空 invocation、非法 gate 等边界，未解释隐藏归档路径。[exec_edges_cases_test.go L221](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/exec_edges_cases_test.go#L221) | 否 |
| D4 S7 | 808–836 | executeInvocation 把准备阶段错误转为 RunnerTaskFailed 和 err.Error()。这是可由新增引用直接支持的上层行为；它没有补齐隐藏路径判定。[daemon.go L820–821](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/daemon.go#L820-L821) | 是 |

## 实验条件与复现

- 固定 LoopForge 提交 e89cda9804643d3631e77652d1bca47a079adb69。开发题使用已有 RRF 的 chat top 5，诊断题使用同一索引上的生产混合检索，统一做现有的 Serena 函数补全。
- 每题两组共享一次补搜规划，再各独立调用一次模型回答，轮换两组回答顺序。每组每题逻辑调用 2 次，6 题总共实际发出 18 次。模型 gpt-6.2-astra，推理 low，规划及回答输出上限分别为 1,200 和 1,700。不把黄金答案交给模型。
- 基线沿用同文件被调定义和软优先 BM25 补搜。实验组从首轮可见的函数声明沿 Graphify calls 正反向最多两跳，按跳数、问题及补搜词的 BM25 分、路径和行号排序。至多占两个候选位，其余沿用基线，总计最多八个。本轮进入候选的八次都是一跳调用方，四个诊断题起点均没有指向所问跨包实现的直接 calls 边。
- 每个片段最多 370 个正文 token，按完整行裁剪。模型读相同首轮；最终证据包使用 o200k_base 计数，逐题取两组较短值且不超过 3,600，长的一侧截到等长，不补空白。服务端累计输入另计入问题、指令和共享规划。主样本裁剪前也是每组 6,629；诊断题在最终等长裁剪前，图组候选包多 1,159 token（12,888 对 11,729）。这些被裁掉的 token 不计作实际阅读。
- 在生产虚拟环境运行 `python -m eval.graphify_freeze`。在独立 Python 3.12 环境安装 graphifyy==0.9.114、tiktoken==0.14.0 和脚本所需项目依赖。对导出目录运行 `graphify extract work/graphify-corpus --code-only --no-cluster --max-workers 4`，再运行 `python -m eval.graphify_pair`。按提交下载 GitHub Git Trees API 的递归结果到 `work/graphify-pair/upstream-tree.json`，运行 `python -m eval.graphify_audit`。
- 逐题原始回答、可见证据、调用链、请求摘要和服务端用量保存在 `data/evaluations/loopforge-graphify-pair.json`。复核以每份回答自己的 S 编号为准，同一文件在两组中的编号可能不同。
