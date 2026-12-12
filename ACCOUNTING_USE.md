# 请求计量、回读统计与收益建议

D07/H03/D08为同一阶段。使用原R UsageLedger/request_usage/events、原M监听器，不启动模型或新observer。计量不会使Rail取得最终请求控制权；只有宿主实际提交的最终序列化bytes或usage才是该来源观测。

## 宿主最终请求

```python
from contextrail.accounting import HostAccounting

meter = HostAccounting(store, scope, packet.target.session)
receipt = meter.record_request(
    packet, observation_id="host-stable-observation-id",
    final_request=final_serialized_bytes,
    components={"system": [0, 100]},
    reserves={"unit": "tokens", "output": 1000, "safety": 200},
    usage=provider_response_usage, usage_format="openai_responses",
    request_id=actual_provider_request_id,
)
```

范围是最终bytes中的不重叠[start,end)，可命名system/tools/history/working_set/other；未归类字节含格式开销。调用方只有知道实际位置才提供范围。final_request未提供时final_request_bytes为null，packet字节只显示为关联包，不能补成最终请求量。计量库只保存数字/标识/来源，不保存请求正文。

宿主可传SDK可信token_counter(bytes)回调和counter_id；未运行真实计数器或没有reported usage时input_tokens为null，bytes不换算token。测试中的fixture counter仅证明回调接线，不证明实际模型分词。RequestBudget现在带unit，必须与Compiler的显式measure/unit一致；预留是计划值，按自己的unit保留，不和观测输入混加。

