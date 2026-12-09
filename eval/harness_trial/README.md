# 独立执行器对照试验

使用与项目同源的本地镜像、固定 SDK、只读 Git 文本和单独的会话目录。生产应用继续使用原调查执行器。结论与已解盲的逐题评分分别见[结果说明](../../docs/harness-sdk-decision.zh.md)和[运行摘要](paired-results.json)。

以下命令在项目根目录的 PowerShell 7 运行。使用已配置的 DeepSeek 官方账号，实时运行消耗模型额度。先按[跨仓库题集说明](../cross_repo/README.md)准备固定 Git 快照，构建本地应用镜像。每次实验选择全新的输出目录；重跑评分时可在同一份匿名包中继续。

```powershell
$src = Join-Path $env:TEMP 'repopilot-xqa-v1-sources'
$py = '.\.venv\Scripts\python.exe'
$out = 'data/evaluations/sdk-trial'
New-Item -ItemType Directory $out
docker compose build app
docker build -t repopilot-harness-eval:0.2.3a3 -f eval/harness_trial/Dockerfile eval/harness_trial
& $py -m eval.cross_repo.bench check $src
& $py -m eval.cross_repo.bench run $src "$out/baseline.jsonl" --model deepseek-flash
& $py -m eval.harness_trial.run $src "$out/candidate.jsonl" "$out/sessions"
& $py -m eval.harness_trial.grade $src "$out/baseline.jsonl" "$out/candidate.jsonl" "$out/blind"
& $py -m eval.harness_trial.loopforge data/dynamic-pair-snapshot.db "$out/loopforge"
& $py -m eval.harness_trial.report "$out/baseline.jsonl" "$out/candidate.jsonl" "$out/sessions" "$out/loopforge" "$out/metrics.json"
& $py -m eval.harness_trial.helm $src "$out/helm-followup"
& $py -m eval.harness_trial.web_smoke "$out/http"
```

`loopforge` 只读打开提供的 SQLite 快照，先核验仓库提交、索引版本和标注原文哈希，再运行 26 道可回答开发题。候选的会话日志留在本地，计量时只读取用量与来源，不把运行日志加入待评答案。跨仓库的匿名题卡保存在 `blind/review`，判分理由保存在 `blind/grades.csv`，汇总保存在 `blind/scores.json`；对外分发匿名题卡时保留评分文件和解盲键在组织者一侧。
