# 跨仓库复杂问答盲评 v1

用 5 个项目检查 RepoPilot 能否为初次使用者解释项目、还原一次操作、根据条件选方案、解释故障，以及在追问中继续解决原问题。每个仓库有 4 个独立首问和 1 个追问。答案允许采用不同示例、组织顺序和证据文件。主要结果按题型报告，每类分母都是 5。

| 仓库 | 固定发行版 | 四道首问所处的实际场景 | 追问承接 |
| --- | --- | --- | --- |
| helm/helm | v3.14.4 | 项目用途、一次集群安装、CI 预览与发布、同名安装失败 | 项目介绍 |
| pallets/flask | 3.0.3 | Web 框架、浏览器请求、生产服务选择、路由晚注册 | 故障解释 |
| psf/requests | v2.32.3 | HTTP 客户端、参数到响应、会话与连接、状态与 JSON | 场景选型 |
| pallets/click | 8.1.7 | 命令行工具、参数到输出、子命令设计、帮助与参数位置 | 操作链路 |
| theskumar/python-dotenv | v1.0.1 | 环境配置、文件到进程、隔离测试配置、变量展开冲突 | 故障解释 |

## 运行与分发

以下命令在项目根目录的 PowerShell 7 中执行，使用已安装本项目依赖的 Python。题面位于 `questions.json`，Git 提交位于 `repositories.json`。首次准备可把公开仓库检出到临时目录。本机本次已下载这五个版本。

```powershell
$src = Join-Path $env:TEMP 'repopilot-xqa-v1-sources'
$repos = Get-Content eval/cross_repo/repositories.json -Raw | ConvertFrom-Json -AsHashtable
foreach ($repo in $repos.Keys) {
    $dir = Join-Path $src ($repo.Split('/')[1])
    if (-not (Test-Path $dir)) {
        git clone --depth 1 --branch $repos[$repo].tag "https://github.com/$repo.git" $dir
        if ($LASTEXITCODE -ne 0) { throw "下载失败 $repo" }
    }
}
python -m eval.cross_repo.bench check $src
```

组织者先选定待比较的模型或实现。每个方案调用同一个正常问答入口 `ask_agent`，沿用该版本的提示词和校验；只给模型实际题面、仓库和本方案的对话。每份运行有 25 个回答任务，单个任务可能多次调用模型。单版本验收只运行第一份。两次比较请保持语料、上下文预算、模型参数等一致，仅改变要研究的因素。比较执行器时在各自的代码版本中运行同一套题。若比较模型，分别传入相应的 `--model`。不填时采用该环境的模型配置。

```powershell
python -m eval.cross_repo.bench run $src data/evaluations/xqa-first.jsonl
# 切换待比较的配置或实现后运行第二份
python -m eval.cross_repo.bench run $src data/evaluations/xqa-second.jsonl
python -m eval.cross_repo.bench blind data/evaluations/xqa-first.jsonl data/evaluations/xqa-second.jsonl data/evaluations/xqa-pair
```

运行时从固定 SHA 导出 Git 文件，按项目导入器筛选文本，每库上限 5,000 文件、50 MB，每文件 80 KB。两份报告必须具有相同语料指纹。每个首问使用空历史；追问收到本方案真实的父题问答。该回放测核心问答流程，使用仓库文本工具，没有注入向量索引或线上用户历史。真实网页部署若提供了这些输入，其结果应单独测量。

只向评审人发送 `xqa-pair/review/`、评分工作簿，以及需要时的逐题核对材料 `reviewer.json`。每一题单独随机决定 A/B，共 25 对，左右位置数量相差 1。即使相邻题换了位置，追问题卡中附带的历史回答始终来自同一方案。组织者单独保管 `organizer/key.json` 和原始运行报告。分发前检查正文是否主动提及模型身份。有明确身份线索时应登记破盲，不静默改写回答。

同一题可以找到另一条有充分依据的解释。裁判先读匿名回答并记录初步判断，再查证据。点击工作簿「原文」中的文件行号可打开相应提交。遇到标注本身有争议，记录替代证据，第二位评审复核，统一标准后对两份回答同时重评。

## 打分与解读

每题每份回答填写四个 0–2 分以及一句判分依据。无可交付回答或父题执行失败导致追问无法作答，四项记 0，理由记录执行失败，仍计入预定分母。对已经生成的谨慎回答，应评判它在当前证据条件下是否合理。

| 维度 | 2 分 | 1 分 | 0 分 |
| --- | --- | --- | --- |
| 事实 | 关键断言正确、条件明确 | 局部表述不准，主结论仍成立 | 核心因果、对象或适用条件错误 |
| 覆盖 | 完成用户所问，两项判据成立或有等价解释 | 回答了部分任务 | 未回答用户要解决的问题 |
| 易懂 | 新手能复述过程或采取正确下一步 | 需要少量背景，仍可用 | 堆砌定义或给出无法使用的描述 |
| 引用 | 关键断言均有就近、真正支持它的来源 | 部分缺引或范围过宽 | 无有效依据或来源与关键结论冲突 |

**内容通过**要求事实＝2、覆盖＝2、易懂≥1。**有据通过**另要求引用＝2。比如答案准确解释 HTTP 500 也可以返回合法 JSON，却漏引项目文档，内容可以通过，引用应扣分。一个引用很全、却把解析 JSON 解释成 HTTP 成功的回答，两种通过都拿不到。

工作簿中空白为待评。配对评审每人独立填写一份，分歧对照原文裁决并保留原评分。冻结最终分数后，将「打分」工作表另存为 CSV UTF-8，包含表头和全部 50 行。在组织者电脑执行：

```powershell
python -m eval.cross_repo.bench score grades.csv data/evaluations/xqa-pair/organizer/key.json
```

报告给出每个方案的文件名及按题型、仓库、全体拆分的 `content / n` 和 `supported / n`。配对计数统计只有哪一方达到有据通过，双方同结果计平。优先列出五项成绩、每个分母和代表性失误。另可汇总纯事实分为 2 的数量。单版本人工验收只用 A 行逐题打分，按相同规则汇总。工作表中的 A/B 是位置，直接合计 A 或 B 不能得出某个方案的成绩。

这批题是人工设计的能力样本，四个项目属于 Python 生态，五个追问依赖父题。用它发现退化时保留逐题证据；用于改提示词后应另选未参与调参的仓库和真实用户问题做保留测试。当前题目和判据已按固定源码核对，尚未由独立维护者复审。
