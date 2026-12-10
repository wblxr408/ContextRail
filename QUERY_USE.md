# 统一查询、重复处理与状态入口

## 历史问题与证据充分性

向现有 MCP 工具 `context.query` 或 CLI 的 `query --input` 传入下列 JSON，即可启用多轮取证。

```json
{"question":"Context Bridge 和 ContextRail 中，哪个项目原先承载组织规则管理？","rounds":4,"budget":16384}
```

宿主通过 `CONTEXT_RAIL_INQUIRY_BASE_URL`、`CONTEXT_RAIL_INQUIRY_MODEL`、`CONTEXT_RAIL_INQUIRY_API_KEY` 选择兼容 Chat Completions 的模型。启用后，该端点会收到当前任务待索引的原文和本次检索选中的历史片段。部署时可选择本地模型。原有 `queries` 请求继续使用普通批量检索。

每次历史查询推进最多八段任务材料的语义索引。批量回填使用 `python -m contextrail inquiry-index --workspace <路径> --task <任务> --session <会话> --limit 32`，直到结果中的 `complete` 为真。索引从当前任务有效版本提取事实、短语、摘要与时间事件，用原文字节范围返回证据。外部事件和长期记忆仍通过已有的显式来源绑定检索。

结果中的 `status` 表示交付证据是否充分，`gap` 记录缺口，`rounds` 记录实际执行的搜索轮数，`unavailable_sources` 标明无法访问的来源。问题可附带带时区的 `since` 和 `until` 限定半开时间区间。

使用 `python -m contextrail.evaluation.long_memory <官方数据.json> --output <新结果.jsonl>` 逐题运行。可用 `--start` 和 `--limit` 选择样本。输出含原版评分器可读取的 question_id 和 hypothesis，以及本次模型判分、召回率和检索轮数。

本阶段一次交付C06/C08/H01。沿用既有MCP/CLI、R任务库、原生事件库与main资源服务；没有新增observer或模型服务。原文仍分别由context.get、原M stream-get和Basic Memory read_note拥有。

## 可信来源绑定

宿主配置文件示例：

```json
{
  "schema": 1,
  "workspace": "D:/ContextRail",
  "task": "self-use-01a161c7",
  "memory_home": "C:/Users/wblxr/.codex/services/engineering-memory",
  "native_sessions": [{"client": "codex", "session": "01a161c7-38d2-7333-a025-9d0be8d6a62a"}],
  "memory_mode": "text",
  "timeout_seconds": 12,
  "snapshot": "75891fb8b28d446999ef355f73ba1ef0"
}
```

MCP启动命令加`--query-binding <此文件绝对路径>`；client-prepare也接受该参数。配置限定workspace/task及最多4个精确原生会话，模型不能在query参数中改路径或会话。两客户端可共用一份显式绑定；不会自动选择“最近会话”。缺少绑定时，任务搜索仍工作，其余来源明确not_configured。

本机阶段应用后使用`.context-rail/clients/self-use-01a161c7/v1/query-sources.json`。原memory_home和recall继续归main服务；text模式不启动新的语义模型。显式hybrid仍只使用原有共享模型/预算。

## 批量查询

MCP `context.query`请求：

```json
{"queries":["来源事件","恢复材料"],"view":"relevance","limits":{"task":4,"events":4,"memory":3},"budget":24000}
```

CLI把同一JSON写入文件：

```powershell
.venv/Scripts/python.exe -m contextrail query --workspace D:/ContextRail --task self-use-01a161c7 --session host-01a161c7 --query-binding D:/ContextRail/.context-rail/clients/self-use-01a161c7/v1/query-sources.json --input query.json
```

省略input则从stdin读取。JSON显式budget优先，省略时CLI沿用项目response_bytes；服务器read_bytes仍是上界。

