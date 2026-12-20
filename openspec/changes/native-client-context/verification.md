# Native client context：实际验收

## 2026-12-14 新会话的实际请求

本机切换到第 12 代 native-paths-20261214-26d7f，存储版本仍为 11。使用原有项目入口、注册表与会话名单。修复前，Windows 扩展盘符路径会导致已登记任务或文件历史漏配。另一处故障在用户级个人记忆命令。Codex 项目钩子已能静默完成时，个人记忆仍因 PowerShell 解析失败而退出。最新截图没有事件时间和来源，无法据此判定具体触发点或已有横幅的状态。

用桌面版随附的 Codex 0.177.4 创建未绑定的临时会话，向本机一次性接收端发送请求。接收端仅记录引用、消息角色与计数，返回固定答复，无模型推理。核对独立钩子结果及请求中 developer 消息的 readback 来源。项目钩子没有返回提示。10 个生效钩子中项目和用户各 5 个，均由原生客户端报告为已启用且受信任。

| 场景 | 当次新增知识引用 | 请求内该来源总数 |
| --- | ---: | ---: |
| 未绑定会话询问自动注入 | 1 | 1 |
| 换种说法再次提问 | 0 | 1 |
| 无关话题 | 0 | 1 |
| 通过原生压缩后再次命中 | 1 | 1 |
| 再次追问 | 0 | 1 |
| 扩展盘符路径的新会话 | 1 | 1 |
| 其他工作区的新会话 | 0 | 0 |

两端实际项目命令共回放 40 个不适用事件，均返回空对象且标准错误为空。对真实任务库副本的 README.md，首次从扩展路径读取各得 3 条可回读历史，改用普通路径重读返回空对象。46 项 Rail 行为回归和安装后复跑的 6 项通过。Claude 验证到命令输出。以上证据均不等于模型已采用，也不更改旧会话的界面记录。

本机证据目录为 D:/ContextRail/.artifact-work/native-routing-20261214-26d7f。native-direct-answer.json 记录上表，before-app.json 和 after-app.json 记录用户记忆命令修复前后，active.json 和 active-readme.json 记录项目命令与历史，activation.json 记录发布切换。回到第 11 代时使用下列受代次保护的操作。个人记忆有独立回执，见 upgrade-personal-memory 的设计。

```python
from pathlib import Path
from contextrail.runtime_release import activate

activate(Path("D:/ContextRail"), "quiet-hooks-20261214-30b8c", expected_generation=12)
```

## 2026-12-14 原生钩子误报与文件历史开销

两张截图对应不同分支。未匹配工作区或会话时，原实现向客户端返回 systemMessage。已绑定主会话执行普通命令时，预工具钩子也把缺少可靠文件路径当作警告。多条钩子可以分别返回提示。截图本身无法判定当次是哪一个绑定条件不满足。

| 两端回放范围 | 每版事件数 | 旧版警告 | 本机新版警告 |
| --- | ---: | ---: | ---: |
| 原项目配置中的 Codex 和 Claude 命令，合成新会话，含其他工作目录、子会话、工作区外文件、普通命令和压缩 | 32 | 14 | 0 |
| 原任务库隔离副本，三种会话模式，已登记身份的非文件工具、动态包装、无历史路径，以及 explicit 未登记身份 | 20 | 20 | 0 |

第一组切换前、候选版本、切换后都实际执行。切换后 32 条输出均为空对象，标准错误为零字节。第二组在副本中临时关联测试身份，未产生任务或文件交付记录。原生客户端界面中的历史横幅不会被回放清除。上述结果只说明钩子返回了什么，不能据此推断模型消费或界面展示。

在隔离的 Rail 副本上只读查询实际绑定的 README.md 原始时间线。两端自动提醒各自从 6,981 降到 2,203 个 UTF-8 字节，减少 68.4%。同样保留最近 3 条精确引用，全部可通过 context.history_details 读回。按 recover 参数可读到该文件的 10 条历史。重复读取、从其他子目录读取同名文件均无输出。这个结果来自一个文件，其他文件的压缩比例随来源而变。

测试先复现原警告、写锁阻塞、命令目录误判、压缩等待重复提醒和不完整的记忆预算。并发三次读同一文件只交付一次。模拟进程未确认后重试、新压缩到达、来源损坏及修复、有效任务恢复和权限保持均通过。组合钩子只剩个人记忆时，原先 10,000 字节预算仍会输出 96,082 字节。新版限制整个响应，预览不领取完整记忆回执。两项已有测试原先复用了已经完成首次交付的会话，现分别验证独立首次交付及同一会话后续行为。

