# 从会话记录挑选下次任务应读的原文

## 下一项任务如何复用经过反馈的记录

源任务 owner 在同一个项目库内选择明确的目标任务。以下示例的两个任务和目标会话均已登记，`--epoch` 使用源任务的实际租约代数。

```powershell
python -m contextrail memory-consolidate --workspace . --task previous --session owner --epoch 0
python -m contextrail memory-share grant --workspace . --task previous --session owner --epoch 0 --target-task next
python -m contextrail memory-preload --workspace . --task next --session reader --source-task previous --query "上次审批依据" --form compact --policy outcome
python -m contextrail memory-source --workspace . --task next --session reader --source-task previous --ref <上一步的ref>
python -m contextrail memory-share revoke --workspace . --task previous --session owner --epoch 0 --target-task next
```

这项授权覆盖源任务当前可检索的原文笔记，也涵盖此后纳入的笔记。宿主从目标任务推导租户、项目和分支。读取时检查目标会话、源任务对服务提供方的限制、当前授权和原文版本。删除授权会阻止后续读取。只读工具 `context.memory_preload`、`context.memory_source` 同样接受 `source_task`。

指定 `--policy outcome` 使用反馈排序。默认使用原有的 `baseline`。有本地多语模型时可以同时传 `--model-cache`。反馈排序会返回每条结果的 `leading_route`。宿主确认实际送达后，可在已有 `memory-feedback delivered` 上加 `--route lexical` 或 `--route semantic`，并以 `--retrieval-query` 传入实际问题。同一次送达涉及不同路线时省略路线标签。数据库只保存查询类别。可信宿主随后以独立来源登记 `used` 与 `outcome`。成功与失败分别参与路线估计，每次送达在同一路线只贡献一次平均结果。

路线按查询类别使用反馈，记忆条目的效用在下次 `memory-consolidate` 时刷新。一次送达中共同使用的记录可取得较小的关联权重，单纯送达没有该权重。系统仅给已匹配当前问题的记录排序，并继续执行本地重排器的最低分要求。当前的结果、已知限制及论文来源见[变更设计](openspec/changes/outcome-aware-retrieval/design.md)。

给同一任务的新会话提供一小包可追溯的历史材料。主持任务的程序先将有用的句子登记为带来源的笔记，离线运行巩固，再把与新问题相关的整条笔记交给已登记的接收会话。命令返回的是候选上下文，实际发送给模型和完成用户任务分别计量。

固定模型的[首轮对照](research/memory-consolidation-pilot/REPORT.md)中，最新原文入包从 3/6 增至 6/6。四项已有规则发生修订的题目中，两个方法都正确执行了 2/4。六项任务整体完成从 3/6 变为 4/6。样本不足以证明任务完成率提升。

[第二轮对照](research/memory-consolidation-pilot/second-pass/REPORT.md)固定原句和顺序，只改变材料格式。同期完整包与紧凑包的六题输入 token 合计分别为 2,235 与 1,552，完整完成为 4/6 与 5/6，四个修订题的最新要求执行为 2/4 与 3/4。此处没有检验用省出的空间塞入更多条目的效果。另有四道无答案的检索题，混合重排仅一次正确留空。[技术 TODO](EVIDENCE_MEMORY_TODO.md)列出已经实作的环节及需要新证据的工作。

如果一项结论依赖多处原文或跨行例外，使用[多来源笔记与跨文档检索](EVIDENCE_GRAPH.md)将它们作为整组发布，并可沿反向链接查修订影响。

## 运行入口

从本仓工作目录运行。下面的 SDK 示例创建一个可删除的临时任务库，模拟第一位客户端写下旧、新要求，另一位已登记的客户端按 1024 字节预算取材料。

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from contextrail import Store, Scope, Target
from contextrail.evidence_memory import consolidate, preload
from contextrail.models import canonical

with TemporaryDirectory() as folder, Store(Path(folder) / "rail.sqlite") as store:
    scope = Scope("local", "demo", "main", "release")
    owner = Target("editor", "host", "fixed")
    lease = store.create_task(scope, owner, "交付压缩包", allowed_providers=("host",))
    store.register_reader(scope, lease, Target("receiver", "host", "fixed"))
    old = "请将交付文件打包成 ZIP。"
    new = "请将交付文件打包成 TAR，保留目录。"
    log1 = store.put(scope, lease, "会话一", old.encode(), expected_revision=0)
    a = store.add_task_state(scope, lease, kind="decision", text=old, sources=(log1,))
    log2 = store.put(scope, lease, "会话二", new.encode(), expected_revision=0)
    store.add_task_state(scope, lease, kind="decision", text=new, sources=(log2,), supersedes=(a.id,))
    print(consolidate(store, scope, lease))
    print(canonical(preload(store, scope, "receiver", "如何打包文件", budget=1024)))
