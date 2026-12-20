# Design

## Context

现有 BridgeEvidence 可复核源、原子导出、编译必需要求；MCP 仅原文工具；记忆服务 memory_cli.py hook 返回 UserPromptSubmit.additionalContext。当前 Codex 用户 hooks.json 有记忆命令，Claude 用户 settings.json 没有 hooks。原生 Codex 新/变更 Hook 必须 /hooks 审阅，不手写 trust 状态或使用跳过信任参数。

## Goals / Non-Goals

Goals：A06 的双端任务包/冷页与字段适配，以及 A08 单一源码、显式绑定和停用透传。Non-Goals：替换模型历史、自动发布、第二记忆服务、隐藏推理读取、绕过原生信任或凭一端成功推断另一端。

## Decisions

1. Store 新增 owner-fenced register_reader，只增加现有会话成员，不变更 owner/epoch/version。MCP context.packet 只接受 snapshot/budget，scope/session 已绑定；默认和最大预算明确限制，返回既有 Bridge packet。
2. client-prepare 生成一个入口 runner 指向实体源码，registry.json 保存明确 workspace/task/store/project、两端 reader 和 owner lease、精确 base snapshot；Codex 与 Claude 各自配置引用同一 runner。来源配置与路径不从用户 prompt/transcript 正文推断，多个匹配绑定拒绝。
3. UserPromptSubmit 仅归一化 session_id/cwd/prompt/hook_event_name 与可选 turn_id，缺失 turn 保持 unknown。客户端元数据不赋予写权。payload cwd 必须匹配可信绑定，不读取 transcript_path，不采隐藏推理或声称全事件捕获。
4. Hook 包装器先调用可信配置的原 memory command 一次，再注入完整任务工作集与有来源标签的历史。已有独立原生记忆处理器的客户端用显式 --native-memory 委托，避免重复调用，状态为未由此包装器观察。可选历史按完整外层 JSON UTF-8 bytes 缩略并声明；Claude 另按原生 10000 UTF-16 units 上限保证完整 inline，避免仅交付前 2000 字文件预览。任务要求无法完整装下或来源 stale 时明确阻止，不能只给历史继续。记忆失败/超时可见，任务仍可用；关闭 Rail 时原记忆输出原样透传。
5. refresh 从显式 base snapshot 继承选项，核对同一当前 Bridge 导出与磁盘源，owner lease/freeze 校验后创建当前 task version 的快照；缓存同 base/version 的视图，事件记录 base/source/derived snapshot，不猜另一任务或更新 Bridge。读取 session 可消费，不能凭模型工具刷新。
6. 新配置保持现有 memory/MCP 信息，生成供审阅片段，不覆盖用户其他设置。安装新 Hook 后需原生审阅就明确等待该环节；不修改 trust 值或使用 bypass。实际客户端用当前配置模型和隔离自用夹具验收，不暴露凭据、不改模型、不注册新 daemon。

## Risks / Trade-offs

Codex Hook 信任可能需要用户 UI；模型渠道可能失败。先完成可审阅实现与协议行为，保留两端分别的实际结果，不能提前勾选 A06。源码 runner 依赖本机源码位置与既有解释器；A08 文档明确迁移/升级只更新绑定，不复制 Bridge/记忆后台。记忆可选，始终不反向覆盖当前硬要求。

## 多任务工作区的原生事件

2026-12-14 在本机发现，用户正在调整知识库，压缩时却恢复了同项目的旧 TODO。旧的 current_hook 把当前主会话临时加入一个固定任务的查询范围。提问入口还可能只按工作目录继承任务及其专用记忆命令。启用 context_assistance 时，提交、压缩恢复与任务专用记忆现在共用同一份会话决定。旧的独立工作区布局仍按工作区工作。

| native_session_binding | 关联方式 | 未关联主会话 |
| --- | --- | --- |
| explicit | query_binding 的 native_sessions 中的客户端和会话对 | 不恢复任务 |
| current_hook | 允许当前主会话继续同一任务 | 工作区内的新主会话也可恢复 |
| current_files | 任务沿用 explicit，文件提醒可服务新主会话 | 不领取旧压缩，无关联时只传个人记忆和匹配文件历史 |

