# 上游适配来源

E04 / E07 复用已署名的 context-mode 错误分类和调用提取。原生历史读取适配 ai-memory 固定 `1bd866375b01031d63db54862a133376598d3701` 的 [transcript.rs](https://github.com/akitaonrails/ai-memory/blob/1bd866375b01031d63db54862a133376598d3701/crates/ai-memory-workstream/src/transcript.rs) 中按会话定位和冻结读取范围的方法。Python 实现沿用本项目的可见事件归一化、策略和脱敏。MIT 许可在 `contextrail/_vendor/ai_memory_LICENSE.txt`。

2026-11-01：claude-mem 固定 `b80b29bc49d08a71312f44b8feacb2e7585edff4` 的 `src/shared/owned-file-install.ts`、`atomic-json.ts`、`observer-health.ts` 和 `src/services/memory/save-memory.ts` 选定源码主体保留为 TypeScript，位于 `contextrail/_vendor/claude_mem/`。Copyright 2026 Alex Newman；Apache-2.0 完整 LICENSE/NOTICE 随该目录及 wheel 包含。逐函数来源、切片和兼容补丁见 provenance.json，使用与证据见 CLAUDE_MEM_STAGE1_USE.md。Python 只提供本项目所有权、原状态和原 M retain 适配；不引入上游 worker、Chroma、UI 或默认 observer。Node 按需短进程执行，不将研究下载视作完整上游集成。

本地研究副本位于 `.context-rail/upstream/`，不作为 Python 运行依赖，也不运行其安装或后台脚本。

F05–F08阅读并适配ai-memory同固定commit的`ai-memory-hooks/src/capture_policy.rs`和`ai-memory-cli/src/commands/hook_spool.rs`：以封闭元数据、已知工具直接字段及逐项durable ack为依据，实现Python项目规则与原M SQLite inbox。`capture_rules.py`标明MIT来源；使用fnmatch与本地限制，不复制上游glob代数、TTL/容量/重试次数丢事件、私有后台drain或完整Rust服务。源代和队列控制继续在原listener/数据库实现；context-mode的有界DB retry只作瞬态失败参照，不运行其后台或套件。

E05/E06/I02实际阅读ai-memory固定`1bd866375b01031d63db54862a133376598d3701`的`ai-memory-store/src/ops.rs::accept_handoff_in_transaction`：借鉴领取时重查源状态/范围、显式CAS与候选/领取分离，接到原Rail handoff与events。没有复制Rust实现、默认SessionStart领取、同cwd最新候选或过期清理；Bridge要求/原文span与workspace writer继续各自原契约。context-mode快照只作经历/当前要求分层参照，不继承固定截断。

D07/H03/D08适配context-mode同固定commit的`src/adapters/codex/usage.ts::parseCodexUsage`为`_vendor/context_mode_usage.py`（ELv2，MODIFIED）：保留last/cumulative及未知、不把reasoning额外加入output、不提供pricing或第二文件游标。使用原事件owner的真实来源ID/文件generation+offset；相同计数不是来源身份。`persist-tool-calls.ts`跨重连持久计数的接线思路用于原R events，不复制其latest-session自动选择。所有差异在ACCOUNTING_USE.md说明。

D01/D05/H02将ai-memory同固定commit的`ai-memory-core/src/excerpt.rs`、`profile.rs`元数据标签及`ai-memory-hooks/src/brief_tiers.rs`覆盖→L1→短正文→低成本L2晋升顺序移植为`contextrail/_vendor/ai_memory_brief.py`（MIT，MODIFIED）。本地将字符串成本算术改为完整JSON重新计量，目录保留Rail精确ref，重叠分组由Rail先合并；不继承pinned slots/recent区份额。JSON可使用abstract/summary；Markdown frontmatter跳过，未复制YAML解析。摘录不是全文覆盖承诺。

| 项目 | 固定 commit | 当前用途 | 许可 |
|---|---|---|---|
| akitaonrails/ai-memory | `1bd866375b01031d63db54862a133376598d3701` | `sanitize.rs` 的 28 条凭据规则、shadow span 思路移植为 Python；来源代码版权属于 Fabio Akita | MIT，完整许可见 `contextrail/_vendor/ai_memory_LICENSE.txt` |
| mksglu/context-mode | `90af14e34bf35120c3310f7a75f54fa99d2cabba` | E01移植 `src/session/extract.ts` 的31项工具名称映射和normalizeHookInput语义；保留原始工具名 | ELv2，完整许可见 `contextrail/_vendor/context_mode_LICENSE.txt` |

ai-memory 原始地址：https://github.com/akitaonrails/ai-memory/blob/1bd866375b01031d63db54862a133376598d3701/crates/ai-memory-core/src/sanitize.rs

F01还适配同commit的`crates/ai-memory-store/src/ops.rs::insert_observation_keyed`：来源键与事件在同一事务中认领/提交，保留项目归属先验证的顺序。实现为`contextrail/source_events.py`，使用原M jobs及兼容别名，不复制上游TTL和整套store。

E01的context-mode移植位于`contextrail/_vendor/context_mode_tools.py`，已显著标注MODIFIED、原版权及ELv2。工具名称映射从TOOL_NAME_NORMALIZE直接提取，normalizeHookInput逻辑改为Python函数并额外保留original_tool；没有复制它的语义错误推断、近期内容去重、后台或整套Node运行时。该移植文件保留原ELv2，不将其标为MIT。

E08另将同commit `src/session/error-classifier.ts::classifyError`的10类有序规则移植为`contextrail/_vendor/context_mode_errors.py`（ELv2，MODIFIED）。只在来源已声明失败/超时的派生时间视图中使用，保留原状态与原文引用；分类明确是启发式。未复制命令/耗时分类或引擎。ai-memory同固定commit `reader.rs::session_observations_scoped`的范围过滤、实际时间/ID排序及分页方式作为查询适配参照，未复制Rust连接池/权限层。

C06/C08/H01阶段将同commit `src/search/unified.ts`的多来源合并结构适配为`contextrail/_vendor/context_mode_unified.py`（ELv2，MODIFIED）。修改为两种视图均合并三源、源失败显式报告、未知时间不以session启动时间补造、按来源内排名合并。没有复制auto-memory文件夹扫描器；main继续由原记忆资源服务拥有。

F01长连续文本导入暴露Python re与Rust regex的引擎差异：本地URL规则加scheme起始边界，auth header名称前缀限制为128字符，避免无界回溯，策略升级v2。已由实际导入用例观察超时后修复；不是Rust实现的完全等价移植。

本地调整：Rust regex 改为 Python stdlib re；env assignment 规则改用有界值捕获，避免吞掉 JSON 分隔符及重复脱敏占位符；增加 JSON/嵌套敏感字段、参数数组、同一 capture 内已知秘密的副本处理、输入资源限制、固定错误、角色与策略类型。未移植上游可配置 allowlist、全部 Unicode 隐藏文本清除与 Rust 持久化类型；不宣称完全等价。

D03/D04/D06 的 `contextrail/fidelity.py` 适配同固定 ai-memory commit 的 `crates/ai-memory-consolidate/src/keep_tokens.rs` 中 URL、路径、错误码、版本与有界 residue 思路和部分 regex（MIT，MODIFIED）。增加 Windows/中文、UTF-8 span、数值单位、否定上下文和确定性提交报告；原上游来源/许可证仍适用。没有移植其 Rust consolidator、淘汰 sweep 或供应商调用；当前校验和版本页协议为本项目接线，不把有限规则声称语义证明。

E02/E03/B08 的 `contextrail/_vendor/context_mode_scene.py` 适配 context-mode同固定commit `src/session/extract.ts` 的文件/任务类别与Git调用解析结构（ELv2，MODIFIED）。本地将调用请求和实际结果分开、限定session/call关联、完成只作声明并由预绑定结果确认，添加中文显式标记、范围与环境来源。保留原ELv2全文；未复制计费、plan_hash、任意脚本推断或上游后台执行器。`workscene.py`的本地状态接线、原actions宿主句柄协议和Windows身份适配独立实现，未引入Rust/Node服务。

claude-mem A–D 追加直接保留 post-compact/session-marker-files/codex-compaction-gate、file-context 的 handler/格式/路径切片、原 file-context-dedupe 原子 SQL、timeline-formatting 和不改源码的 work-product.mjs。新增 facade、原 M/R 数据适配与 PowerShell 字面 AST 解析属于本地接口。完整逐文件来源和实际差异在 `_vendor/claude_mem/provenance.json`，同一 Apache-2.0 LICENSE/NOTICE 随包保留。
## LongMemEval

评测使用 Di Wu 的 MIT 授权评分函数。代码固定在提交 `9e0b455f4ef0e2ab8f2e582289761153549043fc`，授权全文随包保存在 `contextrail/_vendor/longmemeval_LICENSE.txt`。[上游文件](https://github.com/xiaowu0162/LongMemEval/blob/9e0b455f4ef0e2ab8f2e582289761153549043fc/src/evaluation/evaluate_qa.py)
