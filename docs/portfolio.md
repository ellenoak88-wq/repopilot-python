# 案例回放与回答质量评测

本次 14 题配对结果及默认策略决定见 [评测结果](portfolio-results.md)。

首页的「真实案例回放」和 `/replays.html` 无需 API Key。三例是同一公开仓库的历史开发实验，不是线上统计；部分首轮候选是冻结的。展开“执行过程”和来源即可查看模型当时看到的材料。`[S1]` 等有效引用可在页内跳转。开发者持有原始报告时可运行 `python -m eval.build_replays` 重建静态页。

Wiki 默认继续向 Agent 提供文件路径。试用事实模式：在 `.env` 指定 `REPOPILOT_WIKI_EVIDENCE=1`，重启应用（Docker 用 `docker compose up -d --force-recreate`）。每次最多选一条事实；它的所有依据（最多两段）必须与当前版本源码逐行一致。已验证来源占用原有五个首轮证据位，使用当次引用编号。无有效事实时回退到导航提示。合成结论不能替代源码。

**离线核对案例。** `python -m eval.replay_quality --output data/evaluations/replay-quality.json` 读取原始历史实验；需要本机已有那两份报告。仓库另附 `eval/replay-quality-sample.json`，不依赖密钥或本机数据库。这里的“正确”要求结论与执行顺序都正确；“引用支持”要求关键说法紧邻有效来源且原文确实支持它。三个精选案例不能用于推断整体准确率；旧轨迹没有记录耗时。

**保留集配对。** 使用与 `eval/loopforge.snapshot.json` 相同的本地导入快照及已发布 Wiki：

```
python -m eval.wiki_pair --split test --output data/evaluations/wiki-pair.json
```

两组逐题共用冻结的 BM25 候选、同一模型和推理等级；每题从空会话开始，首轮均至多五条，工具轮数也相同。B 用已核验的 Wiki 原文占用最多两条，而非追加额外位置。后续补搜查询允许不同。实验检验这一路径，不外推到所有混合检索配置。报告保存快照、Wiki 哈希、用时（从冻结首轮完成后到回答结束，不含离线准备或评分）、工具调用数、回答及引用；字数和实际调用量并不强制相等。可答题按原始文本 SHA 独立计分引用黄金覆盖。答题模型不读参考答案、隐藏标注或评语。不要将保留集逐题文件提交或用于调参。

**本地盲评。** `.blind.json` 用随机编号隐藏实验组，包含题目、回答、实际引用和本地评分依据，只在本机查看。逐项标注 `correct`、`supported` 和理由；缺少足够材料时留空，不计入已评阅数。标注示例：`{"随机编号":{"correct":true,"supported":false,"reason":"结论正确，但关键条件缺少相邻引用。"}}`。导入时不访问模型：

```
python -m eval.wiki_pair --output data/evaluations/wiki-pair.json --reviews data/evaluations/local-reviews.json
```

报告将未评分、服务失败和不可答题区分开；配对得失只计两组均评阅的问题。使用已有报告路径不会覆盖新实验；新的模型实测需要另取文件名。

`--recall-only` 仅在本机评测共享 BM25 候选前 50 条和 A/B 各自前 5 条；分别报告单片段命中、前 K 联合证据覆盖、至少一组和整题找全。与答案评测使用不同的 `--output` 文件。

网络中断后，在相同命令增加 `--resume`。核对语料、Wiki 与参数指纹后，只补缺失的题/组；上轮失败记录保留在 `priorErrors`，不覆盖成功答案。
