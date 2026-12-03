# 从会话记录挑选下次任务应读的原文

给同一任务的新会话提供一小包可追溯的历史材料。主持任务的程序先将有用的句子登记为带来源的笔记，离线运行巩固，再把与新问题相关的整条笔记交给已登记的接收会话。命令返回的是候选上下文，实际发送给模型和完成用户任务分别计量。

固定模型的[首轮对照](research/memory-consolidation-pilot/REPORT.md)中，最新原文入包从 3/6 增至 6/6。四项已有规则发生修订的题目中，两个方法都正确执行了 2/4。六项任务整体完成从 3/6 变为 4/6。样本不足以证明任务完成率提升。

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
