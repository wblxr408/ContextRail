# ContextRail 应该在本次任务里读什么

调研日期为 2026-12-03。代码依据是 [ContextRail 主线提交 0ea94749](https://github.com/wblxr408/ContextRail/tree/0ea947498d0eec0ad80b2edfe4060e97a55f267c)。以下“建议”和实验设计均不代表已经取得模型效果。首批实现另见分支内的 EVIDENCE_MEMORY.md。

## 先补哪些缺口

| 已有基础 | 缺口及后果 | 下一个可独立验证的改动 |
|---|---|---|
| [语义规划器](https://github.com/wblxr408/ContextRail/blob/0ea947498d0eec0ad80b2edfe4060e97a55f267c/contextrail/semantic.py) 已有分析器、排序器接口、结构分块、依赖闭包。默认 LexicalCohesionRanker 仍按词项和结构标签打分。 | 同义改写、中文简称与英语符号之间的召回未得到证明。结构依赖完整也不代表找到语义上正确的根材料。 | 保留精确标识符通道，引入双编码召回。在同样前 K 条候选内比较正确来源召回率，分开报跨语言和精确命名题。 |
| [Store](https://github.com/wblxr408/ContextRail/blob/0ea947498d0eec0ad80b2edfe4060e97a55f267c/contextrail/store.py) 保存版本、出处、active/superseded/archived；[派生摘要](https://github.com/wblxr408/ContextRail/blob/0ea947498d0eec0ad80b2edfe4060e97a55f267c/contextrail/derivation.py) 可回看来源。 | 有出处不等于转述受到出处支持。曾经适用的句子也会在新会话里过期。 | 离线核对原文并保留字节范围，加载时检查当前状态及源版本，过期后重新巩固。将成功和拒收作为可观察事件。 |
| 现有[分层简报](https://github.com/wblxr408/ContextRail/blob/0ea947498d0eec0ad80b2edfe4060e97a55f267c/contextrail/layered.py)、材料预算和来源恢复已存在。 | 启动时放哪些记忆、压缩后保留哪些例外、检索不足时何时放弃，需要独立选择、单独测量。 | 先做按任务词项、来源资格与真实字节成本选材；再在相同候选池测试重排、必要证据组、可放弃注入。 |
| [现有消融](https://github.com/wblxr408/ContextRail/blob/0ea947498d0eec0ad80b2edfe4060e97a55f267c/contextrail/evaluation/semantic_ablation.py) 比较 C0/C1/C2 是否交付整组材料。 | 三个构造场景是机制测试，没有固定模型下的任务完成率，输出字节数也不等于模型输入 token 数。 | 同一任务配对运行，分别报告应交材料找到了多少、完整传了多少、模型做对多少，另记离线建设成本。 |

## 十篇正式顶会论文与接入位置

以 ACL Anthology、ICLR 和 NeurIPS 正式论文集为主要核验入口，按 dense retrieval、listwise reranking、context compression、sufficient context、agent memory、experience following、long-term interactive memory、memory evolution 等检索词交叉查找；另搜索 2026 年 ACL、EMNLP、ICLR、ICML、SIGIR 及代码任务评测。纳入与现有接口能衔接、能给出对照实验的主会论文。Findings、workshop、预印本、产品文章不占十个名额。以下为按工程目的选出的十篇，不保证涵盖全部相关论文。

| # | 论文与会议原文 | 可取的方法与接入位置 | 对照、指标与适用边界 |
|---|---|---|---|
| R1 | [Dense Passage Retrieval for Open-Domain Question Answering](https://aclanthology.org/2020.emnlp-main.550/)，EMNLP 2020 | 双编码器分别表示任务与证据片段；在语义规划器前并联向量与词项召回，两路汇合后按同一来源坐标去重。 | 固定总候选 K 与语料版本，对比纯词项、纯向量、混合的 Recall@K、索引大小及 P95。原文开放域问答的数值不能转用到本仓中文代码任务。 |
| R2 | [Is ChatGPT Good at Search? Investigating Large Language Models as Re-Ranking Agents](https://aclanthology.org/2023.emnlp-main.923/)，EMNLP 2023 | 对已有的小候选集作列表重排。SemanticRanker 接受排序结果，关键标识符与必须读的来源仍由规划器保留。 | 冻结候选集合，对比现有排序与列表重排的 nDCG@5、有效证据前排率；重排模型调用单列成本并做候选顺序互换。排序器不能找回漏召回的材料。 |
| R3 | [RECOMP: Improving Retrieval-Augmented LMs with Context Compression and Selective Augmentation](https://proceedings.iclr.cc/paper_files/paper/2024/hash/bda88ed2892f5e61c9a9bf215c566913-Abstract-Conference.html)，ICLR 2024 | 抽取式、生成式压缩与无用材料可返回空。先在简报层实现原句抽取，必要条件与例外原子交付。 | 对比原文、抽取及可空增强；同预算测正确执行率、例外遗失率、字节和 token。生成式改写的忠实性需要独立核查。 |
| R4 | [HippoRAG: Neurobiologically Inspired Long-Term Memory for Large Language Models](https://papers.nips.cc/paper/2024/hash/6ddc001d07ca4f319af96a3024f6dbd1-Abstract-Conference.html)，NeurIPS 2024 | 通过实体与关系建图，用个性化 PageRank 找跨段证据。在 EvidenceRelation 增加候选扩展路径，让用户确认的硬依赖继续有单独语义。 | 在相同预算比较稀疏、向量、加图三组的双跳证据齐全率；单列错误边、构图调用与维护成本。图相关性不能决定哪个版本生效。 |
| R5 | [A-Mem: Agentic Memory for LLM Agents](https://proceedings.neurips.cc/paper_files/paper/2025/hash/19909c36f51abc4856b4560aff3d36d6-Abstract-Conference.html)，NeurIPS 2025 | 新笔记可带标签、上下文和相关笔记链接，也可带动旧笔记演化；给派生页记来源与反向链接，作为离线刷新候选。 | 相同原始记录比较扁平笔记和带链接笔记的证据命中、错误关联及更新成本。新增链接只能提示复核。 |
| R6 | [LongMemEval: Benchmarking Chat Assistants on Long-Term Interactive Memory](https://proceedings.iclr.cc/paper_files/paper/2025/hash/d813d324dbf0598bbdc9c8e79740ed01-Abstract-Conference.html)，ICLR 2025 | 将抽取、跨会话、时间推理、更新与拒答题型移植到本地工程会话，为每条问题标注在作答时有效的要求与依据。 | 配对报告最新要求遵从率、拒答准确率；冻结查询时刻，隔离未来会话。聊天问答通过与代码任务完成分别计分。 |
| R7 | [Sufficient Context: A New Lens on Retrieval Augmented Generation Systems](https://proceedings.iclr.cc/paper_files/paper/2025/hash/33dffa2e3d2ab74a783d1a8c292f66d9-Abstract-Conference.html)，ICLR 2025 | 区分“材料足够而答错”和“材料不足”；给依赖组标注回答所需最小证据，记录是否成功传给模型。 | 对比有无充分性判断的补检与拒答，按充分/不足分层报告正确率和错误自信率。金标由独立人员标注或用可执行任务约束验证。 |
| R8 | [How Memory Management Impacts LLM Agents: An Empirical Study of Experience-Following Behavior](https://aclanthology.org/2026.acl-long.27/)，ACL 2026 长文 | 检验相似经验被跟随、错误经验被重复的现象；在候选池加入内容相似但旧版本或场景不同的经验，保留错误传播轨迹。 | 对照无记忆、保留全部、按出处及生命周期筛选。分别测旧规则执行率、正确经验误删率；仅因一次失败不能断言某条记忆是原因。 |
| R9 | [TAME: A Trustworthy Test-Time Evolution of Agent Memory with Systematic Benchmarking](https://aclanthology.org/2026.emnlp-main.2100/)，EMNLP 2026 主会 | 区分经验使用者与评价者。后续给使用记录分配结果、来源和是否可归因标记，让评价者只能提出修订并保留旧版。 | 对照无反馈、只记录成功率、独立评价的后续任务表现与错删率；真实任务缺少可核对结果时记为未知，不将整轮成功平均记给每条材料。 |
| R10 | [AMemGym: Interactive Memory Benchmarking for Assistants in Long-Horizon Conversations](https://proceedings.iclr.cc/paper_files/paper/2026/hash/0856bc553d3e3b9827e5140d0ad3bf8d-Abstract-Conference.html)，ICLR 2026 | 在多轮互动里评记忆；为现有离线消融补充“助手请求材料—用户纠正—新会话接手—实际交付”的任务链。 | 用同一环境种子与模型配对，比较任务完成、额外询问次数、累计 token；模拟用户结果与真实工程用户结果分栏。 |

另有 [ContextBench](https://contextbench.github.io/) 提供带人工核对的代码上下文及任务表现、召回、效率度量，可单独使用其标注，避免把补丁正确和找对源码混为一个数。其项目页面链接预印本，本表未以该项目充作正式主会论文。[Memora](https://aclanthology.org/2026.findings-acl.1337/) 可补充频繁更新与遗忘的压力样本，发表在 Findings。

## 图中 Claude 到底做了什么

图来自 Anthropic 于 2026-11-06 发布的 [The components of agent memory](https://www.anthropic.com/research/components-of-agent-memory)。图中自下而上是可搜索的逐次记录、会话笔记、维基等派生表示和新会话启动时提供的材料。作者探索在会话间核查旧记录、修订笔记、调整下次加载内容。文章举例包括 Managed Agents，文中还单独列出 [dreaming 工作流示例](https://platform.claude.com/cookbook/managed-agents-cma-dreaming-with-a-dynamic-workflow)。日志证明当时记录了什么，日志中的主张仍可有错。

[Claude Code 产品文档](https://code.claude.com/docs/en/memory#how-it-works) 明确记载了项目自动记忆目录、会话中写笔记和按需读主题文件，自动记忆开启时每次启动读取 MEMORY.md 开头最多 200 行或 25 KB，先到者为准。同一仓库的 worktree 默认共享这个本机目录。文档不能证明所有 Claude Code 版本都实现图中的离线流程，也没有理由把 25 KB 设为 Rail 的最佳预算。

建议沿用 Rail 的四个实际入口。原始层使用 task scope 下的带版本证据。笔记层复用已带来源、替代和归档关系的 task_state。派生层保留能定位到原文的条目及版本，记录不应晋升的原因。注入层只返回本任务命中的片段和原文坐标，支持空包。当用户要求已更新，读取时立即屏蔽失效条目；等下一次离线处理再补入新条目。在中文和代码混排时用 UTF-8 字节对源定位，用实际模型 tokenizer 单列评测。未来更复杂的离线模型只能提交修订候选。

## JevRSI 可移植什么

[作者仓库](https://github.com/usail-hkust/JevRSI/tree/825a4e83e6c6805c7b7255d514e62b3668a20a76) 的固定版本为 825a4e83e6c6805c7b7255d514e62b3668a20a76，许可证是 [MIT](https://github.com/usail-hkust/JevRSI/blob/825a4e83e6c6805c7b7255d514e62b3668a20a76/LICENSE)。作者列出的 [Think Once, Act Fast](https://arxiv.org/abs/2611.22432) 为预印本；其环境实验不等于 Rail 工程实测。

| 上游可核查的机制 | Rail 迁移建议 |
|---|---|
| [retrieval.py](https://github.com/usail-hkust/JevRSI/blob/825a4e83e6c6805c7b7255d514e62b3668a20a76/jevmaster/skills/retrieval.py) 使用 BM25 并校验场景范围。该文件明确区分排序与效用门槛。 | 先判作用域、现行状态和出处，再从合格项中排序、装入预算。不要把作者摘要误写成“已用成功率加权 BM25”。 |
| [store.py](https://github.com/usail-hkust/JevRSI/blob/825a4e83e6c6805c7b7255d514e62b3668a20a76/jevmaster/skills/store.py) 跟踪使用、成功和连续失败，修订后重新计数。 | 后续按记忆版本记“交付、使用、结果已知”三类事件。频繁失败触发复核，阈值需用 Rail 的开发集校准，保留恢复和对照。 |
| [service.py](https://github.com/usail-hkust/JevRSI/blob/825a4e83e6c6805c7b7255d514e62b3668a20a76/jevmaster/system2/service.py) 区分在线快速决定、延后处理和准入，项目把知识分为过程、状态、世界模型。 | 本轮先把离线巩固与用户在线读取分开。将后来观察到的失败反馈留作后续研究。工程规则和任务状态可作为声明式资料；具身环境特有的动作世界模型无需移植。 |

## 进一步优化与试验顺序

第一轮固定数据与候选池，只比较原始词项召回与“词项加向量”。在能找到正确材料的子集上再比较重排，这样可区分召回和排序故障。第二轮固定排序结果，比较逐条截断、保持材料完整、连同例外原子装入。在同一批任务的多个预算下画任务成功率与成本曲线，单列因预算太小而拒绝的样本。第三轮比较不巩固、原文巩固、加反馈修订，通过新要求覆盖旧要求、范围相邻但不重合、完全缺少必要依据三个题型检验。

正式评测冻结任务、模型版本、工具和输入上限，逐例存最终输入、来源坐标、客观任务结果和匿名任务号。对同一数据集做成对消融，再按项目/任务簇估计成对差异区间；若样本量不足则报告分子/分母及失败案例。来源引用准确率、召回、模型遵从、真实任务完成、在线 P95、离线模型费和索引开销应分别报告。训练与开发集按仓库/时间先切开，测试材料和模型回答都不得写回训练期索引。