current_files 不写静态会话表。文件事件排除本会话自己的读取。子会话、同名不同客户端、过期租约或禁用绑定都不能借用主会话的交付证明。两个客户端已有独立个人记忆钩子，本机项目入口都用 --native-memory。

只有自动任务辅助使用更严格的词法选取。先去掉中英文提问套话，再生成汉字相邻二元词。标识符按完整词判断，不用相似字段或一个普通动作替代。相邻且重叠的词不当成两条独立线索。对短问题中宽泛限定词和较稀少的主题词分布在不同段落的情况，只有后者可以单独入选。以快照中的词频校正词法分数，最多保留 3 个根命中，最低相对分为首选的 55%。先选根再处理依赖和同组材料，自动可选正文合计至多 2,048 个 UTF-8 字节。外层还受已有传输预算约束。无查询时只恢复必需证据。显式 context.packet、context.get 和搜索保留原范围。

## 日常钩子与紧凑提醒

客户端把 systemMessage 直接显示给用户。没有适用的工作区或会话、辅助未启用、子会话、普通工具、无可靠路径、工作区外文件及无新历史均返回空对象。提问组合时先判断任务关联，再独立决定个人记忆的去向。已绑定主会话先核对恢复标记和未确认交付，再处理可选文件。没有标记时只读查询原库，无须争用写锁。另一进程持有有效交付时不重发，超时后仍可领取。

在原事件表记录 native_compact.waiting，按任务、客户端、会话、基快照及所有者代次隔离。等待时保留上游标记，后续事件继续重试。原监听器缺少表或无法读取时仍显示故障。该记录只说明等待，不能充当已准备或已返回的证明。

工具参数指定的工作目录参与路径解析。普通命令没有 Get-Content 候选时跳过 PowerShell 进程，候选仍由原 AST 解析。自动历史先只读查找并核对已交付版本，确认有新内容后再使用原子领取。自动输出改用 contextrail.file-history-hint.v1，一份时间线配至多 3 个准确引用，additionalContext 最多 3,072 字节。超出任一预算就移除最旧一条并重新渲染。recover 可调用 context.file_history，原有明细和邻域接口保持不变。

任务已送达且本次无新增证据时，组合模式的个人记忆也受整个 JSON 字节预算和 Claude 的 10,000 个 UTF-16 单元限制。可容纳时透传原结果，超出时采用 contextrail.memory-preview.v1，保留原始字节数和截断状态。预览不携带内部回执，不能计为完整送达。独立个人记忆钩子及禁用 Rail 的透传路径保持原行为。

## 原生工作区与记忆投递

Windows 客户端可能用普通盘符路径或带扩展前缀的绝对路径表示同一工作区。提问、恢复、工具目录和文件目标在解析链接与核对目录边界前统一明确的盘符拼写。设备命名空间、含父目录跳转或特殊尾缀的扩展路径不作为普通盘符别名。相邻工作树仍保持隔离。

在 current_files 下，工作区匹配可用于查询文件历史。个人记忆用旧任务证据调整排序时，仍须核对客户端和查询绑定中的原生会话。全局记忆独立处理 SessionStart 和 UserPromptSubmit，前者记录去重边界，后者按问题投递。项目入口没有任务包时返回空对象，不能借此推断其他入口的投递结果。

## Evidence

- https://learn.chatgpt.com/docs/hooks ：UserPromptSubmit JSON、字段及原生信任审阅。
- https://learn.chatgpt.com/docs/extend/mcp?surface=cli ：stdio MCP 配置。
- https://code.claude.com/docs/en/hooks ：原生事件及 additionalContext。
- https://code.claude.com/docs/en/mcp ：Claude stdio 配置。
- 本机 codex exec/claude --help：当前 CLI 接口，不使用更换模型或跳过信任选项。
