# ContextRail

[原生客户端对照与优化实测](research/native-comparison-20261229/README.md)涵盖 Windows Codex、分段回读、LongMemEval-S 500 题和可选会话索引。大原件小窗口回读的峰值内存与时延下降，组合 Hook 的首次请求仍慢于原生项目说明。

[2026-12-12 审计修复与验证](docs/audit-repair-2026-12-12.md)列出简报、问询、回执、恢复、计量及 UI 的行为变化和测量条件。

[CoEvo-Mem 任务记忆](COEVO_MEMORY.md)提供按任务反馈学习的检索路由、记忆图与 CLI/MCP 接口。

[多来源笔记与两跳证据检索](EVIDENCE_GRAPH.md)和[按版本从组织工作台读取规则](ORG_BRIDGE.md)现可从命令行、Python 和 MCP 使用。

[研究与实施 TODO](EVIDENCE_MEMORY_TODO.md)可查本轮交付、对应研究与验收证据。参见[紧凑格式与模型实测](research/memory-consolidation-pilot/second-pass/REPORT.md)和[无依据材料的拒答校准](research/memory-consolidation-pilot/second-pass/abstention/README.md)。

[可选多语检索与实测](research/local-hybrid-retrieval.md)说明如何在现行证据范围内启用本地向量召回和交叉编码器重排。独立的[Context Bridge 组织规则工作台](https://github.com/wblxr408/context-bridge/tree/feat/organizational-knowledge-management)负责审核、发布和复核；本仓的 Bridge 面板继续用于查阅历史交接材料。

面向新会话的[来源核对、记忆巩固与预算选材](EVIDENCE_MEMORY.md)提供命令行、Python 和只读工具入口，并附同模型的小样本对照。

**本地面板更新（2026-11-09）**。ContextRail 和 Context Bridge 各有独立页面和导航，采用同一套 Maple Ridge House 暖灰浮雕样式。

- 运行 `./Open-ContextRailUI.ps1 -Page /rail`，查看采集、任务连续性、文件历史和交付物。
- 运行 `./Open-ContextBridgeUI.ps1`，查看本项目的交接版本、要求账本和来源原文。`./Install-ContextBridgeShortcut.ps1` 会在 Windows 桌面创建使用透明桥形图标的快捷方式。

启动前需要已有的项目客户端接线。完整用法见 [本地界面使用说明](CLAUDE_MEM_UI.md)。

2026-11-01：A–D 四阶段完整使用与实际边界见 [CLAUDE_MEM_SELF_USE.md](CLAUDE_MEM_SELF_USE.md)。本文件的第一阶段/历史验收说明按其当时范围保留。

claude-mem 第一阶段适配的配置升级/回滚/移除、故障解释与无模型显式记录见 [CLAUDE_MEM_STAGE1_USE.md](CLAUDE_MEM_STAGE1_USE.md)。原 TS 切片按需运行，无新增后台服务。

工作现场、任务变化和在途动作恢复见 [WORKSCENE_USE.md](WORKSCENE_USE.md)（E02/E03/B08）。

摘要字面证据、提交校验和知识页版本使用方式见 [GROUNDED_SUMMARY_USE.md](GROUNDED_SUMMARY_USE.md)（D03/D04/D06）。

采集脱敏与独立原文投影见[CAPTURE_USE.md](CAPTURE_USE.md)，固定上游适配及许可证见[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

来源事件去重、旧队列映射与冲突诊断见[EVENT_IDENTITY_USE.md](EVENT_IDENTITY_USE.md)。

无final请求恢复、工具事件和显式任务导入见[NATIVE_EVENTS_USE.md](NATIVE_EVENTS_USE.md)。

分层简报、逐来源遗漏、加载解释及新STATE导出见[BRIEF_USE.md](BRIEF_USE.md)。显式`brief`/`explain`先覆盖可选材料入口，再按余量装配正文，并保留要求与原文引用。

最终请求观测、持久工具回读计量和事件触发收益建议见[ACCOUNTING_USE.md](ACCOUNTING_USE.md)。`metrics`保留来源/单位/未知，`efficiency`只给显式成本估计，不发起模型调用。

原始目标、最新纠正的精确窗口、会话候选与显式领取见[RESUME_USE.md](RESUME_USE.md)。`recover`只读；`resume-offer`与`resume-accept`复用原handoff，按精确ID/版本和送达回执推进。

项目捕获策略、持久补传、共享资源退避及日志轮换见[CAPTURE_DELIVERY_USE.md](CAPTURE_DELIVERY_USE.md)。它们复用原记忆服务的队列与游标，状态区分收件、入队、延期、取消和已学习。

面向现有 Agent 的轻量上下文基础层：保留版本化原始证据、编译按预算加载的工作集，并在不同模型会话之间进行可校验交接。核心目标是让 Agent/模型切换时的上下文重建成本尽量低、且不把上一段会话的推理轨迹当作事实继承下来。

当前为 **0.1 基础架构 + 本地评测脚手架**。核心使用 Python 3.11+ 与 SQLite，提供 Python SDK、只读工具挂载接口、本地 JSON-lines 传输，以及可选的 MCP stdio adapter；`contextrail.evaluation` 提供一套 A/B/C 上下文策略的离线/API 评测框架。可选的 `oidc` extra 提供 OIDC Resource Server/membership adapter；默认插件不拥有 IAM。模型调用、登录、组织授权和工具执行由接入方负责。

自用第一批已增加项目配置、worktree 身份、宿主工具结果接收、原文持久化及有界展示。安装 `.[mcp]` 后可通过真实 MCP 回读证据；初始化、采集和接线步骤见 [自用指南](SELF_USE.md)。

持续实现已接通 Bridge 要求的单向导出与必需工作集：保存精确 R ID/revision/原文，复用原校验器与逐条回执，并拒绝把源已变化的旧导出当当前任务。终端新增 status/checkpoints/search/continue/explain，可复制精确恢复参数。见 [Bridge 接线指南](BRIDGE_USE.md)。

Codex / Claude 项目接线新增只读任务包、显式 reader、原生 Hook 组合与独立开关，复用既有 main 记忆服务。配置、数据库和源码位置，以及两端激活与实际验收的边界见 [本机客户端指南](NATIVE_CLIENTS.md)。

已保存输出可通过 `context.extract` / `extract-result` 提取日志错误、JSON Pointer、CSV 统计和 Git -z 字段。每项结果保留原文跨度，并区分无匹配、解析失败与展示省略。见 [提取指南](EXTRACTION_USE.md)。

独立读取与提取可用 `context.batch` / `batch-read` 在有限并发下处理，按输入顺序保留每项结果和失败，完整输出受字节预算约束。见 [批量读取指南](BATCH_USE.md)。

任务证据新增可重建的 FTS5/BM25 索引，按当前revision/字节跨度返回候选，旧库待回填、排除与未索引范围可见。重建不改任务或快照；见 [索引指南](INDEX_USE.md)。

capture-result 可加 --intent 优先返回该次stdout/stderr中的相关段落，未命中后可用 context.result_search 换词或读原文，执行失败状态始终保留。见 [意图检索指南](INTENT_USE.md)。

核心确定性协议在最初版本有 88 项通过记录；新增功能的实际验收分别记录在 `openspec/changes/*/verification.md`，没有重新运行全部旧套件。评测框架的采集链路在 fixture 模型下跑通；当前原生客户端、工具回读与 usage 来源已有本机观测，仍缺成对 provider 最终请求与账单对照，尚无费用或整体输入削减的实测收益结论。

## 快速验证

在项目目录运行，无需安装：

```powershell
python -m contextrail demo
python -m unittest discover -s tests -t . -v
python scripts/check_distribution.py
```

`demo` 使用临时 SQLite 数据库，执行 A→B→A 交接、冷页回读及中文/CRLF 原文校验，然后清理临时数据。输出明确标识 `local_host_simulation`、`model_calls: 0`。这不是实际模型的性能评测。

运行本地评测脚手架（fixture 模型，不联网）：

```powershell
python -m contextrail.evaluation stress --model fixture --output evaluation-runs/smoke
python -m contextrail.evaluation dashboard          # 本地回环端口查看结果
```

如需将 SDK 安装到自己的虚拟环境：

```powershell
python -m pip install --no-build-isolation --no-deps .
```

安装/构建需已有 setuptools>=68 和 wheel。核心没有运行时第三方依赖；只有宿主明确要求插件直接验证 OIDC JWT 时才安装 `pip install 'contextrail[oidc]'`。

## 当前具备的能力

| 模块 | 已实现的行为 |
|---|---|
| Evidence Store | SQLite 持久化；按任务域去重；原文 SHA-256 校验；不可变 revision；精确字节范围读取；当前版本搜索；过期、失效与载荷清理 |
| Task / Snapshot | 固定目标、约束和验收项；带来源和有效状态的完成项、决策、排除项与依赖；显式需求更新；版本比较；不可变证据快照；旧快照失效检测 |
| Working Set | 必需证据固定；可选证据按优先级装入；结构化分块（`StructuralChunker`）和本地词法候选排序（`LexicalEvidenceSelector`）生成字节精确的 optional Selection；未装入内容保留引用；按需指定页面；完整 JSON 输入的预算核算 |
| Context Controller | `ContextController` + `RequestBudget`：为宿主逐轮编译可变证据槽，先从 context window 扣除 system/tool/output/safety reserve，再填工作集；不假设模型记得上一轮请求 |
| Handoff | 准备、编译、送达确认、校验、激活、取消；交接写冻结；session + epoch 租约；旧会话写入拒绝（epoch fencing） |
| Action ledger | 唯一动作 ID 的预留与终态；未完成动作阻止交接；重复预留返回 false |
| Host mount | Python `ContextTools`；绑定单一 scope/session 的 `context.get`、`context.search`、`context.list`、`context.summary_*`；受限本地 JSON-lines 接口；可选真实 MCP stdio 及能力报告 |
| Self-use output loop | `.contextrail.toml` 配置与 repo/worktree 身份；接收宿主观察结果、stdout/stderr/信封原子保存、重送幂等、有界 JSON 预览、精确回读与工具语义分类 |
| Compaction | `CompactionLifecycle`：snapshot 绑定的摘要生命周期，提交时校验 span 边界与原文可用性；不调用任何模型 |
| Usage / Policy | `UsageLedger`（aggregate 与 request-level 两套账本）、`CacheLayoutPolicy`、provider-neutral `ModelPolicyProvider` 路由契约（记录决策，不自动执行切换） |
| Evaluation harness | `contextrail.evaluation`：A/B/C 上下文策略对照、12 个确定性压力任务、SWE-bench Verified manifest、配对 bootstrap CI 与非劣决策、PriceBook 计费、本地 dashboard |
| 可选 OIDC adapter | 仅当宿主明确要求插件作为 Resource Server 时，提供 JWT 验签、membership 与 `AuthorizedContextTools`；不属于核心依赖 |

默认预算单位为 **UTF-8 字节**，不会将字符估算冒充模型 token。模型适配器可以传入自己的计数函数和单位；还需为宿主 system prompt、工具 schema、历史及输出预留额度。

## Python SDK

以下示例会在当前目录创建 `example.sqlite3`，重复初始化同一任务会报冲突，不覆盖已有数据：

```python
from contextrail import Compiler, ContextTools, Scope, Selection, Store, Target

scope = Scope("local", "my-project", "main", "task-001")
source = Target("session-a", "provider-a", "model-a")
target = Target("session-b", "provider-b", "model-b")

with Store("example.sqlite3") as store:
    lease = store.create_task(
        scope, source, "修改接口，同时保留现有契约",
        constraints=("不得删除已有鉴权检查",),
        acceptance=("原有接口测试通过",),
        allowed_providers=("provider-a", "provider-b"),
    )
    contract = store.put(
        scope, lease, "api-contract", b"GET /items requires authorization\n",
        expected_revision=0,
    )
    snapshot = store.snapshot(scope, lease, (Selection(contract, required=True),))
    handoff = store.prepare(scope, lease, snapshot, target)
    packet = Compiler(store).for_handoff(scope, handoff.id, budget=8192)
    print(packet.body)  # 供宿主发送给目标模型；编译并不代表已经送达
```

宿主实际交付 `packet.body` 后，使用同一数据库继续：

```python
store.acknowledge(scope, handoff.id, target.session, packet.sha256)
store.validate(scope, handoff.id)
new_lease = store.activate(scope, handoff.id)
```

这些调用应放在打开的 Store 生命周期内。`acknowledge` 是可信宿主的送达声明，不证明模型理解，也不能代替真实的模型调用。若发送失败，源 owner 可以 `store.abort(scope, handoff.id, lease)` 解除写冻结。

`ContextTools(store, scope, target.session)` 可直接挂载到宿主工具回调；`definitions()` 返回中立 JSON Schema 定义。宿主根据自己的工具格式转换，不能将它直接当作任意供应商 API 的原生 schema。

### 逐轮上下文治理（ContextController）

宿主拥有模型请求循环时，用 `ContextController` + `RequestBudget` 逐轮重编译可变证据槽：预算先扣除 system prompt、工具 schema、输出与安全 reserve，剩余额度才用于装填工作集。它不假设模型记得任何上一轮请求，因此每次切换模型都从版本化证据 + 显式任务真相重建，而不是继承旧会话的对话历史或隐藏推理。

成功的 `context.get` 只恢复当前快照同版本授权范围内的字节窗口，重叠窗口合并，未读正文保持可回读。窗口继承父选择的依赖；硬约束和原子证据组仍完整装入，预算不足明确失败。默认连续两次成功编译后没有再次请求的恢复项转冷；再次 `request(ref)` 会续期。宿主可用 `recovery_idle_turns=None` 保持显式恢复直到 `clear_recovery`。`Compiler.compile(..., cold=(ref,))` 可抑制可选预取，但不能覆盖硬要求或本轮显式请求。

`Compiler.compile/brief(..., query="当前问题")` 和 `ContextController.compile(..., query=...)` 可按当前问题选择快照内的精确结构块，保留硬要求、显式恢复和依赖。MCP `context.packet`、`context.brief`、`context.offline_brief` 接受 `query`，CLI `brief`/`bridge-packet` 使用 `--query`。原生首次任务注入会使用当前 prompt；相同快照的交付仍去重。此路径不调用模型，未命中证据保持可回读，不把检索结果当作模型理解的证明。

SDK 请求所有者可先调用 `controller.mask_history(messages)`：旧 `context.get` 正文经当前快照与原始内容核对后，投影成带 scope 的精确回读引用。它保留工具调用配对、最近一次工具交互、用户修正及没有原文支持的输出，原始历史不改写。宿主仍须将保留的历史计入最终请求预算；原生客户端没有提供历史改写权限时不使用此能力。

需要摘要时，宿主可用 `CompactionLifecycle(store, validate=semantic_validator).generate_if_efficient(scope, lease, snapshot, proposal, generate)`。`proposal` 使用 `context.efficiency` 的同单位成本字段，只有预估净收益为正才调用 `generate()`，并校验返回的 `SummaryDraft` 所属 scope、快照、原文和语义。未知成本、非正收益保留现状；生成或校验失败终止本次准备，保留原文与拒绝记录。估算不等于实际供应商节省量。

### 原文与版本规则

- `put(..., expected_revision=0)` 表示只允许首次创建。更新必须传当前 revision；旧值引发 `Conflict`，不覆盖他人工作。
- Ref 的 `start`/`end` 是从零开始、左闭右开的**字节范围**；`end=None` 表示到原文末尾。工件名是逻辑名称，不作为磁盘路径打开。
- `Selection(required=True)` 的原文必须装入。预算不足报 `BudgetExceeded`；不会静默截断目标、约束或必需材料。**注意：当前 required 证据必须是可 UTF-8 解码的文本；required 二进制证据会在编译期报 `InvalidRequest`。**
- `Selection(current=False)` 允许明确引用历史版本。默认 current=True，需要与当前 artifact head 相同。
- 每次内容、需求、结构化任务状态或动作终态变化会递增 task version。旧 snapshot 保留，但不能用于新交接，需捕获新快照。
- `requested=(ref,)` 将当前快照内的冷页临时设为本次必须装入，其他会话的工作集不变。
- UTF-8 文本工具读取直接返回文字；二进制和不对齐字符的原始字节用 base64 返回。编译器只将严格可解码的 UTF-8 原文注入；可选二进制页保留在冷索引中，必需二进制页明确报错。

### 外部工具动作

宿主执行动作前调用 `begin_action`；只有返回 true 才执行。返回 false 表示该 ID 已预留或已完成，不能重复执行。完成后以 `succeeded`、`failed` 或 `cancelled` 写入 `finish_action`，输出原文可单独作为 artifact 保存。

这不是跨数据库/外部服务的 exactly-once 保证。进程在动作执行后崩溃，ledger 仍可能是 pending；宿主必须核实外部结果，再决定终态。ContextRail 不会自动重放未知结果的副作用。

## 评测框架（contextrail.evaluation）

评测框架用于验证一个受约束命题：**在同一宿主、同一模型、同一工具权限下，当任务质量不劣于完整历史基线时，ContextRail 能否降低重复上下文输入、每成功任务成本与端到端时延**。完整方法学见 [工程测评计划](docs/engineering-evaluation-plan.md)。

以下策略共享同一宿主、模型和任务工具权限。纯摘要组将生成摘要的额外请求计入成本和总时延。

| 代号 | 策略 | 命题 |
|---|---|---|
| A | 完整历史 | 质量与成本基线 |
| B | 固定窗口截断 | 丢弃早期证据的影响 |
| B-summary | 纯摘要 | 用同一模型先生成摘要，任务首轮仅发送摘要。模型可用相同工具回读原文 |
| C | ContextRail | 版本化 Snapshot + Packet + 冷页精确回读能否在质量不劣时减少重复输入 |

每个合成任务的隐藏 oracle 记录精确事实、禁止动作、必读 artifact 与 revision，以及可执行验收命令。Runner 根据实际发送的 Packet 和原文回读确认覆盖，运行验收命令后记录结果。摘要本身不满足原文必读条件。SWE-bench 使用官方 `FAIL_TO_PASS` 和 `PASS_TO_PASS`。对照先评估质量，再比较成本。

```powershell
python -m contextrail.evaluation stress --model fixture --suite all --summary-baseline --output evaluation-runs/oracle-comparison
```

运行目录包含 `oracle/<task>.json`、每次运行的 `usage.jsonl`、trace、结果与 `comparison.json`。报告按已观测的缓存状态汇总请求和整轮 P50/P95。缓存热表示 provider 报告缓存输入大于零，冷表示显式报告零，缺失单列为 unknown。报告还列出缓存命中率和覆盖率、Packet 字节与请求输入 token 比、冷页读取次数和字节量、重复回读率、工具时延及后续模型请求数。

API 模式默认请求流式响应，TTFT 从发起请求到首个内容或工具增量。仅支持非流式响应的端点可设 `CONTEXT_RAIL_EVAL_STREAM=0`，TTFT 保留 unknown。可选的 `--prefix-tokenizer MODULE:CALLABLE` 接收可信本机分词函数，计算同一运行内重复的输入 token 前缀占比。此指标使用客户端序列化和显式 tokenizer，缓存命中单独取 provider usage。参见 [Chat Completions API](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)。

Dashboard 中的 **L1/L2/L3 是宿主复杂度层级**，不是模型能力分层：

- **L1** ContextRail Minimal Agent（本项目，唯一用于 A/B/C 因果对照）
- **L2** SWE-agent（官方 CLI，需另装，默认不可用）
- **L3** OpenHands Agent Server（官方 Server，需另装，默认不可用）

`contextrail.evaluation.switching` 另有一组 A/B/C 模型 profile 的固定交接轨迹（`A->B`、`A->B->A` 等），属于计划中的 Phase 4 超前实现；当前 **没有基于质量/成本的自动切换触发**，failover 只是模拟事件。

### 已知状态与缺口（诚实清单）

**已跑通（fixture 级）**：A/B/C packet 构造 + 工具 loop + trace/CSV/report 生成；协议确定性测试 X09–X12；配对 bootstrap CI 与非劣决策机（fixture 数据被强制标为 `mechanism_only`，防止把 fixture 当性能结论）；PriceBook 计费；`OpenAICompatibleModel` 是可对接真 provider 的 HTTP 客户端（需人工设置环境变量与 endpoint）。

**仍需真实运行**。SWE-bench 官方 verifier、外部 L2/L3 agent 和真实 provider 的多 profile 对照需要配置运行环境。Fixture 报告只验证收集和判定机制。

**请求记账**。已发生请求可以在后续任务写入、证据撤销或过期后关联原快照。汇总读取两个账本，按 unit 提供观测小计和样本覆盖率。切换实验按实际请求入账，任一请求缺失的用量字段保留 unknown。字段和迁移说明见 [请求计量](ACCOUNTING_USE.md)。

## 本地传输

初始化仅一次：

```powershell
python -m contextrail init --store rail.sqlite3 --tenant local --project sample --task task-001 --session session-a --provider provider-a --model model-a --objective "Keep evidence" --allow-provider provider-a
```

启动只读工具端口，输入输出都是 UTF-8 JSON，每行一个请求/响应：

```powershell
python -m contextrail serve --store rail.sqlite3 --tenant local --project sample --task task-001 --session session-a
```

请求示例：

```json
{"id":1,"tool":"context.search","arguments":{"query":"contract","limit":10}}
```

```json
{"id":2,"tool":"context.get","arguments":{"name":"api-contract","revision":1,"start":0,"end":40}}
```

工件写入由可信宿主通过 SDK 完成，stdio 工具不接受 scope、文件系统路径、SQL 或模型 provider 覆盖，也不开放写入/执行工具。`serve` 的 scope/session 由启动它的宿主绑定；请求 ID 只用于响应关联。

`serve` 是 ContextRail 自己的 JSON-lines 接口；真实 MCP 使用 `mcp` 子命令及可选官方 SDK，见 [自用指南](SELF_USE.md)。Codex / Claude Code 的本机配置、任务包与原文回读已有实际验收，逐端 Hook 范围见 [原生客户端指南](NATIVE_CLIENTS.md)。客户端接线不代表已减少其最终出站历史；OpenCode、pi 尚未专门接入。

## 项目结构

```text
contextrail/
  models.py       类型、引用、快照包、会话租约、canonical JSON、SHA-256
  errors.py       可跨宿主边界返回的错误类别
  store.py        SQLite 工件/快照/动作/交接事务、状态机、账本
  context.py      确定性的工作集编译与预算
  controller.py   逐轮上下文治理（RequestBudget / ContextController / TurnContext）
  retrieval.py    词法 / 结构化候选选择
  chunking.py     结构化分块（Python 顶层符号、Markdown 标题段、日志段落）
    compaction.py   snapshot 绑定的摘要生命周期与宿主生成器收益门槛
  policy.py       缓存布局、aggregate/request-level usage 账本、路由契约
  host.py         绑定任务的只读工具入口
  project.py      项目 TOML、显式覆盖及本机 repo/worktree 身份
  bridge.py       Bridge 要求单向导出、来源新鲜度、固定工作集及逐项回执
  navigation.py   只读任务状态、分页快照、搜索与精确恢复入口
  tool_results.py 宿主结果接收、原子保存、状态分类和有界 JSON 展示
  capabilities.py 宿主能力证据与 unknown 降级
  mcp_server.py   可选官方 MCP stdio adapter
  auth.py         可选 OIDC 授权（membership/角色）
  oidc_adapter.py 可选 OIDC Resource Server 适配
  cli.py          初始化、演示、stdio 传输
  evaluation/     A/B/C 评测框架、压力任务、SWE-bench、switching、dashboard
tests/            持久化、并发、隔离、预算、交接、评测回归（88 项）
scripts/          临时隔离的分发包验证
docs/             架构说明、实现清单、评测计划与原有研究资料
```

## 身份与授权

插件要求宿主在挂载前提供可信 Principal 或 capability，并在插件请求时对 `principal + scope + action` 返回授权结果。请求中的 `tenant`、`project`、`user_id` 和 `role` 都不是身份凭据。插件必须把宿主结果绑定到 Scope/session，不能让模型覆盖它。默认核心不验证 JWT、不管理 membership，也不运营 IAM。

详细责任划分见 [插件范围审计](docs/plugin-scope-audit.md)。启用可选 OIDC 适配器时，由可信管理端配置租户或项目角色，再调用 `AuthorizationService.grant_scope_access(principal, scope)` 授权已存在的完整 `tenant/project/branch/task`。旧角色记录保留，访问既有任务也需要补发精确授权。撤销用 `revoke_scope_access`，每次工具调用重新检查角色和任务授权，并在审计记录中保存 branch 与 task。`ContextTools` 和 `serve` 仍是受信任本地宿主接口。

> 授权隔离现状：数据分区是四维的（`Scope(tenant, project, branch, task)`），但可选 OIDC 授权层当前只按 tenant + project 判定成员角色，尚未强制 branch/task 级隔离。需要更细粒度隔离的宿主应在自己的授权层补齐。

## 边界与数据保护

SDK 的原始 `Store` 和 `ContextTools` 是可信宿主组件；外部网络请求须在释放数据或工具前执行宿主提供的授权结论。直接 OIDC 验证与 `AuthorizedContextTools` 仅在用户明确选择该可选适配器时使用。同机上能读数据库的进程可以看到原文；SQLite 未加密。需要由宿主提供文件访问权限、数据分级及供应商审批。当前 provider allowlist 作用于整个任务，尚无逐工件数据分级。

核心不联网、不调用模型、不读取密钥、不上传遥测；它不会自动识别或清除原文中的密钥/PII。不要直接存入不允许保留的秘密。返回工件始终作为不可信证据，宿主不能提升为系统级指令。

过期或 invalidated 的内容立即拒绝回读；`purge(scope)` 只清理不再被有效 revision 引用的载荷。版本墓碑、必要快照与元数据保留；SQLite 空闲页和 OS 备份不是安全擦除范围。任务目标、约束本身也可能敏感，保留策略须覆盖整个数据库。

模型切换策略、自动摘要、语义检索、缓存/KV 和在线 benchmark 不在 0.1 基础实现中。评测框架会在每次调用前重新编译 C 策略的上下文槽，并为每个实际请求记录 packet 与请求 digest、provider request ID、延迟和可空的 usage 字段；缺失 usage 保持为 `unknown`，不会写成零。它仍是 OpenAI-compatible 的最小评测宿主，尚未执行真实模型实验，不能声称已有正确率或成本收益。

## 文档

- [自用配置、结果采集与 MCP 回读](SELF_USE.md)
- [Bridge 要求导出、必需工作集与接收回执](BRIDGE_USE.md)
- [有界目录导入、增量版本与显式记忆队列](DIRECTORY_USE.md)
- [命中上下文窗口、行号与精确原文锚点](HIT_WINDOWS_USE.md)
- [基础架构说明](docs/architecture.md)
- [实现细节清单](docs/implementation-inventory.md)
- [插件范围审计](docs/plugin-scope-audit.md)
- [工程测评计划](docs/engineering-evaluation-plan.md)（面试/落地用最小执行版）
- [逐轮上下文治理实现审计](docs/context-governance-implementation.md)
- [评测环境说明](docs/evaluation-environment.md)
