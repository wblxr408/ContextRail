# CoEvo-Mem 任务记忆

任务所有者通过 `contextrail memory-coevo` 写入经验。只读会话和 MCP 客户端通过 `context.memory_preload` 读取。每个任务分别保存检索网络、记忆图和未完成的交互。另一任务读取同一来源需要已有的 `memory-share grant` 授权，回包保留原始来源坐标和衍生经验。

下面的 PowerShell 示例使用已初始化项目的所有者会话和当前租约。将工作区、会话及 epoch 换成项目的值。

```powershell
$ownerArgs = @('--workspace', '.', '--session', 'owner', '--epoch', '0')
'{"event":"invoice-1","query":"缺少发票时怎样处理"}' | contextrail memory-coevo begin @ownerArgs
'{"event":"invoice-1","answer":"财务退回，要求补齐发票","turns":[{"role":"tool","content":"发票缺失"}],"reward":0,"success":false}' | contextrail memory-coevo finish @ownerArgs
contextrail memory-coevo advance @ownerArgs
contextrail memory-preload --workspace . --session owner --policy coevo --query "报销被退回"
```

`begin` 返回实际曝光的记忆、来源及命中渠道。宿主把这些记忆交给当前任务，然后把结果交给 `finish`。记忆阶段会在同一事务中登记轨迹、生成有原文定位的记忆、分配效用并更新图。已有合格原文时可传 `item_id`。路由阶段只根据本次采样及实际结果训练路由。重复提交相同的终局只产生一次更新。可用 `cancel` 取消未完成的 event。

空图库先执行记忆阶段。`advance` 刷新剩余梯度并切换阶段。`history` 接收按时间排列的 `pairs`，每项有 `user`、`assistant`，可选原文 `item_id`。传 `fixed: true` 冻结历史图，只训练路由。`status` 返回当前阶段、图规模、边与优化器步数。`configure` 的 `minimum`、`threshold`、`budget` 分别控制每渠道修复的最少曝光次数、成功率阈值及每条记忆的修复次数。

宿主可配置 OpenAI 兼容的 `CONTEXTRAIL_COEVO_MODEL_URL`、`CONTEXTRAIL_COEVO_MODEL`、`CONTEXTRAIL_COEVO_KEY` 和 `CONTEXTRAIL_COEVO_EMBEDDING_MODEL`。路由和记忆可以分别使用 `CONTEXTRAIL_COEVO_ROUTE_MODEL`、`CONTEXTRAIL_COEVO_MEMORY_MODEL`。配置后，系统调用模型进行查询改写、记忆提炼、时间关系判断、效用归因和修复。宿主也可以提交结构化的 `route`、`metadata`、`previous`、`utilities` 和 `repairs`。缺少改写时使用原查询与均匀先验，缺少嵌入模型时使用本地特征哈希，缺少完整归因时跳过该次 TD 更新。任务回答、评分及终局成功标志来自实际宿主。

算法实现对应附录 A 的 SR-QR、Beta 采样、带 KL 项的残差路由、AdamW、BM25 与稠密多改写融合、时序扩展、关联信用传播和按渠道修复。算法细节及参数见[作者论文及附录](https://arxiv.org/html/2608.01739v2)。