OpenAI usage的cached是input子集、reasoning是output子集，不重复相加；缺cache-write或其他字段为null。依据[OpenAI usage说明](https://developers.openai.com/api/docs/guides/agents-api/observability)与[输出token计数](https://developers.openai.com/api/docs/guides/token-counting)，2026-10-23实读。这里不进行费用换算。

原request_usage以observation_id在scope/session内幂等；不同计量/packet/usage/身份复用ID拒绝。因不留正文，不验证等长payload是否异内容；这是计量回执身份，不能代替业务执行幂等或请求签名。实际不同请求/attempt使用独立观测ID，provider request_id仍遵守原唯一约束。旧聚合账本与请求账本分别呈现，避免不明重叠和跨unit相加。

## 问询和回读

`context.metrics` 同时读取宿主请求与任务问询阶段的回执。一次问询共用 run_id，每次模型调用单独记录。缺失的用量和价格返回 null。数据库忙时留意问询结果中的 `unrecorded_model_calls`。工具观测按逻辑调用统计，`view=task_cost` 计入重试。批量回读仅加总实际交付的子项。

分页请原样传递 `continue.arguments`。CLI 分别使用 `--request-offset` 和 `--tool-offset`。旧 `offset` 仍可设置两个流相同的起点。页预算太小且两个流都无法前进时，增加预算后从原位置继续。

## CLI与只读统计

宿主将asdict(Packet)保存为JSON；只读MCP不能提交usage或改变宿主路径。

```powershell
.venv/Scripts/python.exe -m contextrail record-request --workspace D:/ContextRail --task self-use-01a161c7 --session host-01a161c7 --packet packet.json --input observation.json --final-request final-request.bin
.venv/Scripts/python.exe -m contextrail metrics --workspace D:/ContextRail --task self-use-01a161c7 --session host-01a161c7 --query-binding D:/ContextRail/.context-rail/clients/self-use-01a161c7/v1/query-sources.json
```

observation.json 包含 observation_id、components/reserves，以及可选的 usage、usage_format、request_id、run_id、attempt 和 latency_ms。还可提供 `timestamp`（请求发生的 Unix 秒）、`price_version`、`request_cost`（USD）、`ttft_ms`、`tool_calls`、`retries`、`error_code`、`strategy` 和 `model_revision`。provider 由已注册的 Packet 目标标识，`at` 是账本接收时间。旧行在 schema 11 迁移后保留原数值，新字段为 null。

已发出的请求按原快照身份入账。快照内容完整性和 scope 归属仍需校验，证据后来过期、撤销或被替换不影响记账。读取历史原文仍执行原有可用性检查。账本回执重试需要保持同一观测 ID 和测量数据。

`UsageLedger.totals` 汇总两个账本。不同单位分别列在 `by_unit`，每项含有值的样本数和观测小计。用量单位不一致或某字段缺失时，相应总量为 null。宿主应选择一条记账路径记录每个实际请求，旧聚合行没有 provider request ID 可用于跨账本去重。final-request 文件是宿主已序列化的实际输入，账本只保存测量数据。MCP 的 `context.metrics` 提供分页查看。

既有MCP adapter记录工具应用结果JSON的returned_bytes、context.get原文窗口readback_bytes和执行该工具的elapsed ms；这些是应用层返回，不是整个JSONRPC wire，也不代表provider输入。capture-result保存raw/returned关联同source_call_id，raw去重计来源体积，重复响应和后续回读分别保留。索引source bytes是存储/处理量，不是节省。SDK显式meter.call_tool可绑定request_observation_id，原MCP不知道provider request ID时保持null。

工具计量沿用原events，MCP重连后仍可读。存储失败不影响原工具结果，当前reader会显示measurement_not_persisted，跨进程未记录范围仍unknown。失败读取的returned/readback不填成功的0。没有成对最终请求对照时provider_input_savings/cost_savings始终null，不用首次小预览减去raw后声称整体收益。

## 原生usage来源

Codex token_count通过原JSONL owner捕获为usage.reported。适配context-mode usage.ts字段解析，但不复制其reasoning重复相加、缺失补0、按行索引第二游标或pricing。last与cumulative分别保存；相同计数的不同物理记录仍是不同来源事件，原生ID不存在时用既有文件generation/offset身份，重放不会新增。

context.metrics读取query binding限定的workspace/精确会话最新200份报告，展示最近已报告cumulative，不逐条求和，不归给未观测的Rail request。info=null保留unknown；无来源保持not_configured/未观测。旧token_count不默认全历史补读。native_reported不是最终账单，本阶段不推断Claude原生usage或其他客户端的私有格式。

## 摘要与缓存建议

```json
{"action":"compaction","trigger":"budget_pressure","unit":"tokens","before_input":1000,"after_input":500,"future_turns":1,"generation_cost":600,"validation_cost":50,"expected_recovery_cost":100,"cache_loss_cost":50,"cache_write_cost":0}
```

交给context.efficiency或CLI efficiency --input proposal.json。所有量使用同一声明unit，成本是显式估计，不是已节省事实；缺任何成本/轮数时insufficient_data，未知不补0。未来净收益=(before-after)*future_turns-生成-校验-回读-缓存损失-写入，严格为正才consider，否则keep_current。break_even_turns给出严格正收益所需最少轮数；复用原CompactionEstimate。

触发仅phase_boundary/source_changed/budget_pressure/recovery_spike/explicit_request，turn_count本身保持原包。结果只读，不生成摘要/缓存，不启动模型。当前调用的回读量可作为下一次成本估计的证据，但不会把历史回读字节自动换算未来token或费用。

宿主可显式使用`CompactionLifecycle.begin_if_efficient(scope, lease, snapshot, proposal)`：未知或非正收益返回kept_current、无compaction记录；正收益只准备原有生命周期，仍不调用模型。`CacheLayoutPolicy.compile_if_efficient(..., proposal=...)`依建议选择原layout或当前普通包，provider_cache_hit保持unknown。二者是主机SDK接线；MCP的efficiency始终只读，原手动begin仍是主机明确操作。

当前阶段契约tests/test_request_accounting_stage.py；结果见openspec/changes/observed-request-accounting/verification.md。

## 按实际回读热度预取可选材料

在同一任务下，先用 `context.get` 回读所需原文。MCP、JSON-lines `serve`、CLI `batch-read` 和显式使用 `HostAccounting.call_tool` 的 SDK 宿主会记录实际返回的窗口。批量响应只计完整返回的原文，同一批对一个窗口只贡献一次观测。预览、编译、失败读取和仅在批量内部加载后被省略的内容不增加热度。

```powershell
contextrail read-heat --workspace D:/ContextRail --task my-task --session owner --snapshot <snapshot>
contextrail continue --workspace D:/ContextRail --task my-task --session owner --snapshot <snapshot> --budget 8192 --prefer-frequent-reads
```

MCP 用 `context.read_heat` 查看现行快照的热度和建议。用 `context.list` 的 `prefer_frequent_reads: true` 查看排序后的可选目录。Bridge 包可用 `bridge-packet --prefer-frequent-reads` 或 MCP `context.packet` 的同名布尔参数。自管 SDK 可为 `Compiler.compile` 或 `ContextController.compile` 显式开启。

热度只匹配同任务、同 revision、字节范围相交的成功回读。最近 90 天最多使用 2000 条回执，每条按 7 天半衰期折算。没有观测时显示 `unobserved`。显式优先级先于热度，同优先级的可选材料按热度排序。共享成员的依赖组按一个单元装载。超出预算时，原文继续由 `context.get` 精确回读。

低热度建议供人工复核。至少有一次可见的回读且最近一次距今已满 21 天，才可能建议降级或合并。回执达到扫描上限时保留覆盖提示并暂停此类建议。必读材料、现行任务条目的来源、依赖组成员和 Bridge 导出的权威原件有保护原因。该入口不执行整理，原有过期、失效和删除规则继续各自生效。

这个视图使用 Rail 保存的任务材料和宿主回执。独立 Basic Memory 阅读以及是否进入模型的最终输入仍是未知。半衰期思路参考了 [ai-memory 的保留公式](https://github.com/akitaonrails/ai-memory/blob/1c86aebc14addccc7ac875913d565c681bfa4a50/crates/ai-memory-store/src/decay.rs)。

## 完整任务成本

每次实际发送模型请求都提交各自的 `record-request` 回执，包括超时和失败。重送同一份回执沿用原 `observation_id`；重试模型请求使用新的回执 ID，沿用业务 `operation_id` 并递增 `attempt`。可用 `phase` 标注 task、retrieval、recovery 或 summary。记录各次实际计量或价格表估算的 USD，并保留已有计价版本；缺少的费用和 token 留空。只知道内部重试次数时，报告保留已观察费用和缺口。

任务结束后，当前写入宿主提交最终状态与独立统计的实际模型发送次数。该回执可重复提交，冲突的终态会被拒绝。读者通过 MCP 的 `context.metrics({"view":"task_cost"})` 或 CLI 查看整个任务。

```powershell
contextrail record-task-outcome --workspace D:/ContextRail --task my-task --session owner --epoch 0 --status succeeded --request-attempts 3
contextrail metrics --workspace D:/ContextRail --task my-task --session owner --view task_cost
```

`known_cost_usd` 是已观察请求的小计。终态申报和独立请求行对齐、没有待分摊旧账或只报次数的内部重试、各次费用齐全时，才给出整个任务的费用。每个任务范围最多贡献一个成功任务，失败任务保留费用；汇总多个任务时，将全部任务费用除以成功任务数，若任一任务费用未知，总费用也未知。缓存命中属于输入子项。工具字节和本地工具耗时分开记录，外部自行产生的工具费用需由对应提供方计量。工具尝试来自实际调用；旧记录中的重复传输无法回溯。原生累计用量仍以原来的会话视图展示。