本机运行 44 项相关行为测试，全部通过。安装后从受管工作区复跑其中 4 项，覆盖登记会话和客户端隔离、普通工具前的压缩恢复与重放、失效来源修复后恢复、仅剩记忆时的传输上限，全部通过。离线构建和 native-client-context、claude-mem-self-use-ergonomics 两项 OpenSpec 严格校验通过。按用户约束仅运行适用行为回归，未执行全部旧套件、启动探针、文件存在性、哈希、导入或措辞检查。

### 本机部署和回退

在 codex/integrated-context-runtime 现有工作树本机完成构建和验收。新版本 quiet-hooks-20261214-30b8c，代次 11，原库版本 11，沿用 23 个已有界面资源。保持原有项目命令、注册表、全局个人记忆、客户端信任和会话名单。每次独立启动的钩子已经使用新版本。未中止现有长连接进程。

本机记录保存在 D:/ContextRail/.artifact-work/quiet-hooks-20261214-30b8c。before.json、candidate.json、after.json 是第一组回放，registered.json 是第二组。对应的 readme 记录只保存计数、时间及输出字段。activation.json 记录切换和备份位置。

如需只回退本次钩子修改，可从受管工作区使用下面的版本选择操作。后续已有新代次时会拒绝覆盖。当前保持新版。

```python
from pathlib import Path
from contextrail.runtime_release import activate

activate(Path("D:/ContextRail"), "knowledge-scope-20261214-c4ad7", expected_generation=11)
```

## 2026-12-14 旧任务误注入与可选证据

Codex 在这次知识库会话压缩后实际返回另一项工作的旧 TODO。个人记忆没有重新检索，项目钩子却按工作区恢复了 12 段任务材料。本机 Rail 已准备记录为 21,861 字节，随后记录了输出完成。原生事件序号 434745。旧工作区同时启用两个客户端的 current_hook，本次会话没有列在固定任务的三个原生会话里。

在隔离的 Rail 库里回放该事件。保留事件身份、序号、来源、任务证据与所有者，只替换副本工作目录，清掉副本中该次已完成的交付记录。下面的字节数只计 additionalContext 的 UTF-8 内容。临时路径长度和外层协议造成它与本机整条记录的差异。

| 情形 | 压缩恢复 | 随后问“为什么知识聚类太散？” |
| --- | --- | --- |
| 原版本，沿用工作区任务 | 12 段，19,630 字节 | 15 段，9,881 字节 |
| 新版本，未关联主会话 | 0 段 | 0 段 |
| 新版本，在副本中明确关联此会话 | 8 段，12,944 字节 | 2 段，3,039 字节 |

新版已关联组的全部 8 个必需引用、版本和字节范围与原组一致。追问只返回讨论聚类现状和候选组的两个片段，正文各 99 和 155 字节。旧版把“为什”和“什么”重复作为相关性线索。另有旧表格正文 7,432 字节，仅因通用词就会整表返回。手动查阅仍可取得完整来源。

额外做了一次固定快照压力对照。工作区事件截至 433088，选 101 条去重、剔除敏感信息和元数据的短问题，统一当作已关联同一旧任务，各自独立编译。原策略有 100 条返回可选证据，共 1,268 段正文、263,530 字节。现策略 30 条、50 段、23,390 字节。这里不含必需任务、传输元数据和个人记忆。样本用于开发，包含其他任务，也不是真实用户采用率。仍有歧义，例如“帮我重新连接”在已关联的旧任务里会命中笼统的连接资料。新会话不继承这份任务。窄词法规则可能漏掉无字面交集的同义表达。

以机器上实际配置的命令分别运行 Codex 和 Claude 七个事件。新会话项目钩子都没有送出旧任务，个人记忆对 input_tokens 未报告如何计量各送出 666 字节，来源为 2457，视频问题静默。虚拟会话未进入监听器时同一问题允许重发。使用同一来源和审阅记录的独立副本，让原监听器逻辑登记两端历史，重放首次、重复、原生压缩后首次和再次重复，均为 666、0、666、0 字节。未确认压缩代次时优先保证可恢复性。未据此推断模型已经采纳。

本次先复现范围和检索失败，实施后 tests/test_task_delivery_scope.py 的 18 项及 20 项相关既有回归通过。覆盖已登记身份、子会话、文件历史、升级遗留事件、两端去重、错误任务覆盖、分组预算、必需证据和手动检索。按本机开发约束只执行行为用例与必要项目检查，没有运行整套旧测试或单独的启动、存在性、哈希、导入和措辞检查。更早的三项失败另记录在 Bridge 的 upgrade-personal-memory/design.md。

