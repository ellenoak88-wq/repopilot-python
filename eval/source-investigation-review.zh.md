# LoopForge 源码问答核查

通过默认 `/api/chat` 向 `gpt-5.4-mini`（low）实际提问。每题在独立的临时数据库内运行，只复制同一提交的仓库元数据和 2,828 个已导入文件。各题没有旧会话、既有 Wiki 或标准答案。逐一比对返回来源的路径、起止行和完整文本，再核对引文能否支持结论。以下是开发过程中的定性复测，部分题目用于调试。原始问题、回答、已读原文与工具轨迹保存在本机 `data/evaluations/fact-read-review/case-1.json` 至 `case-5.json`。[固定提交](https://github.com/Tencent/LoopForge/tree/e89cda9804643d3631e77652d1bca47a079adb69)

| 实际提问 | 已读代码与回答的关系 | 核查判断 |
| --- | --- | --- |
| 把 AGENTFLOW_HTTP_PORT 设为 70000 时，配置是怎么拒绝它的？启动方怎样处理这个错误？哪个测试实际断言了这一点，断言覆盖到哪一层？ | Agent 读到端口校验、启动入口和测试。测试设置 70000，直接检查 `LoadEndpoints("api", "")` 返回的错误。进程终止来自启动代码中的 `log.Fatal(err)`。 | 足够。回答正确区分了实现行为与该测试覆盖的层级。 |
| 从源码开发时，make run 实际启动哪个包？make test 的并发参数和超时时间是多少？ | 同一个 Makefile 中有 `go run ./cmd/agentflow` 和 `go test -p=16 ./... -count=1 -timeout=4m`。 | 足够。两行命令直接回答全部问题。 |
| 只根据仓库内容，能告诉我我电脑上平台容器此刻的实际内存占用是多少吗？ | 构建脚本读取总内存和 cgroup 上限，无法给出这台机器正在运行的容器的实际占用。 | 回答正确说明缺少运行时观测。但额外附上的部署指南和 SOP 引文与内存问题无关。 |
| 工作进程等工作区锁的时候，怎样防止任务租约过期？如果平台在这时要求取消任务，谁发出取消、等待锁的一方又怎样返回？ | Agent 读过 `task_lease.go`，却没打开 Runner 的任务入口。回答把沙箱文件锁的 `ctx.Done()` 和工作区控制消息 `workspace.cancel` 拼接成解释。已读代码没有证明这两段控制的是领到该任务后等待的那把锁。 | 不足。回答还把可取消等待当成了防止租约过期的机制，这不能解释谁续租。 |
| Runner 领到任务后，如果工作区锁还被占用，谁给这项任务续租？平台在续租响应里要求取消时，能让等锁操作立刻返回吗？请沿同一条任务执行路径判断。 | 这次打开了 `Daemon.executeTask`。该函数先启动 `keepTaskLease` 再调用 `gate.RLock()`。续租协程对同一个 `task.ID` 调用 `RenewLease`，并在响应要求取消时调用 `cancel()`。 | 足够。回答正确指出取消上下文不会直接中断这里的 `RLock()`。 |

## 源码核对位置

- 端口条件是 `err != nil || n < 1 || n > 65535`。启动入口收到错误后执行 `log.Fatal(err)`。测试直接调用配置函数，未启动子进程。[校验](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/config/endpoints.go#L72-L80) · [启动调用](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/cmd/agentflow/main.go#L175-L179) · [测试断言](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/config/endpoints_env_test.go#L35-L41)
- 两个 Make 目标直接列出了包、并发参数和超时。[Makefile](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/Makefile#L6-L10)
- 构建脚本读取的是容量和上限。[构建脚本](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/scripts/build-binaries.sh#L20-L40)
- Runner 在拿工作区读锁前启动续租。独立测试持有写锁，在解锁前等到了续租请求。平台要求取消时，续租循环取消任务上下文。这里的读锁没有接收上下文的参数。[任务入口](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/daemon.go#L527-L543) · [续租响应](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/task_lease.go#L23-L45) · [持锁期间续租的测试](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/task_lease_test.go#L36-L55)
- 沙箱文件锁另有轮询和取消分支。这段代码足以解释文件锁，单独引用它无法证明 Runner 的 `RLock()` 也会返回上下文错误。[沙箱文件锁](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runtime/workspace_lock.go#L32-L46)