一次可提交 1–8 个查询。默认查询 task、events 和 memory，也包含宿主已配置的 documents 和 native_memory。用 `"sources":["task"]` 只查当前任务；limits 和 offsets 只接受已选来源。task 沿用 FTS5/BM25，events 在绑定会话内匹配处理后的原文，memory 沿用原 recall。relevance 按各来源内排名合并；timeline 按匹配候选的已知发生时间排序，未知时间置后。

默认返回紧凑视图。任务命中的 `preview` 标记为 `text_kind: "original_utf8"`，与其 `ref` 指定版本的 UTF-8 字节相同。将 ref 中除 reader 以外的字段原样传给 context.get 可回读同一范围；scope_key 校验租户、项目、分支和任务。返回前再次检查版本可读性。其他来源保留各自的预览语义。使用 `"explain":true` 获取排序、来源绑定以及完整导航。

`text_bytes` 限制整批预览正文的 UTF-8 字节数（默认 4096，允许 0–16384），`budget` 单独限制完整 JSON。缩短任务原文时优先保留命中词，按 UTF-8 字符边界调整 ref。需要从同一结果重新取正文时可增大 text_bytes 或设置 refresh。查询共享一个 `deadline_ms`（默认 4000，允许 1–24000）；截止时保留各源已完成的查询项，在未完成项标明 deadline_exceeded。取消 MCP 请求会关闭本次查询的本地记忆连接。

若宿主已知文件名，可在可信绑定 JSON 中添加 `"known_files":[{"id":"rules","path":"docs/rules.md"}]`。path 是工作区内的相对路径，模型只提交别名，例如 `{"queries":["超时"],"known_file":"rules","sources":["task"],"text_bytes":4096}`。完整 UTF-8 文件符合正文及总响应预算、且至多 8192 字节时，返回 `route: "direct_file"`、原文、版本和字节范围，跳过索引与外部召回。文件过大、非 UTF-8 或整份 JSON 超出预算时，按 queries 和 sources 查询，返回 `route: "federated"`。如指定 `file_revision`，只允许读取该精确版本。直接文件路由用于当前文件，拒绝历史时间过滤和分页。

每项包含origin、task/source_session、version、time、ref和evidence_role。task只表示已归入当前任务的已保存revision，不能据此断言外部文件已同步；events和memory明确为历史，不提升成当前task事实。日期只有天、缺时区、标题推断日期都不当作精确发生时间；memory recall不提供精确历史revision时标unavailable，read_note读取其当前原件。

since包含/until不包含，均须带时区。task/memory的时间范围作用于当前候选页，覆盖元数据明确global_time_search=false，可继续下一来源页。events的时间范围在原库查询内过滤。各源分别提供total、fetched、shown、覆盖缺口及next_offset；memory offset沿用页大小的整数倍，预算省略其部分候选时返回本页重试，避免跳过未展示原文。

## 标识符、路径和中文短词

`search-indexed`、`context.search_indexed` 和统一查询中的任务来源使用同一份索引。中英文混合的路径支持 Windows 和 POSIX 分隔符，命中保留原文中的写法与字节范围。中文单字、双字可直接查找，多字词按连续字组匹配。普通词项在同一片段中相邻时优先显示。