```

对于已经初始化并有证据记录的真实项目，可通过以下命令接入。示例中的会话名、任务名、租约序号和来源引用都取自当前项目；精确位置按 UTF-8 字节计。

```powershell
python -m contextrail memory-note --workspace . --task release --session editor --epoch 0 --kind decision --text '请将交付文件打包成 TAR，保留目录。' --source-ref '{"name":"会话二","revision":1}' --supersedes <旧笔记ID>
python -m contextrail memory-consolidate --workspace . --task release --session editor --epoch 0
python -m contextrail memory-preload --workspace . --task release --session receiver --query '如何打包文件' --response-bytes 1024
```

首次登记时省略 `--supersedes`。在 Windows PowerShell 5 中内嵌 JSON 参数需要按该 shell 的转义规则传递，也可以直接调用上面的 SDK。巩固命令可在会话结束或空闲时由宿主调用；系统不安装守护程序。宿主可在准备新请求时将最后一个命令的完整 JSON 作为历史证据块，或通过现有 MCP 挂载读取 `context.memory_preload`，参数为 `{"query":"如何打包文件","budget":1024}`。宿主仍须提供本轮用户原始要求与自身的约束，授权信息不从历史材料提取。本分支不改写本机 Claude/Codex 的全局设置。

默认仅用现有词项提取器（含中文二元词）选材。CLI 的 `--model-cache` 可选择本地混合检索与重排，SDK 可给 `preload(...,ranker=...)` 传入相同接口。模型接收当前任务有资格读取的候选文本，并返回候选编号；在模型返回后再次核对生命周期。MCP 默认使用无模型版本。模型权重、所用运行时和评测应分别记录。

## 紧凑预载与原文回读

`memory-preload --form compact` 与 SDK 的 `preload(..., form="compact")` 按紧凑表示的实际 UTF-8 字节成本选择整条材料。返回的 `evidence` 中每条仅含 `text` 与 `ref`，`state` 保留建索引状态。需要详细的候选数量、原始文件名和版本时，可继续使用默认完整格式。对已经选定的完整包，`compact_packet(full_packet)` 保留条数与顺序，仅改变显示形式；这个纯格式转换不重新验证时效，跨时间使用时应重新预载。

每个短引用是一个特定任务状态版本 ID 的可逆编码，不授予访问权。已经注册的接收会话可用 `memory-source --ref <ref>`、SDK `resolve_memory(store, scope, session, ref)` 或只读 MCP 工具 `context.memory_source` 回读。它在返回文字和精确来源前重新核对任务、状态、现行源版本和字节预算。撤回、修订或超出本次离线索引后可能无法回读；原本已经发送给模型的文字无法收回。CLI 与官方 MCP stdio 的实测示例中，54 字节的配送归档要求在完整格式中占 337 字节，在紧凑格式中占 127 字节，可由短引用找回相同 54 字节。

## 如何登记实际使用与结果

1. 预载只是候选选择。宿主把材料真正交给接收方以后，用 `memory-feedback delivered` 登记接收会话、此次实际请求的稳定 ID 和实际使用请求中发送的全部 `ref`。发了多条就重复传 `--ref`，重试相同请求使用原 ID。
2. 用户、执行日志或可信宿主确实观察到材料被使用时，对其中一条调用 `memory-feedback used`，附上任务库中已有的观察来源。没有证据时保留为“使用未确认”。仅有发送记录时不能归因结果。
3. 在能够把具体业务结果归因到这次使用时，调用 `memory-feedback outcome`，填写 success 或 failure 并提供独立可查的来源。宿主负责判断观察记录的含义，系统只检查范围、来源可读、阶段和重传一致性。仅知道整个任务成败时可以保留为“结果未知”。

下面是已有任务下的调用形式。变量为宿主已获得的真实值。命令行事件的 `--session` 是持有当前租约的写入者；`--receiver` 则是收到材料的已注册会话。只读 MCP 不会写入这些反馈。

```powershell
python -m contextrail memory-feedback delivered --workspace . --task release --session editor --epoch 0 --delivery $requestId --receiver receiver --ref $memoryRef
python -m contextrail memory-feedback used --workspace . --task release --session editor --epoch 0 --delivery $requestId --ref $memoryRef --observation-ref $observedUseJson
python -m contextrail memory-feedback outcome --workspace . --task release --session editor --epoch 0 --delivery $requestId --ref $memoryRef --result failure --observation-ref $observedResultJson
python -m contextrail memory-feedback-report --workspace . --task release --session editor --epoch 0 --ref $memoryRef
```

SDK 入口是 `contextrail.memory_feedback.record_feedback(store, scope, lease, stage, *, delivery, refs, receiver=None, observation=None, result=None)` 和 `feedback_report(store, scope, lease, handle)`，其中 `observation` 为已有 `Ref`。使用或结果的凭据可指向同一轨迹的不同字节范围，不能用指令原文本身证明它已被使用。省略结束位置与明确写到文件末尾等价。对于同一记忆版本、同一阶段、指定来源坐标只计算一次。一个 delivery ID 不能改绑接收者或条目。若来源更新，应新建带替代关系的笔记并重新巩固。

反馈仅保存在原任务 SQLite 库。报告记录送达数、确认使用数、成功、失败、未确认使用和未观察结果，并返回最近三次已归因结果的凭据。某版本最近登记的三次已归因结果均为失败时提示人工复核；新版本重新计数。这个初始门槛尚未经真实业务校准，不会停用、删除、覆盖或改变任何规则的排名。重传与跨会话回查都不会凭空增加使用数。

## 会写什么、会递交什么

* **原始材料。** 使用既有 Store 的证据名称、不可变版本和字节区间。任务状态的 `sources`、`supersedes` 和归档逻辑继续生效。
* **离线巩固。** 一次处理本任务最近 128 条有效笔记。必须是非推断状态、绑定恰好一个当前来源、文字与来源内唯一完整原文行一致（LF、CRLF 或文件尾）。单句最多 4096 字节，来源最多 1 MiB。拒收计数解释过期、转述、重复定位或超限。SQLite 派生表只保存坐标和任务状态编号，保留原始证据。重复巩固在同一事务内替换索引。
* **读取。** 作用域和接收会话由 Store 检查；当前源版本、过期、无效、归档和显式替代关系在读取前检查。词项得分以任务命中词项种数为准，模型模式改用返回排名的倒数权重。对一条记忆的文字、种类、来源与坐标整体计算字节成本，通过 0/1 背包在预算内最大化总分。等分优先节约空间。若同类内容重复，只保留最近一条。响应包含候选数、是否建过索引、离线是否达上限。
* **解释结果。** `ready` 表示至少做过一次完整窗口构建，新增待处理笔记可能要等下次巩固；`limited` 表示上次构建只覆盖最近窗口。即使未重建，撤回也会立即生效。相关项太长时可以返回空列表；连空响应都放不下时返回 `budget_exceeded`。预算指 JSON 正文的 UTF-8 字节，不含终端换行、宿主包装或模型 token 开销。

完整一行仍可能依赖别处的例外条件。此版本不判断自然语言蕴含，不自动消解两条都仍标记有效的矛盾记录，也不会凭任务成功率自行修改规则。应把关键条件作为完整记录登记，或由已有语义规划器另行交付硬依赖组。JSON 日志中的转义字段或多行段落需先走适当的有来源文本投影；不能保证任意原始格式都能晋升。

## 验证与出处

功能用例覆盖下一会话读取、原文范围、拒收未获证据支持的句子、源版本过期、归档/替代、预算边界、授权与排序期间撤回。与原有 task_state 正式回归一起运行：

```text
python -m unittest tests.test_evidence_memory tests.test_advanced_context.AdvancedContextTests.test_task_state_is_source_linked_supersedable_and_snapshot_bound
```

[论文与参考实现调研](research/context-memory-literature.md)解释了 Claude Code 的自动记忆、Anthropic 离线整理实验和 JevRSI 在 BM25 排序及效用门槛上的区别。这里复用机制，未复制其源代码。

如需让本地重排器在低分时留空，可按[独立校准说明](research/memory-consolidation-pilot/second-pass/abstention/README.md)设置本进程的 RAIL_MIN_RERANK_SCORE。该开关默认关闭，仅模型重排路径生效。
