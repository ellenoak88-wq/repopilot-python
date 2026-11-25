# GPT-6.2 Sol 的 LoopForge 源码问答核查

模型为 `gpt-6.2-sol`，本轮选用 medium 思考强度。8 个独立会话分别请求默认 `/api/chat`，请求体均省略模型名，模型服务在每题的 JSON 响应中回报了 `gpt-6.2-sol`。每题只装载 LoopForge 同一提交的仓库元数据与 2,828 个源码及文档文件；没有提供旧会话、Wiki、黄金位置或其他题的答案。前两题复用上一轮措辞，另外六题为本轮新增。未运行目标仓库的测试。[固定提交](https://github.com/Tencent/LoopForge/tree/e89cda9804643d3631e77652d1bca47a079adb69)

核对了全部返回片段与快照相同行的原文，也核对了每项引文和最后的回答。7 道问题完整作答，1 道部分作答。两道锁等待题的差别出现在最后一道复核环节：泛称“工作进程”的问法已读到必要代码，最终回答却漏掉了取消行为。单次开发样例的结果不能外推为通用准确率。原始 JSON 保存在本机 `data/evaluations/fact-read-sol-1126/`。

## 1. 工作进程等工作区锁的时候，怎样防止任务租约过期？如果平台在这时要求取消任务，谁发出取消、等待锁的一方又怎样返回？

**部分回答。** 读到 `executeTask` 在 `gate.RLock()` 之前启动 `keepTaskLease`，续租周期为 30 秒。也读到了取消分支，初次核对写出了由 Runner 调用 `cancel()`；独立复核后，这部分变成“已读片段未通过本轮独立核验”。实际源码足以判断上下文取消无法直接打断这把读锁。轨迹没有记录该条未通过的具体原因。[任务入口](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/daemon.go#L527-L543) · [续租响应](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/task_lease.go#L23-L45)

[本次问答与工具轨迹](../data/evaluations/fact-read-sol-1126/case-1.json)

## 2. Runner 领到任务后，如果工作区锁还被占用，谁给这项任务续租？平台在续租响应里要求取消时，能让等锁操作立刻返回吗？请沿同一条任务执行路径判断。

**完整。** 明确指定 Runner 后，回答沿同一任务 ID 找到了独立续租协程，并指出持有写锁时 `gate.RLock()` 仍要等待。源码中的读锁没有上下文参数。[调用顺序](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/daemon.go#L527-L543) · [取消分支](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/task_lease.go#L36-L44)

[本次问答与工具轨迹](../data/evaluations/fact-read-sol-1126/case-2.json)

## 3. Runner 在准备任务时续租，平台暂时返回一次 HTTP 503，会马上中止任务吗？如果平台明确说租约丢了，又会怎样？哪个测试区分了这两种情况？

**完整。** 现有租约有效时，单次 503 进入普通错误处理，循环仍会重试。明确返回租约丢失会触发 `ErrTaskLeaseLost` 分支并取消任务上下文。回答给出了 `TestTaskLeaseLoopRenewsDuringPreparationAndCancelsOnRejection` 的 transient 和 lost 两个子用例。[续租循环](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/task_lease.go#L36-L72) · [测试](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/task_lease_test.go#L59-L99)

[本次问答与工具轨迹](../data/evaluations/fact-read-sol-1126/case-3.json)

## 4. 启动 API 时同时指定 -addr 并设置 AGENTFLOW_HTTP_PORT，监听地址取哪个？如果环境变量本身是非法端口，显式 -addr 能让它绕过校验吗？

**完整。** 配置优先使用非空 `addrFlag`，但 `httpPortFromEnv()` 在地址选择之前执行。非法端口仍然导致启动失败。对接管已有监听器的补充也附有原文。[配置](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/config/endpoints.go#L52-L77) · [启动入口](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/cmd/agentflow/main.go#L175-L189)

[本次问答与工具轨迹](../data/evaluations/fact-read-sol-1126/case-4.json)

## 5. 两个人同时手工修改同一个工作区，Runner 按什么键让它们共用门锁？父子运行共享工作区时，哪个测试能证明它们会落到同一把锁？

**完整。** 共享布局优先以 `WorkspaceRunID` 为键，否则使用 `RunID`。直接引用 `TestWorkspaceGateIsKeyedByWorkspaceOwner` 中子运行请求与父运行锁的对象比较，也区分了共用一把锁与两次写入一定互斥。[按拥有者取锁](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/workspace_edit_gate.go#L15-L35) · [父子运行测试](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/internal/runner/workspace_gate_owner_test.go#L18-L38)

[本次问答与工具轨迹](../data/evaluations/fact-read-sol-1126/case-5.json)

## 6. 想在本地跑 MySQL 测试，make test-mysql 实际调用什么？清理测试数据库环境走哪个目标、又调用什么？

**完整。** `test-mysql` 启动 MySQL 容器，等待就绪再执行 `go test -p=1 ./internal/repo/ -count=1 -timeout=180s`。成功后调用 `clean-mysql`，其命令删除测试容器。[Makefile](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/Makefile#L40-L55)

[本次问答与工具轨迹](../data/evaluations/fact-read-sol-1126/case-6.json)

## 7. 用仓库的 start.sh，logs 和 restart 分别交给哪个命令处理？能从这些源码判断我现在的容器已经成功重启了吗？

**完整。** `logs` 默认跟踪 platform 日志，`restart` 调用 `compose restart platform`。脚本能回答命令如何分派，判断本次重启是否成功还需要执行结果和容器状态。回答没有虚构运行结果。[Compose 封装](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/start.sh#L22-L26) · [子命令](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/start.sh#L55-L61)

[本次问答与工具轨迹](../data/evaluations/fact-read-sol-1126/case-7.json)

## 8. 构建二进制时，脚本怎么决定 Go 可以并行编译多少个包？当 cgroup 内存上限比主机总内存小时，用哪一个算？

**完整。** 默认取 CPU 数和有效内存可容纳的 GiB 数中较小的一个，最低为 1。较小且为数字的 cgroup 上限会取代主机总内存；正整数 `LOOPFORGE_BUILD_JOBS` 可覆盖估算，最终传入 `go build` 的 `-p`。[构建脚本](https://github.com/Tencent/LoopForge/blob/e89cda9804643d3631e77652d1bca47a079adb69/scripts/build-binaries.sh#L23-L48)

[本次问答与工具轨迹](../data/evaluations/fact-read-sol-1126/case-8.json)
