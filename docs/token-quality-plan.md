# ContextRail：Token、质量与性能优化

状态：执行中。2026-11-30。对应 Context Bridge 的独立计划位于其任务分支 `docs/token-quality-plan.md`。

## 目标与约束

优先保持任务正确性和硬约束，再降低每个成功任务的总 token 与端到端延迟。保留精确原文、版本、范围、租户/任务隔离和可回读性。UTF-8 字节预算不冒充模型 token；没有 provider usage 的地方标记未知。Windows Codex/Claude 自用是验收入口。直接编辑，不创建 OpenSpec 文件。

源码基线为 `b4d6e124`，任务分支为 `codex/token-quality-optimization`。该基线已整合回读热度、原生传输及计费改进。运行中的 MCP entry 仍从 `D:/ContextRail` 导入，主目录停在 `c6a05a02` 且有大量未提交工作；不能直接覆盖。已保存的 ContextRail 云环境当前 `runnable=false`，本阶段实际执行在 Windows 独立工作树。源码验证不等于部署已生效。

## 当前证据与原因

1. `ContextController.observe_tool_result` 把成功读取的字节范围扩大为整页，并持续固定在后续请求；小片段的恢复可能触发预算失败。优先修复范围保持、依赖和生命周期。
2. 现有 `ChunkedEvidenceSelector` 能按查询选结构块，但历史评估入口按时间序列固定装载；没有查询时模型可能直接错误作答。接入现有选材能力，区分“找到了候选”和“读到了证据”。
3. 冷索引、tool schema、query/get 多轮、重复注入及失败重试也消耗 token。只记录 packet bytes 会高估收益。先补完整分母，再决定压缩策略。
4. 编译器每尝试一个候选便重新渲染整包；联合查询会等待慢记忆源。先处理请求链路，再优化已经较快的本地存储路径。
5. 保留做得好的部分：不可变版本、硬约束显式失败、精确引用、原子依赖组、稳定缓存前缀、可撤销规则和已有读热度。完整性保护不能作为性能优化被移除。

历史结果只能限定使用：2026-11-14 的 24 题、72 次答案中，SDK Rail 输入 token 相对全文减少 74.1%/86.4%；这不是原生客户端整体收益，且存在选题与评分局限。单次原生强制 Rail 试验输入从 65,213 增至 143,743，说明调用路径和额外轮次可能盖过裁剪收益。此前同机合成存储查询快，不能推出真实模型任务更快。

## 实施顺序与设计

| 阶段 | 任务 | 设计与完成条件 |
| --- | --- | --- |
| P0 R01 | 版本收敛 | 记录根目录、集成分支、服务入口及唯一改动；独立分支开发，部署前做语义差异审查，保留可回退入口。 |
| P0 R02 | 总成本账本 | 统一 task/request/tool/recovery/summary/retry；分别保存 input/cached/output、错误和未知项；按成功任务计总成本，失败也计入。 |
| P0 R03 | 查询选材 | 复用 ChunkedEvidenceSelector：硬约束 > 请求与依赖 > 查询相关 > 读热度；给出缺失证据与精确范围，避免只靠时间优先级。 |
| P0 R04 | 范围恢复 | 仅接受当前快照同版本的包含范围；重叠范围去重，不扩大为整页。硬要求和依赖组仍原子保留；可选回读默认两轮未使用后变冷。 |
| P1 R05 | 少一次往返 | query 可返回有预算的正文和精确引用；默认紧凑视图，解释按需；复用 batch/extract，省去重复 get。 |
| P1 R06 | 路由和隔离慢源 | 已知小文件直接有界读取；未知、多版本、大结果才进入 Rail。查询源显式可选，慢源有总期限且不阻塞已完成结果。 |
| P1 R07 | 编译与协议开销 | 增量字节计算/渲染，保持精确预算和稳定前缀；日常工具 profile 与完整兼容 profile 分开。 |
| P2 R08 | 历史治理 | SDK 优先遮蔽旧工具正文并保留原文引用；仅在净收益为正时摘要。原生客户端仅使用真实支持的请求控制能力。 |

