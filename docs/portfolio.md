# 回答质量评测

已结束的 14 题历史实验见 [评测结果](portfolio-results.md)。

**离线核对案例。** `python -m eval.replay_quality --output data/evaluations/replay-quality.json` 读取原始历史实验；需要本机已有那两份报告。仓库另附 `eval/replay-quality-sample.json`，不依赖密钥或本机数据库。这里的“正确”要求结论与执行顺序都正确；“引用支持”要求关键说法紧邻有效来源且原文确实支持它。三个精选案例不能用于推断整体准确率；旧轨迹没有记录耗时。