### 部署和回退

在本机 codex/integrated-context-runtime 工作树以 uv build --wheel --offline 构建，沿用原布局与已有 UI 资源。发布目录 knowledge-scope-20261214-c4ad7，上一版 39b6ff1e3d9c，运行时选择代次 10。未修改数据库结构、任务白名单、已登记的命令或客户端信任。现有长连接进程保留其已加载代码，本次修改由每次新开的钩子进程取得。验收计数与配置位于本机 D:/ContextRail/.artifact-work/knowledge-task-scope-20261214-b7e26 下，bounded 子目录保存部署和回放记录。

如需只恢复本次 Rail 变更，先在本机恢复原注册表再切回旧版本。使用原工具的写入保护，遇到后续变动先核对，勿覆盖新配置或新数据。以下代码供回退时使用，本机保持新版本。

```python
from pathlib import Path
from contextrail.client_config import locked, registry_lock, replace_files
from contextrail.runtime_release import activate

root = Path('D:/ContextRail')
backup = root / '.context-rail/runtime-backups/fd500f9b11fa444c8622a27285beb007'
registry = root / '.context-rail/clients/self-use-01a161c7/v1/registry.json'
with registry_lock(registry):
    with locked(root):
        replace_files(root, [(registry, (backup/'registry.live.json').read_bytes(),
                              (backup/'registry.before.json').read_bytes())])
    activate(root, '39b6ff1e3d9c', expected_generation=10)
```

## 2026-10-23追加：Codex当前任务Hook已观察

本轮“直接下载开源项目再适配”的turn，宿主实际注入contextrail.native-context/v1。origin.native_session=`01a161c7-38d2-7333-a025-9d0be8d6a62a`、turn_id=`01a1668c-0314-7980-8189-ed86da2fecd0`；任务快照`006cb969bd7140299abfeebd526af341`、必需R001/R002/R003及精确目标可见。

只读核对实际库events sequence111的native_context.prepared，session/turn/snapshot与宿主包一致，returned_bytes=9014。新增任务Hook激活缺口由本次实际证据关闭，以前失败保留。Codex main仍委托独立原生Hook，本次memory_status=`provided_by_existing_native_hook_not_observed`、memory_chars=0；不声称同一封装已观察main，不声称替换原生历史。

结合下文双端真实MCP任务包/冷页、Claude完整任务/main组合及Codex原独立main正向证据，A06逐端适配闭环完成。未增加模型调用或再次要求信任。下文为原始验收历史。

2026-10-22，本机 Windows，沿用现有 Codex / Claude 登录与模型设置。该 change 对应 A06/A08；整体持续 TODO 目标仍 active。

## 当前消费者契约

`tests.test_native_client_context` 覆盖双端生成配置经官方 SDK 实际 stdio 读取任务包及冷页、越权参数拒绝、reader 无写权、owner/version/freeze/source 边界、完整外层 UTF-8 预算、记忆一次调用/失败/超时、禁用原样透传、任务专用记忆覆盖撤销、配置保留及重复应用。

初始 RED 是缺少命令与 context.packet。安装合并用例同样先观察缺命令 RED，再实现；fixture 的 Windows read_text 编码随后显式修正为 UTF-8。

当前新增原生适配最初 11 项全部通过，22.832s，无跳过。真实 main 正向召回用例调用安装中的 Hook formatter 与既有共享 runtime 的显式 text 模式，未创建私有服务。测试内的其他记忆命令是可控子进程夹具，用于预算、次数与失败边界；不能把夹具当成真实 main 证据。

