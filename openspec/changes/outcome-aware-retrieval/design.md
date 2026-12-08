## Context

授权任务可以构造查询改写、融合稠密与稀疏检索、扩展时序邻居。所有者可冻结图训练残差路由，或冻结路由根据最终曝光和结果更新图、效用与元数据。


CoEvo-Mem 的稠密与稀疏路由交替接收结果反馈和更新记忆效用。2026-12-08 核查作者 v2 与公开仓库搜索，未确认官方实现。按论文机制在现有离线索引上独立实现有界适配。[原文及算法](https://arxiv.org/html/2608.01739v2)

## CoEvo-Mem 的执行路径

`memory-coevo begin` 固定实际曝光与采样值。`finish` 在租约、待办回执与图版本匹配时提交阶段更新和完整轨迹。`context.memory_preload` 的 `coevo` 策略使用确定性均值，在最终读取时再次过滤撤回、过期以及缺失依赖的来源。训练与读取使用同一个内核。实现与宿主输入见 [CoEvo-Mem 任务记忆](../../../COEVO_MEMORY.md)。

## Decisions

memory-consolidate 是记忆更新边界，把精确版本的已归因成功和失败固化为记忆效用。宿主可以在送达回执上登记实际使用的 lexical 或 semantic 路线；从已归因结果估计路线权重。在此基础上组合查询匹配分和有界记忆效用。保持原查询排除无关记录、重新核对原文和预算的约束。缺少本地模型时使用词项检索。沿用分支现有排序作为默认值。

下一任务通过源 owner 的定向授权读取历史任务，不复制源文。绑定四项 scope，调用者只能在同一 tenant/project/branch 指定任务名。从数据库当前授权和活动版本生成结果，返回 source_task。撤权在下一次请求生效。

## 数据与实现出处

作者于 2026-12-02 修订论文。社区另有 CoEvoMemAgent，代码用任务轴和工具签名区分经验，本次实现采用本项目实际的任务授权和回执。[第三方实现](https://github.com/daiwk/auto-research/blob/179dee88ecaa0ea06272a2f7825d968d459deead/src/auto_research/agent_research/method_families/rl.py) · [复现范围](https://daiwk.github.io/auto-research/agent-research/2608.01739-coevo-mem/README-en/)

查询按编号与一般文本分类，路线权重采用有先验的成功率。库更新阶段沿同一次送达中已证实的共同使用关系传递四分之一反馈权重。项目使用现有可选本地混合重排器和词项检索。论文的冻结 LLM 改写、Beta 策略梯度和稠密、稀疏、时间三类图边属于上游实验配置，本地策略实现上述可离线运行的对应机制。

## Verification

本机以真实 SQLite、授权读取接口及本地多语模型执行[配对评估](../../../research/memory-consolidation-pilot/second-pass/outcome_replay.py)。从 16 个开发问题产生 21 条有归因的合成反馈，随后移出开发文档，用另一任务读取全新的留出文档。既有阈值 −1 下，两个策略在 8 道可回答问题上首位正确均为 8/8，在 8 道无答案问题中正确留空均为 6/8。油画超时照明罚款和节目单重印成本两题均误取相关条款。开发与评估问题、标准答案沿用项目原有拆分，没有在留出题上调参。此结果支持保留默认排序。复跑时设置现有的 RAIL_DENSE_PATH、RAIL_CROSS_PATH 并传入本地 --model-cache。

功能用例覆盖排名随反馈和重建变化、无观测来源的对照、跨任务授权和撤权。已有读工具的默认行为保留。独立校准集上的性能收益需要额外测量。本增量沿用项目既有的十一项适用性评估。采用 A2ABreak v1.0 的「工程解决方案」「验收办法」：[A2AB-03 上下文归属与跨租户隔离](memory://main/engineering/security/a2abreak/solutions/a2-ab-03-上下文归属与跨租户隔离)、[A2AB-06 并发状态版本与审批绑定](memory://main/engineering/security/a2abreak/solutions/a2-ab-06-并发状态版本与审批绑定)、[A2AB-08 结构化授权请求与权限不放大](memory://main/engineering/security/a2abreak/solutions/a2-ab-08-结构化授权请求与权限不放大)。其余方案涉及技能委派、Card、多跳身份、SSE、分块传输、Webhook、委派环路或中断租约，本次沿用现有边界。