`useEff` 或 `useEfect` 没有精确结果时，可能在 `suggestions` 看到 `useEffect` 和可回读的 Ref。统一查询把这类候选放在 `sources.task.coverage.suggestions`。路径、版本号和错误码按输入匹配，即使附近正文也包含查询里的普通词。该实现参考了 [context-mode 的检索分层](https://github.com/mksglu/context-mode/blob/a92cf6a77ac02971fb5fafe2155e5ee229491884/src/store.ts)和 [ai-memory 的中文索引](https://github.com/akitaonrails/ai-memory/blob/1c86aebc14addccc7ac875913d565c681bfa4a50/crates/ai-memory-store/src/fts_query.rs)。

旧索引的原有词项仍可查询。出现 `lexical_upgrade_pending` 时，用当前任务所有者重建该任务的索引，让新词项也覆盖旧材料。

```powershell
contextrail index-rebuild --workspace D:/ContextRail --task my-task --session owner --epoch 0
contextrail search-indexed --workspace D:/ContextRail --task my-task --session owner --query '圆锥曲线'
```

## 有来源的网页缓存

先用现有浏览器或连接器抓取页面，通过 `capture-result` 保存实际响应正文。宿主把正文的完整 Ref、抓取时间和 HTTP 信息写入 JSON，再提交一次观察。缓存键由任务作用域、可信宿主指定的 `source` 和请求 URL 组成，跳转后的最终 URL 单独保留。该身份组合参考 [context-mode 的抓取缓存](https://github.com/mksglu/context-mode/blob/a92cf6a77ac02971fb5fafe2155e5ee229491884/src/fetch-cache.ts)。

```json
{
  "source": "browser-docs",
  "url": "https://example.com/docs",
  "status": 200,
  "fetched_at": 1790000000,
  "ttl_seconds": 900,
  "http_version": "2",
  "etag": "\"v1\"",
  "expected_revision": 0,
  "fetch_id": "docs-fetch-1",
  "ref": {"name": "tool-result/docs-fetch-1/stdout", "revision": 1}
}
```

```powershell
contextrail web-cache-store --workspace D:/ContextRail --task my-task --session owner --epoch 0 --input observed-response.json
contextrail web-cache-get --workspace D:/ContextRail --task my-task --session owner --source browser-docs --url https://example.com/docs
contextrail web-cache-get --workspace D:/ContextRail --task my-task --session owner --source browser-docs --url https://example.com/docs --refresh
```

把示例时间和 Ref 换成实际抓取结果。读取时只有 `fresh` 提供 `read_ref`。到期或显式要求刷新时，根据 `conditional` 让原连接器发出请求。收到 HTTP 304 后，用返回的版本填 `expected_revision`，提交新的 `fetch_id`、抓取时间和原样的 `validator`，省略 `ref`。收到新正文时则提交新的完整 Ref。缓存读取也可用 MCP `context.web_cache`，它返回本地观察和刷新状态。历史 Ref 保留原始证据的回读路径。

## 重复与继续

同批完全相同查询只执行一次。常驻MCP/SDK读会话另有有界内存缓存：R绑定任务/索引/过期状态，events绑定所选会话capture序号，memory绑定原服务返回的目录/检索配置版本。版本无法确认或来源失败时不以旧成功缓存冒充新鲜结果。缓存不写第二个memory store；CLI独立进程之间不共享缓存。

重复已展示段落返回空preview、already_shown及repeat_of，仍保留精确ref。响应预算省略、先前未展示的候选不会被错误标成“已看过”。用户可改查询/offset，或用`"refresh":true`重新获取完整预览；context.get等必需回读始终可用，没有次数封禁。

remaining_bytes使用完整JSON预算的保守余量，response_bytes_upper_bound明确是上界，实际返回仍严格按完整UTF-8 JSON限额。先省预览再省候选，省略数和重试位置可见。来源内各页最多20项、每源2–16KiB，整批2–64KiB。SQL/RPC有合作式期限；一个源失败不隐藏另外的结果。

## 一个状态入口

```powershell
.venv/Scripts/python.exe -m contextrail status --workspace D:/ContextRail --task self-use-01a161c7 --session host-01a161c7 --query-binding D:/ContextRail/.context-rail/clients/self-use-01a161c7/v1/query-sources.json
```

MCP对应`context.status`。它显示task/version/owner、存储中的当前需求及可核对的Bridge源、所选会话raw捕获数量、workspace知识队列、最近来源冲突/本读会话查询失败，以及最近native_context.prepared回执。捕获不等于知识保存，准备包不等于模型已消费；只读能力不等于控制出站请求。缺业务证据处保持unknown，不用旧心跳当在线证明。状态读取不发模型/recall请求。

原M recall仅在此适配器显式include_revision时返回目录token，普通调用不会携带整个目录版本列表。目录token用于缓存失效，不冒充笔记历史revision。

原记忆服务在空闲回收后重新加载，可能超过本地查询期限（本机绑定20秒、整批合作式期限24秒）。此时memory槽明确返回unavailable，task/events仍可用；原服务就绪后可再次查询。text只表示不用语义推理，原服务仍可能有冷启动成本；本阶段没有调整其资源回收策略。

本阶段统一消费者在tests/test_query_stage.py，应用及实际验收记录在openspec/changes/federated-context-query/verification.md。已运行的旧批次不在本阶段验收范围内。

## 跨会话经验审阅

用可信来源绑定选择同一工作区的 2–4 个原生会话。需要限定日期时，传入带时区的 `--since`（含）和 `--until`（不含）。从项目当前任务执行：

```powershell
contextrail experience-review --workspace D:/ContextRail --task my-task --session owner --query-binding D:/path/experience-sources.json --response-bytes 16384
```

审阅列出重复完成的步骤、重复出现的相邻两步操作和同一操作的重复失败。每个候选至少有两个独立原生会话的证据。Shell 按命令和执行环境匹配，桌面代码工具按捕获的脚本匹配。失败分类来自原时间线的启发式规则。候选包含调用和结果的精确 `memory.stream_get` 引用，可以通过[原生事件回读](NATIVE_EVENTS_USE.md)核对。审阅只读取已捕获的事件，输出供人工判断。

每个会话在选定时间范围内检查最近捕获的最多 400 条工具事件。`coverage` 给出较早事件是否省略，以及有多少次调用缺少可用的结果。桌面代码工具的包装层显示完成时，仍需捕获明确的子进程结果才能计入。未捕获、被策略隐去、超限、尚在运行或无法确认结果的调用，均留在覆盖信息中。用 `next_offset` 翻候选页，或缩小时间范围回看较早的事件。

要否决候选，用当前任务所有者和租约 epoch，带上审阅输出中的 `id`、`evidence_version` 以及同一绑定和时间范围。

```powershell
contextrail experience-reject --workspace D:/ContextRail --task my-task --session owner --epoch 0 --query-binding D:/path/experience-sources.json --candidate <id> --evidence-version <evidence_version> --reason "这个步骤只适用于一次性迁移"
```

原记忆库保留该次决定的理由、时间和证据版本。原样重送返回原决定。相同证据及其子集继续隐藏，审阅返回 `suppressed_count`。新证据会重提候选，并给出 `new_evidence_event_ids` 和上次否决理由。用户也可以在审阅命令中传入 `--reconsider <id>`，把仍有证据的指定候选放到结果首位，同时保留原决定。

## 导入本地资料并回读原生记忆

在运行导入命令的 Python 环境安装可选的文档解析器。查询和回读已存档文本可用核心安装。

```powershell
uv pip install '.[documents]'
contextrail document-import --workspace D:/ContextRail --task my-task --session owner --epoch 0 --file docs/reference.pdf
```

导入接受工作区内显式指定的 PDF、DOCX、XLSX 和 PPTX。项目捕获规则在读取前生效。资料按工作区、路径、原始内容版本和提取契约存档，同一版本重试不会再入学习队列。回执给出排队数和提取损失。排队之后由原有记忆服务处理，知识收录状态仍需单独观察。

PDF 保留页号，Word 保留正文段落与表格行列，Excel 保留工作表和单元格，PowerPoint 保留幻灯片、形状与表格行列。PDF 使用可提取的文字层，扫描图像需要单独 OCR。Office 图像、备注、嵌套结构或超出上限的内容通过提取边界和损失字段说明。公式保留公式文本及可用的缓存值。缺少缓存时会标明，解析器不会执行公式。旧式二进制 Office 文件可先转为对应的 Open XML 格式。 [PDF 文本提取](https://pypdf.readthedocs.io/en/stable/user/extract-text.html) · [Word 正文接口](https://python-docx.readthedocs.io/en/latest/api/document.html) · [Excel 只读模式](https://openpyxl.readthedocs.io/en/stable/optimized.html) · [PowerPoint 表格](https://python-pptx.readthedocs.io/en/latest/user/table.html)

在已有可信绑定中加需要的来源。以下示例同时启用两类来源。

```json
{
  "schema": 1,
  "workspace": "D:/ContextRail",
  "task": "my-task",
  "memory_home": "C:/Users/me/.codex/services/engineering-memory",
  "document_imports": true,
  "native_memory_files": [
    {"id": "claude-project", "client": "claude", "path": "C:/path/to/project/MEMORY.md"}
  ]
}
```

`context.query` 返回 `documents` 和 `native_memory` 两个来源。命中带有 `locator`、版本和 `ref`，可直接交给 `context.material_get` 或终端。

```powershell
contextrail material-get --workspace D:/ContextRail --task my-task --session owner --query-binding D:/path/sources.json --response-bytes 16384 --ref '<查询返回的 Ref JSON>'
```

资料回读取原记忆库的脱敏提取版本，原文件后来更新也能打开旧版。原生记忆只读绑定中的精确 Markdown 文件，最多绑定 8 个文件，每个文件最多读取 512 KiB 并检索前 5000 行。来源标记为 `client_auto_memory`，不入学习队列。文件变化时，旧 Ref 会提示重新查询。回读可用 `start`、`end` 指定处理后文本的 UTF-8 字节范围。资料检索最多扫描工作区最近存档的 48 个版本，超限会显示覆盖缺口，仍可用旧 Ref 直接回读。

设计参考了 ai-memory 的本地文档提取和 context-mode 的原生记忆检索。宿主绑定控制本项目的读取范围。 [ai-memory 文档导入](https://github.com/akitaonrails/ai-memory/blob/1c86aebc14addccc7ac875913d565c681bfa4a50/companions/ai-memory-importer/src/document.rs) · [context-mode 原生记忆查询](https://github.com/mksglu/context-mode/blob/a92cf6a77ac02971fb5fafe2155e5ee229491884/src/search/auto-memory.ts)

## 可逆整理近重复笔记

在可信绑定中指定原 `memory_home`。既有记忆服务应用本版适配后，`memory-consolidation` 可审阅同一工作区的 Basic Memory 笔记。请求可选 2–12 个精确标识，也可给一个查询以文本重合度挑选至多 12 个候选。

```powershell
'{"identifiers":["main/first-note","main/second-note"]}' |
    contextrail memory-consolidation --workspace D:/ContextRail --task my-task --session owner --query-binding D:/path/sources.json --response-bytes 32768
```

候选组要求成员两两相似。结果保留各成员的精确版本、独有行、原件引用和声明的关系。差异或关系超出展示预算时会给出省略数量。用 `{"action":"open","identifier":"main/second-note","note_version":"<version>"}` 回读同一版本，可用 `start_line` 和 `limit` 翻页。

确认后提交 `action: apply`、同一来源选择、`group_id` 与 `revision`，并传入当前所有者的 `--epoch`。可用 `representative` 选择组内任一成员。审阅视图中的折叠项仍标出冲突关系和差异数。原笔记与原关系继续保存。来源变化会展开已失效的组。提交 `action: undo` 加原组 ID 与版本即可撤销折叠，即使来源已经变化也可以撤销旧决定。

相似候选和折叠仅供审阅。默认召回继续按原笔记返回。聚类思路参考了 ai-memory 的整理设计。 [ai-memory 整理机制](https://github.com/akitaonrails/ai-memory/blob/1c86aebc14addccc7ac875913d565c681bfa4a50/crates/ai-memory-store/src/decay.rs)

## 从经验生成项目规则差异稿

先在 `experience-review` 中选择跨会话候选，再以同一绑定和时间范围提交其 ID、证据版本及一条拟写入的规则。目标可以是项目内已有的 `AGENTS.md`、`CLAUDE.md` 或 `SKILL.md`。

```powershell
contextrail experience-rule-draft --workspace D:/ContextRail --task my-task --session owner --query-binding D:/path/sources.json --candidate <id> --evidence-version <version> --target AGENTS.md --rule "构建前核对工作树和当前分支。" --response-bytes 16384
```

输出包含独立会话证据、目标路径、疑似冲突及其行号、`diff` 和 `reverse_diff`。冲突提示来自目标与上层项目规则的文本重合，需要人工判断。已否决的证据要用 `--reconsider` 显式重看，草稿会保留上次否决理由。证据版本变化时需重新审阅。

规则草稿由用户审阅后自行采用。采用后可对同一变更使用反向补丁撤销。原学习入口识别规则稿与整理报告为派生视图，保持证据和执行规则的独立性。参考来源是 ai-memory 的设计提案。 [规则提升设计](https://github.com/akitaonrails/ai-memory/blob/1c86aebc14addccc7ac875913d565c681bfa4a50/docs/design-rules-promotion.md)

## 在启动简报中使用个人默认偏好

既有记忆服务应用本版适配后，在可信来源绑定加 `"personal_profile": true`。普通 `brief`、Bridge 包及绑定的原生启动 Hook 会在预算有余量时附上 `personal_profile`。通过 `client-prepare --query-binding` 将该配置接到客户端。优先保留当前任务材料和现有历史返回。

视图从原记忆中读取带用户原话的已保留偏好。项目偏好留在原工作区。只有明确设为全局的记录能跨项目使用。项目中同主题的用户决定、当前任务中明确出现的主题及宿主配置 `profile_exclude` 中的主题会让默认让位。自由文本冲突提示采用主题匹配，始终以当前用户要求和项目规则为准。普通手写笔记如果缺少结构化用户来源或明确适用范围，需要显式记录后才进入默认视图。 [ai-memory 跨项目 profile](https://github.com/akitaonrails/ai-memory/blob/1c86aebc14addccc7ac875913d565c681bfa4a50/docs/cross-project-profile.md)

```powershell
'{"action":"view"}' |
    contextrail personal-profile --workspace D:/ContextRail --task my-task --session owner --query-binding D:/path/sources.json
```

用同一 `subject` 和新的 `event_id` 可更正默认。提交 `set` 或 `revoke` 时要附上用户原话 `statement`、适用范围 `scope` 与当前所有者的 `--epoch`。跨项目写入需显式使用 `"scope":"global"`。原样重送复用既有来源事件。

```json
{
  "action": "revoke",
  "scope": "global",
  "event_id": "withdraw-review-default-1",
  "subject": "review cadence",
  "statement": "我撤销之前所有项目默认简短评审的偏好。"
}
```

## 按需复用现有语义检索

统一查询的绑定默认继续使用 `"memory_mode":"text"`。验证过自己的查询场景后，可以显式改为 `"memory_mode":"adaptive"`。先走词法，路径、文件名、常见错误码、引号和布尔查询走精确通道。已有一条前列词法结果覆盖至少 80% 的词项时直接返回。

词法线索不足时，可复用原共享模型，最多查看 16 篇候选、64 个段落窗口并重排 8 项。一次批量查询最多尝试两次语义检索。单次尝试在段落间检查软期限。语义结果要在当前页增加候选才保留，模型不可用或当前页无增益时返回词法结果。`sources.memory.coverage.routing` 给出走过的路径、尝试状态与覆盖边界。旧服务缺少自适应入口时回退到现有词法接口。 [ai-memory 词法检索实现](https://github.com/akitaonrails/ai-memory/blob/1c86aebc14addccc7ac875913d565c681bfa4a50/crates/ai-memory-store/src/fts_query.rs)

本机实测限定到一篇已知偏好笔记。`Codex` 的词法检索命中，`云上编程` 的词法检索为空，现有共享 MiniLM 路径找回同一笔记。这条对照用于确认一个可复现的语义收益场景。