随后真实 Claude 会话暴露 additionalContext 文件预览边界。新增当前用例先 RED：13472 UTF-16 units 超过原生 10000 限制；实现第二重上限后同一用例 GREEN，1.260s。完整任务放不下时阻止；仅裁剪可选历史。[官方原生规则](https://code.claude.com/docs/en/hooks#add-context-for-claude)

该修复后最终当前批次 **12 项通过，19.386s，无跳过**。

## 原生客户端与传输证据

本机忽略目录 `.artifact-work/native-client-acceptance-20261022-1240/` 保留 argv、JSONL、stderr、最终输出与解析摘要。公共可审阅入口为 `examples/native_client_acceptance.py`。临时审计脚本只重读已有日志，不新增模型调用。

| 观察 | Codex exec | Claude -p |
|---|---|---|
| 真实原生客户端调用 context.packet | 成功 | 成功，客户端名称映射为 context_packet |
| 精确任务目标在工具响应中 | 成功 | 成功 |
| context.get 冷页工具响应保留 CRLF | 成功 | 成功 |
| 模型最终 JSON 逐字符回显 | 成功 | 失败：CRLF 被归一化为 LF |
| 该次退出 / 耗时 | 0 / 73.25s | 0 / 37.94s |

原始 strict `passed` 没有改弱：Claude 仍为 false。分别保留 wire 与最终生成结果，不能以工具传输正确推断模型永远逐字复制。

Claude 首次原生接线曾因 Windows Hook command 未使用正斜杠而未运行，修正后 native session 与现有 Store 的 `native_context.prepared` 可关联。该审计证明处理器准备输出，不能单独证明模型读到完整内容。此前长提示触发 main hybrid/text 的 18 秒期限，状态明确 timed_out、memory_chars=0，未声称成功组合。

项目会话 `a428948e-0672-4a17-aa04-07a8c519b733` 后来实际返回 main 历史 5166 字、returned_bytes=18163、memory_status=returned，证明原服务组合成功；但超过 Claude 原生字符限制，模型只看到了前 2000 字预览，未见 origin。此结果促成上面的 RED→GREEN 修复，不能当作完整注入通过。

修复后的项目会话 `304505f0-a008-4dfc-9580-853114a21b39` 耗时 27.94s、exit0。真实 Hook 回执：memory_status=returned、memory_chars=3095、memory_truncated=true、returned_bytes=14199。模型从注入中回显的原生会话 ID 与实际 session/回执完全一致，并给出精确任务目标及真实 main 来源 `main/codex/context-rail/codex-checkpoint-2026-10-22-t11-57-06-z-context-rail-selected-batch-verified-with-timestamp-boundary`；Claude 项目完整任务与历史组合已实际观察通过。

## 实际项目布局与开关

本项目已创建独立 ongoing task `self-use-01a161c7`，owner `host-01a161c7` epoch 0，精确快照 `a558284943e241eab297739aca0864f2`。本机 receipt `.context-rail/active-native-client.json` 指向真实 bundle、单一源码 runner、registry 与数据库。合并写入项目 `.codex/config.toml`、`.codex/hooks.json`、`.mcp.json`、`.claude/settings.local.json`，保留其他设置并保存变更前备份。

Codex 原有独立用户记忆 Hook 继续运行，新增处理器用 --native-memory 避免重复调用；Claude 在绑定启用时显式使用 task-only text helper，停用恢复原命令。未改个人模型、凭据、共享服务和监听器。

另一次真实停用验收使用独立 registry 副本：停用 Rail 后原 main 返回历史，无 Rail envelope；同一 Bridge snapshot 仍可完整编译精确目标。结果保存于 `disabled-live-main-summary.json`。源码/配置/不可重建数据库与可重建本机输出位置见 NATIVE_CLIENTS.md；没有复制第二套 Bridge 或后台监听器。

## 构建与限制

`openspec.cmd validate native-client-context --strict` 通过，`git diff --check` 通过。wheel 使用 `uv build --wheel --offline --no-build-isolation --out-dir dist --python C:/Users/wblxr/anaconda3/python.exe` 成功；已有 bdist_conda 入口缺 conda.auxlib.packaging 警告非致命。最后的 Claude 字符上限修复之后已重新构建成功。

没有执行旧批次/全项目回归，也没有运行 smoke、校验和或启动探针。新增文件与现有修改均未提交/推送。A06 只有在两端原生实际接线及必要记忆组合证据齐备后才勾选；用户已经表示完成 Codex 原生审阅，仍以实际调用确认激活，不能直接写信任记录或使用绕过参数。

用户两次报告已信任新增项目 Hook。之后最后一次 Codex 原生 exec（--no-daemon，无绕过参数）会话 `01a163cc-0c2f-7b12-bbec-5fa59a3c124f` 退出0、68.47s，原 main 历史来源可见，但新增任务 Hook 没有 native_context.prepared 回执，模型的 hook_native_session=unavailable。此前只读打开原生 /hooks 看到两项 UserPromptSubmit：旧用户记忆 Trusted，新增项目项 New hook - review required。用户后续确认与本机实际调用仍未吻合，激活保留 not_observed；没有再次请求相同确认、写信任记录或重复付费调用。协议/MCP读取成功与此缺口分别保留。
