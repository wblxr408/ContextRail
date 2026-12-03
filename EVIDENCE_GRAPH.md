# 多来源笔记与跨文档检索

同一条办事规则往往分布在几份材料里。例如，交还设备的指南解释何时可以结案，另一份规定要求超期时先取得书面批准。把操作、前提和例外登记在同一页，可以避免 Agent 只收到结案条件。来源有新版本后，系统会列出待复核的笔记及依赖这些笔记的页。

## 运行

以下 Python 代码在一个临时任务库中运行。读写复用 ContextRail 的 Store、作用域与会话注册。主持任务的程序也可以把已经导入任务库的任意现行文本 Ref 作为来源。每次发布显式指定旧版本号，避免同时修订时静默覆盖。

```python
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from contextrail import Store, Scope, Target
from contextrail.evidence_graph import publish, query, backlinks

with TemporaryDirectory() as d, Store(Path(d) / "project.sqlite") as db:
    scope = Scope("local", "desk", "main", "equipment")
    lease = db.create_task(scope, Target("editor", "host", "fixed"),
                           "设备归还", allowed_providers=("host",))
    db.register_reader(scope, lease, Target("next", "host", "fixed"))
    def put(name, text, revision=0):
        return db.put(scope, lease, name, text.encode(), expected_revision=revision)
    def part(role, ref):
        return {"role": role, "source": asdict(ref)}
    def link(relation, page):
        return {"relation": relation, "page": page, "version": 1}

    exception = put("override", "超过期限时：\n必须先取得经理书面批准。")
    publish(db, scope, lease, page="条件", title="结案条件", expected_version=0,
            parts=[part("statement", put("guide", "归还设备后才能结束登记。")),
                   part("exception", exception)])
    publish(db, scope, lease, page="流程", title="地区流程", expected_version=0,
            parts=[part("statement", put("office", "先向区域办公室登记。"))],
            links=[link("requires", "条件")])
    publish(db, scope, lease, page="登记", title="表单", expected_version=0,
            parts=[part("statement", put("lookup", "使用 Cedar 表单。"))],
            links=[link("related", "流程")])
    packet = query(db, scope, "next", "Cedar", hops=2, budget=1800)
    print(list(packet["pages"]))
    put("override", "新要求：交财务复核。", revision=1)
    print(backlinks(db, scope, "next", target={"source": asdict(exception)}))
```

在已经初始化的项目中，命令行共用工作区参数、任务名和已登记会话。输入是 UTF-8 JSON 文件；省略 `--input` 可从标准输入读取同一个 JSON 对象。

| 宿主操作 | 输入示例 | 用途 |
|---|---|---|
| `memory-graph publish --session editor --epoch 0 --input page.json` | `{"page":"limits","title":"限制","expected_version":0,"parts":[{"role":"statement","source":{"name":"guide","revision":1}},{"role":"exception","source":{"name":"override","revision":1}}]}` | 把现行原文的一个或多个范围作为不可拆分的材料，发布新页或修订 |
| `memory-graph query --session next --response-bytes 1800 --input query.json` | `{"query":"Cedar","hops":2,"limit":12}` | 搜索匹配的页，沿显式关联找材料，按真实 UTF-8 JSON 字节选完整组 |
| `memory-graph page --session next --input target.json` | `{"page":"limits","version":1}` | 回读页及全部必读依赖。固定版本已失效时返回错误 |
| `memory-graph backlinks --session next --input impact.json` | `{"target":{"source":{"name":"override","revision":1}},"limit":20}` 或 `{"target":{"page":"limits","version":1}}` | 按原文范围查直接使用者及递归必读依赖，或按页查所有直接入边。可传 offset 分页 |
| `memory-graph withdraw --session editor --epoch 0 --input withdraw.json` | `{"page":"limits","expected_version":1}` | 主持人撤回当前版本，此后查询不能再交付其文字 |

命令在仓库根目录加前缀 `python -m contextrail`；若使用不同目录，加 `--workspace` 和可选的 `--task`。Python 入口位于 `contextrail.evidence_graph`。已绑定的 MCP 会话可调用 `context.memory_graph`、`context.memory_page`、`context.memory_backlinks`。三个工具均只读，不接收作用域覆盖。单行记忆巩固与通用简报沿用原有接口；宿主要使用跨文档页时显式调用图检索入口。

## 这两种关系如何影响交付

**必读依赖 requires。** 每页必须有 statement，可附 condition、exception、support；这些角色的内容都必须完整交付。每一部分都引用本任务库现行 UTF-8 原文的一整行或连续整行，可跨文件，保持换行和原始字节范围。requires 指定另一页的确切版本；规则与其所有必读依赖共同纳入预算，不能只返回开头或丢下例外。被多个组共用的页在正文中只发送一次。单独回读页的预算太小时返回错误；搜索时会跳过装不下的组，继续考虑下一组。

**普通关联 related。** 主持人声明哪些页可能有帮助，查询以词项命中作为起点，以广度优先次序最多向外找两跳。hops=0 只关闭可选扩展，硬依赖仍然必须齐全。返回的每个组记录根、访问路径和实际成员。相关不等价于生效；旧关联指向的页如已到期、撤回、修订或失去必读支持，系统会跳过该路径，不自动换成新版本。发布时会拒收未知关系、跨作用域不可见目标、失效目标、自引，以及依赖将被本次发布取代的旧版本。主持人仍须判断一条可用原文是否确与任务相关。本功能没有声称实现 HippoRAG 的自动抽图或 PageRank。

## 失效、追踪与边界

反向索引记录哪些页使用某个任务、文件、版本与字节区间，并记录哪些页依赖另一页的特定版本。当原材料替换或失效时，同一 SQLite 写事务内只沿相关反向索引更新需要复核的页和所有 requires 依赖方；事务回滚也会撤销这次失效。过期时间另外在每次查询时检查。系统保留历史成员关系供审核，反查只返回页名、页版本、关系和状态。它不能凭被撤回的旧页返回原文。只变更了已绑定文件的其他行仍会触发复核，因为材料以文件版本为边界。恢复必须由持有租约的宿主发布检查过的新版本，并显式更新依赖方。

每个任务最多 256 个逻辑页名。每页最多 16 个来源范围和 16 条出边。单一原文文件最多 1 MiB，每页原文合计最多 32 KiB，读响应最多 64 KiB。公开检索的默认名额是 24 组，可设置为 1–64；`eligible_groups` 表示预算和名额截断前的合格组数。预算计入页标签、所有引用、路径和 JSON 封装，不含宿主额外提示或模型 token。原文在 Store 中保留，检索索引只供选材；查询在单个读取事务中重新检查版本、作用域和来源。系统不会自动识别未被主持人标出的跨行例外。

## 验收证据

以三页设备归还材料通过官方 MCP Python 客户端完成发现、查询及变更后的回查。在 1,800 字节限额内交付 3 页，实际 844 字节，包括两行的超期例外。相同查询收紧至 400 字节，只交付直接命中的登记页，实际 286 字节。替换例外原文后，新的 1,800 字节查询只交付登记页。用旧来源反查，条件页和流程页都标为待复核，分别给出直接引用和必读依赖两种理由。这个数字对应验收中的固定中文标题和句子；正文、标题改变都会改变字节数。

`python -m unittest tests.test_evidence_graph` 覆盖两个连续可选链接、带必读依赖的跨文件路径、预算拒绝、越权读取、撤回、源版本替换、包含 CRLF 的原文、过期和事务回滚。功能用例验证确定性检索和证据完整性；跨项目任务的模型完成率须用单独留出数据衡量。
