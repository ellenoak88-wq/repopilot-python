# 仓库问答检索可复用的方法

对 RepoPilot 的中文问题，最容易隔离验证的是路径、符号名和正文的词项权重。在同一份仓库快照、相同问题和相同证据预算上比较，能直接观察把符号命中提前是否让模型读到更多相关行。没有英文标识符的中文问题应单独统计，它们更能检验跨语言检索能力。

| 实现与许可 | 作者实际测量的任务 | 可迁移到 RepoPilot 的部分 |
| --- | --- | --- |
| SWE-bench，仓库代码 MIT | 用 issue 描述查询其 base commit，Pyserini/Lucene 返回前 20 个文件。脚本支持路径加全文、路径加文档等表示，并排除测试文件。完整基准以测试判定 issue 是否解决。 | 作为文件级词法基线，再从入选文件挑行。若本地题目需要测试文件作证，应把测试纳入候选，并标注实现差异。[检索代码](https://github.com/SWE-bench/SWE-bench/blob/main/swebench/inference/make_datasets/bm25_retrieval.py) · [基准与许可](https://github.com/SWE-bench/SWE-bench) |
| Agentless，MIT | 先定位文件，再定位类或函数，最后定位编辑行。作者报告的 50.8% 是 Claude 3.5 Sonnet 在 SWE-bench Verified 上的完整修复率，包含补丁生成和验证。 | 复用候选文件的结构摘要，帮助选择下一处要读的定义。官方 Python 实现用 LibCST 保留类、函数签名及可选赋值，压缩函数体。回答运行时行为仍需回读原文。[定位代码](https://github.com/OpenAutoCoder/Agentless/blob/main/agentless/fl/FL.py) · [压缩代码](https://github.com/OpenAutoCoder/Agentless/blob/main/agentless/util/compress_file.py) · [成绩与许可](https://github.com/OpenAutoCoder/Agentless) |
| SWE-agent，MIT | 维护版 ACI 提供目录搜索和文件内搜索。目录搜索先汇总命中文件，模型随后打开候选。官方说明评估的是代理完成任务的表现。 | 有确切报错、函数名或配置键时，可保留按字面搜索作为对照，观察先读文件列表能否省下材料预算。[工具设计](https://swe-agent.com/latest/background/aci/) · [搜索命令实现示例](https://swe-agent.com/latest/usage/coding_challenges/) · [许可](https://github.com/SWE-agent/SWE-agent/blob/main/LICENSE) |
| RepoCoder，Microsoft CodeT，MIT | RepoEval 使用行、API 调用和函数体补全任务。公开脚本计算精确匹配和编辑相似度，函数执行评测依赖未公开的库。 | 作者用首轮生成的候选补全发起第二次检索。对仓库问答可实验只提取有源码依据的候选标识符，补查其定义或调用处，并记录第二轮引入的错误证据。[官方流水线、指标与许可](https://github.com/microsoft/CodeT/tree/main/RepoCoder) |
| CodeRankEmbed，模型卡标注 MIT | 137M 参数的双编码器，模型卡报告 CSN 的 MRR 为 77.9，CoIR 的 nDCG@10 为 60.1，均沿用作者表格刻度。查询端需要指定英文任务前缀，代码端直接编码。 | 可作为自然语言到代码的向量对照。分别保留中文原问和可复现的英文改写结果，记录改写调用开销；这些公开聚合成绩未给出本项目中文提问的表现。[作者模型卡、用法与评测入口](https://huggingface.co/nomic-ai/CodeRankEmbed) |

## 本地可运行的词法对照

SQLite 将核心代码置于公有领域。若 Python 所链接的 SQLite 支持 FTS5，可对相同代码块建三列全文索引。下面的 2、4、1 是用于一次受控比较的示例权重。FTS5 将权重按建表列顺序用于匹配词频，遗漏的列默认权重为 1。匹配越好，数值越小，应升序取前列。[FTS5 的 BM25 定义](https://sqlite.org/fts5.html#the_bm25_function) · [SQLite 版权声明](https://sqlite.org/copyright.html)

```sql
CREATE VIRTUAL TABLE chunks USING fts5(path, symbol, body);
SELECT rowid FROM chunks WHERE chunks MATCH ?
ORDER BY bm25(chunks, 2.0, 4.0, 1.0), rowid LIMIT ?;
```

纯词法匹配需要中英文侧共享词项。对照时应固定两端的预处理，保留路径、完整标识符和拆分后的标识符。若使用 FTS5 的 trigram，它在 MATCH 查询中无法命中少于三个 Unicode 字符的独立片段，例如“缓存”。这种题目应单列，并记录可检索的英文线索从何而来。[FTS5 分词说明](https://sqlite.org/fts5.html#the_trigram_tokenizer)

本地比较建议固定查询、候选块、每题返回数和证据 token 上限，逐题记录所需证据组的新增与丢失、全组齐全的题数和实际耗时。目录或签名命中只能证明找对候选；评分还要检查截取给模型的原文行是否覆盖证据组。在相同回答模型下可另计实际引用覆盖率。这样能区分首轮召回、证据截取和最终引用三个环节。

## LoopForge 配对复测

用 SWE-bench 的文件定位思路做了一个 FTS5 适配版本。先用路径和全文选 20 个文件，保留测试文件，然后用与等权 FTS5 对照相同的片段排名填充候选。路径、符号、正文加权采用 2、4、1。代码向量直接使用 Semble 所用的 potion-code-16M-v2 官方权重及 Model2Vec 0.10.0 推理实现。这只检验 Semble 的向量组件。融合使用项目现有的等权 RRF，每路最多 150 条，常数 60。[模型卡](https://huggingface.co/minishlab/potion-code-16M-v2) · [推理代码](https://github.com/MinishLab/model2vec)

冻结仓库提交 `e89cda9804643d3631e77652d1bca47a079adb69`、26 道可答中文开发题、42 个证据组，以及 gpt-5.4-mini 保存的首轮来源、缺失事实和补搜决定。每路原始输入是同一条中文问题加缺失事实，词法分支沿用项目的固定扩词。每个文件按现有规则切片，共 2,828 个文件、30,469 个片段。前 5、前 50 按候选原文计覆盖；最终可见按实际传给回答模型的原文行计覆盖。匹配要求同一来源路径、连续行、内容哈希一致，允许多条来源拼齐一组。每段最多 370 token，整题证据最多 3,600 token，首轮后最多追加 8 段。当前策略只在 10 题上触发最后一次回退，所有题均计入分母。复测复用模型决策，新增模型 API 调用为零。

在已备好上述快照、本地 SQLite 索引及冻结评测报告的开发环境中，给实验环境安装 `model2vec==0.10.0` 和 `tiktoken`，将模型卡所列权重和 tokenizer 下载到 `data/models/potion-code-e9d2a44`，使用模型修订 `e9d2a44ca6a05ac6685f3b23709ea57eb7352d5b`。从项目根目录运行 `python -m eval.public_retrievers`。逐题候选、证据行号、标注覆盖和 token 数保存在 `data/evaluations/loopforge-dev-public-retrievers.json`。脚本先校验数据和权重哈希，再逐题断言复现原 BM25 的最终材料。

### 结果

| 补搜方法 | 独立前 5 覆盖组 /42 | 独立前 50 覆盖组 /42 | 计入等价证据的前 50 /42 | 最终可见组 /42 | 单段找全组 /42 | 最终证据齐全题 /26 | 材料 token 总数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Agent 按缺失事实规划 grep 追搜（原始对照） | — | — | — | 22 | 22 | 13 | 79,073 |
| 上述流程加条件 BM25 回退（替换回退检索器的对照） | 3 | 3 | 4 | 23 | 23 | 14 | 79,007 |
| FTS5 等权 | 3 | 3 | 4 | 23 | 23 | 14 | 79,005 |
| FTS5 字段加权 | 3 | 3 | 4 | 23 | 23 | 14 | 78,963 |
| 先选 20 个文件，再在入选文件内取片段 | 2 | 2 | 3 | 23 | 23 | 14 | 79,007 |
| potion 代码向量 | 1 | 1 | 1 | 22 | 22 | 13 | 78,767 |
| BM25 与 potion 等权 RRF | 1 | 3 | 4 | 22 | 22 | 13 | 79,048 |

前 5 和前 50 列单独评估回退检索器，最终可见列计入首轮和 grep 结果。按同一份冻结记录，原始 grep 追搜覆盖 22/42 组，加条件 BM25 回退覆盖 23/42 组；实际回答引用覆盖分别为 20/42 和 21/42。该回放固定搜索次数与位置，当前应用的默认聊天接口另有分组首检和模型选工具的执行路径。

逐题相对带条件 BM25 回退的实验组，两种 FTS5 和文件优先均新增 0 组、丢失 0 组。纯向量和 RRF 均新增 0 组、丢失 LF-036 的第 1 组。该题询问带临时数据库的端到端验收，基线材料包含 `e2e/README.md` 第 17 行的 `local.sh`、临时 MySQL 和运行后清理说明。RRF 在候选前 50 仍然找到该组，在最终阅读位置里丢失。将此前已经逐行验证的 7 个等价标注加入评分，所有方法的最终可见结果维持表中数值。本轮仅重放开发集检索和材料裁剪，答案生成及其引用需要另测。

16 道未触发回退的题共需 27 组、已见 20 组，余下 7 组分布在 LF-012、LF-017、LF-032、LF-037。固定这个触发决定，任何仅替换回退检索器的方案，最多只能覆盖 35/42。LF-017 的 BM25 第 2 条命中 `internal/httpapi/assistant_workspace_open.go` 第 23–31 行，包含已核验的第 25–26 行，由于规划器已停止，该段未被交给模型。可在一个独立实验里用“每个子问题都能对应到一处支持行”检验停止条件，并给缺少支持的事实分配一次定位读取。用未参与调参的题决定是否采用。
