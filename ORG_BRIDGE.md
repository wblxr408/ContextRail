# Rail 读取 Bridge 发布规则与来源导出

Bridge 持有规则、成员授权与使用账本。Rail 为一个明确绑定的任务按规则标识和版本读取当前发布状态。它不会因读取而登记使用，重复查询也不会在本地保留一份可继续使用的旧正文。

## 读取已发布的规则

宿主通过环境提供 Bridge 的固定服务地址、团队、业务范围、对应的四项 Rail 作用域，以及已有的成员或受托智能体凭据。将当前任务的实际 scope 取自 `python -m contextrail project-info --workspace .`。仓库工作树的 branch 字段可能是内部作用域标识；填写 project-info 实际返回的值。凭据通过运行环境传入，避免写入仓库、提示词或 MCP 参数。

```powershell
$railScope = @{tenant='local';project='integration';branch='validation';task='expense'}
$env:RAIL_ORG_BRIDGE = @{endpoint='http://127.0.0.1:8764';team='office';scope='财务/出差';rail_scope=$railScope} | ConvertTo-Json -Compress
# 宿主另外通过环境提供 BRIDGE_MEMBER_TOKEN。
python -m contextrail.org_knowledge --tenant local --project integration --branch validation --task expense --budget 1024 '差旅凭据' 1
```

与宿主同一作用域的已注册 MCP 会话也可以发现 `context.organization_rule`，例如传 `{"rule":"差旅凭据","version":1,"budget":1024}`。模型侧不能覆盖服务地址、团队、项目、身份和令牌。Bridge 每次验证当前凭据与项目权限。已被替代和撤回的版本仅返回状态；草稿不能按已发布版本读取。无法读取时无需根据本地旧记忆猜测正文。

## 重放跨仓验收

检出本分支与配套的 Bridge 信息管理分支。在 Rail 仓库根目录运行下列命令，并把最后一个参数替换为自己的 Bridge 仓库位置。验证辅助程序会在临时目录建库，生成当次凭据，并在 127.0.0.1 的随机端口运行实际 Bridge HTTP 服务。它每次调用真实 Rail CLI，新版本与撤权状态均从权威服务读取。结束后关闭服务并清除临时库。

```powershell
uv run --no-project --with prov==3.2.3 --with 'jsonschema[format]==4.25.1' python research/replay_bridge_exchange.py --bridge-checkout D:/sandbox/context-bridge-org
```

复演使用正式的带案例简表登记并冻结两个版本。每版使用各自的原文、可核对的引句与范围内外案例，由另一位成员发布。

[重放程序](research/replay_bridge_exchange.py)只把独立解析器和 JSON Schema 验证库用于验收，Rail 日常运行不需要这些包，也不需要 Bridge 仓库安装为 Python 依赖。首次验证可联网取得固定公开 Schema。离线时将 [W3C PROV-JSON Schema](https://www.w3.org/submissions/prov-json/schema) 与 [OpenLineage 2-0-2 Schema](https://openlineage.io/spec/2-0-2/OpenLineage.json) 的原文分别保存为 `prov-schema.json`、`OpenLineage.json`，向重放程序传 `--schema-dir <目录>`。依赖包也需要预先可用。

| 在验收中发生的实际操作 | 观察结果 |
|---|---|
| 在受保护项目中创建规则草稿、独立复核者发布 V1，授权成员及其受托智能体分别读取 | 草稿查询失败。发布后两者获得相同的中文原文与来源；未获授权成员被拒绝 |
| 按真实 UTF-8 序列化正文长度设预算 | 此例 V1 恰为 215 字节。215 返回完整结果，214 返回预算不足 |
| 多次读取后查账本；宿主随后显式登记一个结果使用 V1 | 单纯阅读后的使用记录是 0 条。显式使用和后续多次读取后仍是 1 条 |
| 发布修订 V2、回查 V1；再撤回 V2 | V1 仅返回 superseded；生效时 V2 返回新正文，撤回后仅返回 withdrawn |
| 移除成员项目授权，再用原成员和受托智能体凭据查询 | 两个身份都被拒绝。仍有复核权限的成员可以读取历史版本状态 |
| 登记三份业务结果，其中一份使用规则，一份由第一份派生，一份没有已知输入 | 解析器得到 1 条 use、1 条 derivation、3 条 generation 与 3 条 association。所有 3 个 JobEvent 均通过官方 Schema 验证。7 个编码标识都可映射回可读对象，1 份结果明确标为输入未知 |

这些是本机合成验收记录，证明了该安装下的跨进程协议、状态与权限行为。它们不衡量真实部门中规则是否正确、工作人员是否采纳了建议，也不代表任意第三方系统已接收导出。

## 两种交换格式

**PROV-JSON。** Bridge 导出包的 `document` 字段是标准文档。将它提交给 [W3C Member Submission 的 PROV-JSON 表示](https://www.w3.org/submissions/prov-json/) 所附 Draft 4 Schema，再用 [独立的 Python prov 解析器](https://prov.readthedocs.io/en/stable/readme.html) 反序列化。规则版本与业务结果是实体，任务结果的形成以活动表示。用于一项工作的规则标为 used，结果之间的来源关系标为 wasDerivedFrom。关联成员是业务登记信息；不会生成未观测的执行时间或模型调用。

**OpenLineage。** 上游的 [对象模型](https://openlineage.io/docs/spec/object-model/)区分描述作业的 JobEvent 与某次实际运行。导出 `events` 每项使用 [2-0-2 的 JobEvent 定义](https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/JobEvent)，独立逐项校验。eventTime 是导出该事件的时间；系统不会把它解释为某次运行开始或结束，也不会为未观测的执行制造 runId。规则版本可作为输入 dataset，显式登记的派生关系将前一项结果纳入另一项作业的输入。

下载包中的 `references` 是 Bridge 提供的对照表，以 job/dataset 的编码 name 为键。条目给出原始团队和业务范围，规则另有规则名与版本，活动及结果另有任务号、结果号。与 JobEvent 分开存放这一表，使接收方可在保留标准事件的同时展示原始标识。没有记录输入的输出列入 `unknown_inputs`，映射中的 input_coverage 为 unknown；存在已登记输入时为 recorded_links_only。这两种情况都没有声称掌握全部真实输入。向 OpenLineage 接收端投递时使用单个 `events` 元素，映射随导出档案另存；PROV 解析器则只接收 `document`。

## 用官方 MCP 客户端重放发现与读取

从 Rail 仓库根目录运行[独立回放](research/replay_org_rule_mcp.py)。程序用[官方 MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) 的 stdio 客户端启动两个真实 Rail 服务进程，通过随机回环端口查询同一个临时 Bridge 账本。两个任务在同一工作区注册，共用同一成员凭据，宿主只绑定其中一个任务。作者通过 Bridge HTTP 提供原文、适用和范围外案例，另一人以独立审核身份发布 V1。

```powershell
uv run --no-project --with mcp==1.30.0 python research/replay_org_rule_mcp.py --bridge-checkout D:/sandbox/context-bridge-org
```

在 2026-12-03 的本机回放中，绑定任务通过 `tools/list` 发现 `context.organization_rule`，按编号和版本读到「报销差旅须提交原始票据。」。另一项任务无法发现此工具，直接按工具名请求同一版本也得到 `access_denied`。审核人撤回后，已打开的第一个 MCP 会话再次读取 V1，响应保留编号、版本和 `withdrawn` 状态，没有正文或来源。发布后读取和撤回后再读取，账本上的使用记录均为 0 条。
