## Context
基线取自已有证据记忆分支 feat/evidence-memory-consolidation。联合检索已有 task、events、memory 三个来源和独立的范围约束。
## Goals / Non-Goals
覆盖新增和早期材料，保留任务范围、原文定位、时间精度和版本。派生检索键仅用于召回。组织规则的审批仍由 Bridge 负责。
## Decisions
1. LongMemEval 按 turn/session 建索引，扩展事实、关键词、摘要和时间事件。保留源位置；同一修订的重试只产生一份索引，新版生效后旧键不得泄漏。参考 https://github.com/xiaowu0162/LongMemEval/tree/9e0b455f4ef0e2ab8f2e582289761153549043fc/src/index_expansion 。
2. 按 MemRetriever 论文三类动作执行批量探索、单线补查和证据去噪。每轮复用宿主的范围、限制和版本确认。控制轮数、重复查询及交付字节。论文附录 https://arxiv.org/html/2609.11951v1 。作者关联的 MemOS 仓库尚未确认发布对应权重。
3. Sufficient Context 判定原问题和实际交付的证据。保留引用，先裁剪再判断。模型未知返回或证据不足均不能报告成功。判定器参考 https://github.com/hljoren/sufficientcontext/tree/801b465eb3be5bf5216fbe3301e61daee85ff99c 。
4. 评测使用 LongMemEval 的问题、时间、历史和标注分离接口；检索不接触答案或金标准 session。分别报告来源召回、回答质量及无答案实例。
## Risks / Trade-offs
模型推理增加成本；由宿主显式配置模型，查询不得指定远程端点。可追溯引用约束裁剪和去重。模型替代实现的跑分必须标明配置。
## Migration Plan
旧式查询保留兼容入口。扩展索引逐步回填，版本变动时使旧键失效。