依赖顺序：R01 → R04 → R03/R02 → R05/R06 → R07 → R08。与 Bridge 共用成本口径、真实任务和范围隔离规则，不新增守护进程或默认记忆库。

初始原生 packet 预算候选 20 KiB；已有任务最小需求约 16,244 bytes，不能把 8 KiB 当普适值。必须部分溢出时明确失败，不静默裁掉硬约束。

## 研究与开源复用

- [LongMemEval，ICLR 2025 §5.2](https://proceedings.iclr.cc/paper_files/paper/2025/file/d813d324dbf0598bbdc9c8e79740ed01-Paper-Conference.pdf)：原文保留、检索键扩展、时间信息和检索/阅读分离。事实抽取不能取代全部原文。
- [LongLLMLingua，ACL 2024](https://aclanthology.org/2024.acl-long.91/)：查询相关的粗到细选材与顺序。先复用本地确定性选择，不默认添加模型调用。
- [LLMLingua2，Findings ACL 2024](https://aclanthology.org/2024.findings-acl.57/)：编码器压缩作为 R08 可选候选，必须比较模型成本和约束保真。
- [Complexity Trap，NeurIPS 2025 DL4Code Workshop](https://github.com/JetBrains-Research/the-complexity-trap/blob/main/sweagent/agent/history_processors.py)：采用旧观察遮蔽对照；它不是 NeurIPS 主会论文，也不是摘要普遍无效的证明。
- [context-mode 选材](https://github.com/mksglu/context-mode/blob/main/src/core/index/select.ts)与[压缩渲染](https://github.com/mksglu/context-mode/blob/main/src/core/compaction/render.ts)：完整块、预算、源顺序和引用的设计可借鉴。其 ELv2 是 source-available 授权，迁移代码前单独核对许可，不冒称宽松开源。

## 安全与验收

应用 A2AB 基线 v1.0（来源已核对的方案，仍须项目验证），引用各笔记的“工程解决方案”“验收办法”：

- A2AB-03《上下文归属与跨租户隔离》：范围检查、缓存键和返回正文前的 scope/version 检查；验证越界、旧版本和跨任务拒绝。
- A2AB-06《并发状态版本与审批绑定》：expected revision、CAS、幂等交付；验证重试只有一次业务效果。
- A2AB-10《委派环路检测与全链预算》：请求、重试、工具、模型和摘要共享总期限及预算；验证超预算不继续隐式扩展。
- A2AB-11《中断任务租约与有界资源回收》：取消、租约和资源释放；验证中断后没有长期锁或后台无界工作。

本次为现有本地系统的增量优化；沿用此前 11 项评估。未新增 agent card、远程 SSE、webhook 或多跳委派，因此相关方案没有新增实施点。现有原文完整性校验保留，不以测试哈希替代行为验收。

所有可执行改动先用真实消费者输入记录 RED，再实现 GREEN，运行受影响功能检查及适用构建检查。禁止烟雾、文件存在/导入/启动探针、哈希比较、措辞检查和镜像实现测试。

目标而非已达到结果：每项目 12 个固定真实场景，旧/新各 3 次；旧 24 题仅作诊断，开发与保留任务分开。原先正确任务不能新增失败，硬约束覆盖 100%，错 scope/版本/重复业务效果为 0。证据密集原生任务总 token/成功任务减少至少 25%；小任务不增加模型轮次；整体任务 P95 不超过基线 1.1 倍。记录所有失败与重试，区分 bytes、provider tokens 和缓存命中。

## 发布边界

每一项分别记录实现、功能证据、部署和实测收益。未启用的代码不标为已上线；实际原生/模型验收缺失时明确保留差项。通过可回退版本入口部署，不覆盖主目录未提交工作。下一步和证据见 [TODO](token-quality-todo.md)。
