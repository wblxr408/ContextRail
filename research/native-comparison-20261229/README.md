# ContextRail 与原生客户端对照 · 2026-12-29

**没有证据证明两套项目综合超越原生。** 已知且很短的固定要求用原生项目说明最快。Rail 能从有版本的任务资料恢复要求，Bridge 能按需取回项目记忆。它们同时启用时，向 Codex 送达一样两条要求的成本仍高于直接写进 AGENTS.md。大原件小窗口回读的收益最稳定，适合保留。新会话排序作为可选 SDK，未替换默认检索。

机器为 Windows、Ryzen 9 7940HX、16 核 32 线程、15.2 GiB 可见物理内存。Rail 基线 `08a8f289`，Bridge 基线 `6c8a468`，工作树分别为 `codex/integrated-context-runtime` 和 `codex/unified-bridge-delivery`。现场 Rail 发布指针为第 22 代，Bridge 部署回执较旧，但其 memory_cli.py 已有基线的 Codex 空事件优化。候选代码在隔离配置运行，未替换日常客户端或记忆库。

## Windows Codex CLI 0.177.4

[原始时序和送达结果](native-codex.json) · [运行器](../../tests/measure_codex_native.py) · [Claude Code 与 Bridge 专项数据](https://github.com/wblxr408/context-bridge/blob/codex/unified-bridge-delivery/docs/native-comparison-20261229.md)

真实 `codex exec` 每次新进程，使用本机回环 Responses 服务和固定响应。原生组使用隔离配置目录下的 AGENTS.md。每组预热一次，正式 20 轮，每轮七组随机排列，种子 273。每轮要求模型端收到正确的最新纠正及对应规则，不出现外项目资料，且最终客户端输出与请求观测一致。表中成功数指实际送达指定资料的次数。检查内容和输出均采用合成资料。仅加载 UserPromptSubmit，不含所有生产 MCP、其他扩展和长期服务的开销。

| 模式 | 任务要求 / 记忆命中 | 请求到达 P50 / P95 ms | 命令完成 P50 / P95 ms | CPU 中位 ms | 进程树峰值提交量中位 MiB | 请求中位 B |
|---|---:|---:|---:|---:|---:|---:|
| 原生空配置 | 0 / 0 | 376 / 476 | 2243 / 2305 | 539 | 131.8 | 48,957 |
| 原生 AGENTS.md | 20 / 20 | 386 / 485 | 2249 / 2312 | 477 | 131.6 | 49,162 |
| Rail 旧版 | 20 / 0 | 900 / 1074 | 2245 / 2296 | 1031 | 241.5 | 56,290 |
| Rail 新版 | 20 / 0 | 888 / 1061 | 2252 / 2300 | 1078 | 240.6 | 56,283 |
| Bridge 新版 | 0 / 20 | 1049 / 1153 | 2250 / 2281 | 1180 | 192.6 | 49,466 |
| 两套旧版 | 20 / 20 | 1114 / 1179 | 2252 / 2292 | 1836 | 295.7 | 56,798 |
| 两套新版 | 20 / 20 | 1087 / 1180 | 2238 / 2287 | 1719 | 293.5 | 56,791 |

140 个任务均按各自配置送达，无跨项目内容。新组合每轮比原生文件组都晚发出请求，配对差中位数 683 ms。与旧组合比，20 轮中 12 轮更早，差值中位数仅 20 ms。各组串行完成速率均约 0.44 次/秒，完成时间接近不能抵消请求发出前的等待。Rail 单用的 CPU 中位值增加，未观察到稳定的全面提升。测试按次串行，期间另有低优先级检索测量和部分回归，尾时延有主机噪声。P95 取最近秩。

客户端资源以 [Windows Job Object](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_extended_limit_information) 计入整棵进程树，包含进程创建和测量用 Job 分配，排除外部回放进程。CPU 为用户态加内核态累计时间。请求到达测至本地服务读完并解析请求。请求字节含序列化外层与工具等信息。没有测模型推理、网络、账单、持续桌面进程驻留、并发饱和或长期泄漏。独立场景数小，重复运行只用于固定条件下看时延分布。

### 已实施的改动

- 实际 Hook 调用的剖析显示，CLI 为每次事件创建 89 个子解析器，仅参数解析器构造在该样例约 80 ms。现按确切命令构造所需项目参数，沿用完整参数校验。独立原生记忆已处理或没有组合记忆时跳过重复的数据库代际查询，最终送达仍核对绑定、版本与回执。参照 [Codex 的 Hook 事件和信任规则](https://developers.openai.com/codex/hooks/)。
- 原件大于 1 MiB 的窗口读取和超限请求改用 [SQLite 增量 BLOB 读取](https://www.sqlite.org/c3ref/blob_open.html)。每块 128 KiB，在一致读事务内核对整个原件并计算行号，只保留所需的窗口。查询超限仍验证来源、访问权和失效状态。同一事务内可复用已验证元数据，发生写入即停用复用，开过可写 BLOB 的连接也停用。完整读取仍需返回原件大小的内容。修正切片从 CRLF 的 LF 开始时行号多算一行的问题。

## SQLite 回读

[旧版逐次记录](window-before.json) · [新版逐次记录](window-after.json) · [复现脚本](../../tests/measure_large_window_reads.py)

Python 3.11.7，SQLite 3.41.2。每个场景独立进程，热文件缓存，每组 30 次。大小为 64 KiB、2 MiB 和 8 MiB 加 1 字节，共 15 种场景。先测旧版再测最终版。进程峰值工作集与前表的进程树提交量单位含义不同。表中大原件均指最后一档。回读一个窗口为 256 B。工作集包含解释器和 SQLite，不含建库进程。

| 场景 | P50 旧 → 新 ms | P95 旧 → 新 ms | 进程峰值工作集 旧 → 新 MiB |
|---|---:|---:|---:|
| 64 KiB 单窗口 | 0.174 → 0.203 | 0.222 → 0.264 | 27.72 → 27.81 |
| 2 MiB 同事务四窗口 | 1.65 → 1.10 | 1.93 → 1.17 | 32.90 → 30.43 |
| 大原件单窗口 | 10.75 → 10.50 | 13.85 → 12.20 | 51.02 → 36.61 |
| 大原件同事务四窗口 | 44.82 → 17.03 | 66.35 → 21.16 | 51.07 → 36.56 |
| 大原件独立四窗口 | 59.77 → 46.60 | 87.57 → 52.80 | 51.05 → 36.49 |
| 大原件按词定位及全局行号 | 43.18 → 19.88 | 50.01 → 21.97 | 51.50 → 36.57 |
| 大原件完整读 | 12.70 → 13.42 | 16.82 → 16.95 | 51.08 → 43.22 |

同事务四窗口的平均 CPU 从 47.40 降至 16.67 ms，另一次非计时采样的 Python 分配峰值从 8,199 KiB 降到 131 KiB。普通、显式大范围、聚焦、偏移聚焦四种超限请求，约 17 MB 原文的 Python 分配峰值从 17.0–17.1 MB 降至 136–138 KB，均拒绝超限。小原件与完整读取不保证更快，微秒级 CPU 还受 Windows 计时粒度影响。

## LongMemEval-S 来源检索

[逐题结果](lme-retrieval.json) · [内存索引复测](session-index.json) · [四组评测](../../tests/measure_lme_retrieval.py) · [建索引及查询测量](../../tests/measure_session_index.py)

按 [LongMemEval 官方评测仓库](https://github.com/xiaowu0162/LongMemEval) 的会话来源标签，将 30 道无答案题单列。500 题共 23,867 个候选会话，构造了 262,999,134 B 原件。每题新建独立内存库，建库累计 254.14 秒，整轮 275.21 秒。只给检索器日期、说话人、内容和问题，答案、带标注的 ID、题型及标注位置均留给评分器。9,712 次 context.get 回读逐字节匹配原件，四组均无调用失败。Recall 为逐题命中来源占该题所需来源的比例，再对 470 题取平均。以下各行使用不同粒度，索引按片段返回，受 32,768 B 响应预算限制，141 题未取得五个不同会话。其余返回整会话。

| 方法 | Recall@1 | Recall@5 | 至少命中一个 / 全部命中 | 30 道无答案仍有候选 | 排名 P50 / P95 ms | 每题平均回读 B |
|---|---:|---:|---:|---:|---:|---:|
| 最近五个会话 | 2.77% | 13.74% | 112 / 27 | 30 | 0.026 / 0.033 | 55,342 |
| context.search_indexed | 53.85% | 85.79% | 442 / 359 | 29 | 15.97 / 20.85 | 29,059 |
| LexicalEvidenceSelector | 54.72% | 91.07% | 454 / 393 | 30 | 6.06 / 10.94 | 68,971 |
| 按角色与单轮覆盖度排序 | 57.07% | 91.48% | 455 / 394 | 30 | 13.62 / 15.35 | 69,779 |

候选方案给用户原话更高词频权重，以同一轮覆盖多个稀有词的程度补分。对比已有词法排序，Recall@5 逐题 21 胜、18 负、431 平。配对平均差 +0.41 个百分点，正态近似 95% 区间 −0.97 至 +1.79，双侧符号检验 p=0.749。时间推理的来源全命中由 95 增至 101/127，偏好由 26 降至 23/30。没有独立外部留出集，结果仅供探索。候选存在不能证明足以回答，无答案题表现尤其需要另测。

[SessionIndex](../../contextrail/session_retrieval.py) 将词项对应的会话位置、带角色标记的轮次和词频存为紧凑记录。与逐次扫描的前五条排名在 500 题上逐题相同。建索引中位 28.44 ms，建好后的查询 P50/P95 为 0.55/1.09 ms，首次连建带查 29.00/30.73 ms。每 25 题额外跟踪一次分配，共 20 次，索引和查询的 Python 分配峰值中位 1.57 MiB，不含输入已分配的空间。早期嵌套字典原型为 6.64 MiB。单次查询保留原词法方案。重复检索同一组已授权会话时可按需使用新 SDK。

```python
from contextrail.session_retrieval import SessionIndex

sessions = [[{"role": "user", "content": "退款请保留原始发票"}],
            [{"role": "assistant", "content": "出行需要雨具"}]]
index = SessionIndex(sessions)
positions = index.search("退款 发票", limit=5)  # [0]
```

索引只认调用方传入的当前可见资料，返回会话序号。作用域、内容或权限变化后需要丢弃并重建，读取原件仍通过授权入口。中文按相邻双字匹配，已核对中文原话、重词、并列、空集合和不同输入视图，未测中文大样本。对照了 [LongMemEval 的粒度和时间检索](https://arxiv.org/abs/2410.10813)、[SimpleMem 的语义压缩](https://arxiv.org/abs/2601.02553) 和 [HippoRAG 2 的图检索](https://arxiv.org/abs/2502.14802)。本轮保留可验证的原件和本地计算，未复现后两项的模型实验，也不主张该打分法首创。

## 验证与范围

原文读取、批量、MCP、旧库及授权等 88 项回归通过。另有 19 项客户端用例、3 项组合交接、4 项会话排序通过。已从 wheel 安装到隔离环境，在工作树外选会话、写入后关闭重开、跨 CRLF 定位并按引用读回原文。旧测试中两处断言与现有接口不符，已按现行契约分别检查问询可能写入用量、已送达任务只补发未确认的原文。没有将重复运行相加为唯一用例数。

依据本地 A2ABreak v2.0「工程解决方案」「验收办法」做增量核对。以下为方案对应的本轮证据，未覆盖全部攻击用例，不代表官方修复。

| 本地知识库条目 | 执行点与验证 |
|---|---|
| [A2AB-03 上下文归属与跨租户隔离](memory://main/engineering/security/a2abreak/solutions/a2-ab-03-上下文归属与跨租户隔离) | Store 和 ContextTools 按 scope、版本和当前授权读取，覆盖跨任务、隔离材料、撤回、过期和跨项目样本 |
| [A2AB-05 产物分块校验与断流恢复](memory://main/engineering/security/a2abreak/solutions/a2-ab-05-产物分块校验与断流恢复) | Store.get_window 全文核验后返回片段，覆盖片外损坏、空窗口、字节边界和原文回读。没有新增网络分块协议 |
| [A2AB-06 并发状态版本与审批绑定](memory://main/engineering/security/a2abreak/solutions/a2-ab-06-并发状态版本与审批绑定) | 事务内限定复用，验证写入、回滚、授权到期、旧租约、跨会话确认与重复投递 |
| [A2AB-11 中断任务租约与有界资源回收](memory://main/engineering/security/a2abreak/solutions/a2-ab-11-中断任务租约与有界资源回收) | 省略上界仍限制内存，未写出时重试，压缩事件重放不重复消费，记忆超时保留当前任务 |

没有新增技能准入、Agent Card、Webhook、授权扩展、跨跳凭据或代理派发，01、02、07、08、09、10 沿用原边界。04 的长连接订阅未改动。工具供应链、持久写入、共识和拓扑也没有扩展。本轮没有验证多租户部署或主机整体常驻开销。

## 复测

在可信的两个检出目录运行。为旧版对照将 Rail `08a8f289` 的 contextrail 和 Bridge `6c8a468` 的 app 分别用 git archive 导出到同一隔离目录 `OLD`。在 Rail 根目录使用其 Python，数据集读取另需 ijson。以下大写参数替换为实际路径。临时父目录应在系统 TEMP 和实际项目之外。

```text
python tests/measure_large_window_reads.py --root OLD --iterations 30
python tests/measure_large_window_reads.py --iterations 30
python tests/measure_codex_native.py --codex CODEX_EXE --bridge BRIDGE --bridge-python BRIDGE_PYTHON --baseline OLD --temp SCRATCH --rounds 20 --output codex.json
python tests/measure_lme_retrieval.py DATASET --output lme.json
python tests/measure_session_index.py DATASET lme.json --output session-index.json
```
