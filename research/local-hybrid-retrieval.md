# 本地多语召回与重排

同一组可读的现行证据中，一段英文的旅行报销要求没有一个词与中文提问重合。词项检索会漏掉它。可选混合检索为这种情况提供另一条通道。它复用 FastEmbed、[多语 MiniLM](https://huggingface.co/sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2) 和 [BGE reranker](https://huggingface.co/BAAI/bge-reranker-base) 的本地 CPU 推理。没有复制上游模型或分发权重。

### 运行

在用于启动 Rail 的解释器安装 `fastembed==0.8.1`，选择已经准备好这两个模型的 FastEmbed 缓存。模型只从本地读取。工作区、接收会话与离线巩固命令见 [原文记忆使用说明](../EVIDENCE_MEMORY.md)。在该说明的 `memory-preload` 命令末尾追加 `--model-cache <缓存目录>`。定制 ONNX 部署可通过 `RAIL_DENSE_PATH`、`RAIL_CROSS_PATH` 分别指定与两个模型相符的本地模型目录。

先按任务、接收会话、来源版本、失效状态校验。对合格材料的前 4,000 字符算词项和多语余弦相似度，以倒数排名融合两路候选，用交叉编码器重排最多 32 条；在线装包依然以完整来源和 UTF-8 字节计价。重排期间发生撤回时，交付前再查一次状态。规划器的硬依赖继续由已有机制处理。默认 CLI 和 MCP 的无模型路径保持可用。没有全项目共享的私有文本向量缓存，较大工作区的离线索引和增量更新是下一步工作。

### 本机实测

六个预设问题使用同样六段英文材料。五题以中文提问，一题使用精确英文事件编号。以第一名能否定位到指定原文为准，已有词项排序命中 **1/6**，多语召回与重排命中 **6/6**。六段文本在一个很小的候选池里，这个试验不能分离向量召回和重排各自贡献，也不能说明生产任务完成率。为了评定两个部件，应固定候选 K，加入大量相似干扰项与没有答案的查询。

另一次通过真实 CLI，三段材料分别讨论差旅报销、发布与温室。查询“申请差旅报销需要提交什么凭证？”，两组各有 380 字节上限。词项模式返回空，混合模式召回 2 个候选，交付一条 93 字节英文原句，带坐标的完整 JSON 为 353 字节。另一条候选无关，此处刚好被预算排除。交叉编码得分尚未做拒答校准，放宽预算可能把无关材料一并送入模型。

```powershell
$env:RAIL_MODEL_CACHE = '<已准备好的 FastEmbed 缓存>'
python -m unittest discover -s tests -p test_local_hybrid_ranker.py -v
```

六个查询和判定目标见[用例](../tests/test_local_hybrid_ranker.py)。本轮多语测试和[六道生成任务的配对试验](memory-consolidation-pilot/REPORT.md)是两个独立实验。后者测的是默认记忆选择，未启用多语模型，不能把两组结果相加。
