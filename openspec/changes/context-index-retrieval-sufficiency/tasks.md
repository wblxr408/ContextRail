## 1. 来源和索引
- [x] 1.1 实现带版本的扩展索引、新增与回填及时间检索。
## 2. 证据检索与判定
- [x] 2.1 通过宿主入口对多轮查询、过滤与停止实行预算限制。
- [x] 2.2 用实际交付的证据判断充分性并回传未解决的缺口。
## 3. 验收
- [x] 3.1 实现 LongMemEval 检索和问答评测并验证实际消费入口。
- [x] 3.2 记录上游版本、模型配置与验收结果。

## 验收记录

1. 已通过 ContextTools 的实际 context.query 入口验证扩展词命中、替换后的索引失效、判定期间来源修订，以及长文本证据的 UTF-8 字节定位。
2. 使用 deepseek-chat 在公开 LongMemEval oracle 第 237 号索引（question_id 1903aded）运行建库、检索、生成与官方评分提示。一次查询找到标注会话，回答 Transcriptionist，评分通过。这是链路验收数据，未运行完整数据集。
3. 使用同一模型和合成项目 Quartz、Onyx 验证现状说明与创立决定冲突。原始会议记录存在时指向 minutes；用撤回声明替换记录后，四轮仍找不到依据时返回 insufficient。
4. LongMemEval 固定在 9e0b455f，Sufficient Context 参考 801b465e 公布的判定方法，MemRetriever 按论文 v1 的检索协议适配。当前运行模型为兼容端点，未验证作者的 4B-RL 权重。运行设置与数据范围见 QUERY_USE.md。
