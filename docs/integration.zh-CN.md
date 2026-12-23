# Dawnray 接入指南

[返回首页](../README.zh-CN.md) · [English](integration.md)

在代码审查中，智能体可以读取持续集成（CI）的测试结果，也可以把结果作为评论发布到拉取请求（PR）上。如果进程在工具返回结果前退出，读取通常可以重试，发布评论却可能因重试而重复写入。

本文先用一个[离线示例](#接入代码审查工具)演示如何限制工具的可用操作，再说明进程重启后[如何继续读取](#服务重启后如何继续任务)，以及应用可以怎样[核实评论是否已发布](#核实未确认的写入)。

## 安装

请用 Python 3.12 或更高版本创建虚拟环境。本文的示例只需安装核心包，代码中用 `dawnray_runtime` 导入它。在包含 `pyproject.toml` 的源码根目录运行下面的命令。

```sh
python -m pip install .
```

如果要接入 LangChain 或 LangGraph，改用下方命令一次安装两个包。从 `langchain_dawnray` 导入[工具节点](../integrations/langchain/README.md)，从 `langchain_dawnray.middleware` 导入[中间件](../integrations/langchain/middleware.md)。

```sh
python -m pip install . ./integrations/langchain
```

pip 可能需要联网下载构建工具和框架依赖。`main` 分支中的改动可能尚未发布到 PyPI。使用发行包时，请查阅对应版本[源码压缩包](https://github.com/Xinbo-Liu/dawnray-runtime/releases)中的指南和示例。将下文命令中的 `VERSION` 替换为已发布的软件包版本号，去掉标签开头的 `v`。

### 从 PyPI 安装

- 只需要[核心包](https://pypi.org/project/dawnray-runtime/)时，运行 `python -m pip install "dawnray-runtime==VERSION"`。
- 需要[适配器](https://pypi.org/project/langchain-dawnray/)时，先选择两个包都已发布的版本，再运行 `python -m pip install "langchain-dawnray==VERSION"`。pip 会自动安装同版本的核心包和所需的框架依赖。

### 离线安装

只安装核心包时，从同一发布页下载 wheel 和 `SHA256SUMS.txt`。核对 wheel 的 SHA-256 与清单一致后，在下载目录运行以下命令。

```sh
python -m pip install --no-index --no-deps ./dawnray_runtime-VERSION-py3-none-any.whl
```

要离线安装适配器，请找一台能联网的机器，确保它和目标机器的操作系统、处理器架构、Python 版本相同。先建一个空目录 `wheelhouse`，再用以下命令下载适配器、核心包及框架依赖。

```sh
python -m pip download --only-binary=:all: --dest ./wheelhouse "langchain-dawnray==VERSION"
```

用同一发布页的 `SHA256SUMS.txt` 核对核心包的 wheel，用 `LANGCHAIN-SHA256SUMS.txt` 核对适配器的 wheel。把整个 `wheelhouse` 复制到目标机器，在它的上一级目录执行以下命令。

```sh
python -m pip install --no-index --find-links ./wheelhouse "langchain-dawnray==VERSION"
```

### 快照格式与升级

升级前先确定哪些操作还需要旧版本。例如，评论已经发布，图却还没有读取回执。若此时更换日志文件、业务键或身份模式，新进程可能把发布评论当作一项新操作。

先暂停接收新请求，用原软件包、日志、图检查点和身份配置处理已有操作。写入结果仍无法核实时，继续暂停依赖它的步骤。新版本只接收新操作。若要回退，请保留能处理 v1 任务的配套软件包。

**如何判断进度能否恢复**

快照 v1 最外层只有两个字段。`format_version` 是整数 `1`，`snapshot` 保存完整状态。格式版本、软件包版本和 SQLite 的提交序号各有用途，不能用其中一个推断另外两个。`dumps_snapshot` 编码时逐层展开数据类，每次提交仍会保存完整状态。因此，即使为缩短模型输入而折叠了上下文，获准的调用方仍可从快照读回原文。

- **能否解码。** 缺少格式版本或版本不受支持时，`loads_snapshot` 抛出 `dawnray_runtime.snapshot.UnsupportedSnapshotVersion`，它是 `ValueError` 的子类。数据损坏时抛出 `ValueError`。请保留记录并停止恢复。只有确认记录不存在，才可以新建操作。
- **历史是否完整。** 文本必须能用 UTF-8 编码。每个任务都按唯一的调用编号和工具名将请求与回执配对，已经结束的子任务也一样。只有最后一批尚待处理的调用可以没有回执。
- **记录是否来自同一次提交。** 单独解码 JSON 回答不了这个问题。使用 [`SQLiteJournal.load`](sqlite.md#读取失败和写入冲突) 核对快照和对应的事件。缺少提交摘要的日志请交给写入它的原版本处理。

## 接入代码审查工具

将下面三段 Python 代码按顺序放进同一个文件。这里用本地脚本模拟模型的回答和 CI 检查结果，整个过程可以离线运行。

### 1. 定义操作和恢复策略

`pull_request` 工具提供两项操作。`read_check` 读取一项 CI 检查的结果，`post_summary` 将结果摘要作为评论发布到 PR 上。

读取中断后，再读一次通常没有额外影响，因此选择 `safe_retry`。发布评论时即使连接中断，服务也可能已经保存了评论。为避免重复发布，写入沿用默认策略 `block_unknown`，先核实结果再继续。

```python
import asyncio
import json

from dawnray_runtime import RuntimeConfiguration, RuntimeEngine
from dawnray_runtime.local import AllowAllAccess, LocalTools, MemoryJournal, ScriptedModel
from dawnray_runtime.native_model import MessageRole, ModelMessage, ModelTurn, ToolCall
from dawnray_runtime.state import ToolResult
from dawnray_runtime.tool_catalog import ToolOperation, define_tool

checks = {"lint": "5,000 files checked", "tests": "128 passed", "build": "wheel built"}
operations = (
    ToolOperation("read_check", recovery="safe_retry"),
    ToolOperation("post_summary", recovery="block_unknown"),
)
review = define_tool(
    tool_ref="pull_request",
    description="Read a CI check or post its summary as a pull request comment.",
    selector="action",
    operations=operations,
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": [op.operation_id for op in operations]},
            "check": {"type": "string", "enum": list(checks)},
        },
        "required": ["action", "check"],
        "additionalProperties": False,
    },
)
```

两种操作共用一个入口，由必填字段 `action` 区分，因此设置 `selector="action"`。`action` 的取值来自 `operations`，`check` 指定要查看的检查项。

### 2. 让当前任务只读

用户只问了测试结果，所以这里用 `review.for_operations("read_check")` 只向模型提供读取操作。即使模型仍然请求 `post_summary`，引擎也会在调用处理器前拒绝它。下面的处理器只需根据检查名称读取本地数据。

```python
class ReviewTools(LocalTools):
    def definitions(self, job):
        return (review.for_operations("read_check"),)

    async def execute(self, job, call):
        name = json.loads(call.arguments_json)["check"]
        return ToolResult(f"{name}: {checks[name]}")
```

### 3. 让模型读取测试结果

用 `ScriptedModel` 模拟两轮对话。第一轮，模型请求读取 `tests`。Dawnray 校验参数，调用工具，把结果放回对话。第二轮，模型从最后一条消息中取出结果作答。

`review-42` 标识整个任务，`read-tests` 只标识其中一次工具调用。请为每个任务分配独立的编号，同一任务中的新调用也各用一个编号。

```python
def plan(request):
    last = request.messages[-1]
    if last.role is MessageRole.TOOL:
        message = ModelMessage(role=MessageRole.ASSISTANT, content_text=last.content_text)
    else:
        call = ToolCall(
            call_ref="read-tests", tool_ref="pull_request",
            arguments_json='{"action":"read_check","check":"tests"}',
        )
        message = ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,))
    return ModelTurn(message=message)


engine = RuntimeEngine(
    RuntimeConfiguration().start("review-42", "How many tests passed on this pull request?"),
    model=ScriptedModel(plan),
    tools=ReviewTools(review),
    journal=MemoryJournal(),
    authorization=AllowAllAccess(),
)
state = asyncio.run(engine.run())
answer = json.loads(state.job(state.root_ref).outcome_json)["answer"]
assert answer == f"tests: {checks['tests']}"
assert state.model_calls == 2 and state.tool_calls == 1
print(answer)
```

脚本输出 `tests: 128 passed`。`AllowAllAccess` 让任务通过授权检查，`definitions(job)` 则限定任务可以调用哪些操作。两者同时生效，所以模型在本例中仍然只能读取检查结果。

## 服务重启后如何继续任务

### 保存进度

上例的 [MemoryJournal](../src/dawnray_runtime/local.py) 只在内存中保存进度。进程退出后，新进程无法据此判断助手是否已读取测试结果。要跨进程恢复，可以使用 [SQLite 日志](sqlite.md#单机持久化)，也可以接入应用已有的持久存储。

快照保存任务的消息、工具调用记录和已用次数。如果需要恢复刚受理但尚未开始执行的任务，请在受理时保存初始快照。此后每次更新进度，引擎都会调用 `journal.save(snapshot, event, expected=previous)`。

`expected` 指明本次更新基于哪份快照。实现 `save` 时，先用 `dumps_snapshot` 编码新快照，再在同一个事务中检查写入权、核对上一次提交并保存新快照与事件。即使两次保存共用一个日志实例，也要防止旧进度覆盖新进度。引擎把 `save` 正常返回视为提交已确认。即使日志内部处理过其他请求的错误，这份快照仍然有效。请在事务提交成功后再返回，无法确认时让异常传给引擎。

自定义日志的 `save` 收到 `asyncio.CancelledError` 时，即使事务已经提交，也应在有限时间内完成清理并重新抛出原异常。`reconcile_call` 直接等待保存任务。如果驱动忽略取消并正常返回，应用可能在请求停止后收到更新的快照，进而执行下一步操作。请等后台写入结束后重读日志，确认提交结果。

### 读取进度

等原进程停止写入，新进程取得写入权后，用保存时的 Dawnray 版本从可信日志中读取最近一次提交的快照。把快照文本传给下面的 `resume`。新引擎会接着上次的进度运行，任务的截止时间和剩余调用次数都不会重置。

```python
from dawnray_runtime import RuntimeEngine, dumps_snapshot, loads_snapshot


async def resume(saved_json, *, model, tools, journal, authorization):
    engine = RuntimeEngine(
        loads_snapshot(saved_json),
        model=model,
        tools=tools,
        journal=journal,
        authorization=authorization,
    )
    return await engine.run()
```

先拿已经结束的任务试一次。下面的断言检查恢复前后的快照是否相同，包括答案以及模型和工具的调用次数。

```python
restored = asyncio.run(resume(
    dumps_snapshot(state), model=engine.model, tools=engine.tools,
    journal=engine.journal, authorization=engine.authorization,
))
assert restored == state
```

### 恢复时会发生什么

以读取测试结果为例，快照中若已保存 `tests: 128 passed`，引擎会直接复用这个结果。若只记录了 `read_check` 已经开始，引擎还需判断能否重新读取。

重新打开操作时，如果原期限已过，日志中有尝试登记却没有回执，请直接[只读核实](#核实已过期的工具调用)。上次保存若被中断，任务可能仍显示为 `running`。重新打开不会补写 `job_blocked` 事件。

原期限内，引擎先看原计划。原计划禁止重试时，结果未知的调用会阻塞任务，无需再查工具目录。原计划允许重试时，还要确认当前策略仍然允许、权限仍然有效，而且还有足够的时间和调用次数。

| 中断时的情况                               | 恢复后的行为                                                                                                                             |
|--------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------|
| 只记录了调用开始，结果未知                 | 默认将任务标为 `blocked`，原因是 `tool_result_unknown`。同一轮中排在它后面的调用也会暂停。                                               |
| 服务已接受请求，但回复丢失                 | 工具可以把 `job.record_for(call).reference` 传给服务，用来查询原请求或识别重复请求。重试沿用这个标识，每次尝试各有自己的 `attempt_ref`。 |
| 子任务在调用工具时遇到连接错误             | 若结果未知且整轮尚未到期，`run()` 会把原异常传给调用方。父任务可用 `agent.wait` 等待，或用 `agent.read` 查看进度。                       |
| 日志中已有 `blocked` 状态                  | 重新加载会直接返回这个状态。如果父任务先结束，仍有未确认调用的子任务会保留停止原因。                                                     |
| 无法确认日志是否提交成功，或进程失去写入权 | `RuntimeExecutionInterrupted` 会中止本轮执行。无法确认提交结果时，异常原因是 `journal_commit_unknown`。                                  |

### 取消执行与嵌套调用

要停止整轮执行，请取消正在等待 `run()` 的任务。整轮到期或执行者失去写入权时，引擎也会停止派发新请求。嵌套调用即使刚通过授权，发出请求前仍要确认原来那一轮还在运行，发起调用的分支也没有关闭。即使同一引擎再次运行，上一轮留下的独立任务也不能继续派发。

即使父任务没有调用 `agent.wait`，运行中的子任务传出中断时，引擎也会停止整轮派发。中断包括 `RuntimeExecutionInterrupted`（即使与取消组成异常组），以及运行时超时异常或只含此类超时的异常组。没有其他中断需要合并时，`run()` 会传出原异常或原异常组。子任务的普通错误只结束该分支，前提是没有待核实的调用。回调自行处理错误并按时返回后，其他分支可以继续。

例如，模型请求或工具调用已经登记，随后查询审批记录超时。若这次超时需要传出工作任务，引擎会先停止整轮派发，再用原期限内的剩余时间补记请求尚未发出。即使另一个分支恰好通过授权，也不能趁日志写入期间发出请求。重读日志后，若已确认没有待核实的写入，且时间和次数仍有余量，应用可以继续执行。其他分支可能只留下了调用登记，仍要逐笔核实。

日志确认分支已关闭后，该分支及其后代停止执行，其他分支可以立即继续。如果嵌套调用正在等待另一份日志确认工具回执或 `reconcile_call` 的核实结果，请单独检查那份日志。即使确认失败的消息到得较晚，根任务随后发生的独立错误也会按原样报告。

**应用取消 `run()` 后，引擎只传出入口收到的第一个 `asyncio.CancelledError`。** 即使日志驱动随后报告存储错误，引擎也会保留原始取消异常，不附加存储错误。是否记录阻塞状态，取决于引擎在通知工作任务退出前已经确认的停止原因。

- **先收到取消。** 即使清理期间到了截止时间，引擎也不会再启动到期收尾。日志中可能只留下 `tool_started`。如果首次判断时同时发现取消和到期，且本轮和上层此前都未确认到期，也按取消处理。
- **本轮或上层已经确认到期。** 继续[核对并记录未确认的调用](#整轮执行到期后)。无论引擎正在等待工作任务退出、获取锁还是等待提交确认，取消都不会中断收尾、重置时限或触发重复提交。调用方可能需要等到这次收尾结束。

取消不会撤回已发出的请求或已经开始的事务。交接写入权前，请等原执行者退出、后台写入结束，再分别重读日志。如果提交未获确认或原执行者已经失去写入权，恢复时请使用新引擎。

单独取消仍应运行的子任务时，`run()` 会在观察到取消后停止派发并传出取消异常。在此之前，其他任务仍可能发出请求。任务组转发取消或多次取消重叠时，`asyncio` 可能省略消息。若应用需要追踪原因，请在请求取消时记录。消息内容不影响收尾决定。

授权、工具执行和核实回调收到 `asyncio.CancelledError` 后，应在有限时间内清理资源，再重新抛出原异常。分支先关闭、整轮随后退出时，引擎只通知同一工作任务退出一次，让它有机会归还连接。入口已向授权或查询回调转发取消后，回调到期也不会再次打断清理。请在回调内等待自己创建的任务结束，包括用 `asyncio.shield` 保护的任务。应用自行取消这些任务或让它们在后台继续运行时，需自行核对结果。

取消正在等待 `read_tool_history`、`inspect_expired` 或 `reconcile_call` 的任务后，即使授权恰好完成，运行时也不会再发起读取、重试或服务查询。已交给线程的读取可以完成，迟到的结果会被丢弃。若上层在核实期间停止，执行器不会采纳迟到的回执或 `NotApplied()`。操作仍在有效期内且重读后仍无回执时，请沿用原身份再次核实。

`ToolExecutor` 在读取日志和交付结果前分别用独立任务检查权限。只读接口和 `reconcile_call` 也将授权和查询交给独立任务。核实结果需要保存时，`reconcile_call` 会复查原期限，直接等待保存任务确认。这样，回调或驱动自行处理任务组错误时，不会改变调用方的取消状态。任务排队也占用等待时间。各任务继承创建时的上下文，给 `ContextVar` 赋新值只改变当前上下文中的绑定。

引擎只合并同一次停止中影响恢复的异常。回调在期限内处理完局部错误并返回后，该错误不再影响后续调用。多项中断同时发生时，引擎优先报告提交结果不明，其次是写入冲突、收尾超时，最后是工具结果未知。

例如，外层失去写入权时，内层可能正在保存工具回执或核实结果。如果等待提交确认的操作被打断，且取消传出了回调，`run()` 会报告 `journal_commit_unknown`，并在异常附注中保留 `journal_stale_writer`。直接等待、使用任务组或从 `gather` 的结果中重新抛出取消，都遵循同一规则。请停止向发生冲突的日志写入，等原执行者退出、后台事务结束后再交接写入权，分别重读两份日志。

### 整轮执行到期后

快照保存操作的截止时间。每次运行时，引擎根据剩余时间设置本轮等待上限，并与上层调用的时限取较早者。即使系统时钟稍慢，本轮等待时间用尽后也会停止。只要仍有时间，根任务就会把工具自身的 `TimeoutError` 等普通异常传给调用方。

嵌套调用沿用上层期限时，共用一次到期通知。**同一次回调未能按时返回时，引擎会报告其中最早发生的运行时超时。** 例如，授权回调等待另一项任务查询审批记录。查询先超时，释放连接时授权也到期，应用仍会收到查询的 `inspection_timeout`。若回调处理了超时并按时返回，后续调用不受影响。服务自身抛出的 `TimeoutError` 和调用次数耗尽各有独立的处理规则。

内层日志报告保存失败，或等待提交确认被打断时，回调仍可能在期限内处理这次中断。如果回调到期仍未结束，原调用链上仍在运行的各层引擎都会停止派发。即使清理尚未完成，其他分支也不能再发出新请求。若中间某个分支已关闭，该分支单独核实自己的提交。若只有 `reconcile_call` 的等待到期，调用方仍会收到原超时。超时无法证明事务已回滚，请重读日志。

整轮期限也约束最后一次提交。如果日志确认工具回执或最终回答时已经到期，`run()` 会报告超时，同时保留已确认的结果。重读终态快照后，应用可以直接使用结果，无需重发请求。

工具在自身超时后清理资源时，整轮执行仍受原期限约束。无论哪个任务先发现到期，`run()` 都会先通知其他任务停止，等它们退出后再核对最后一次提交的结果。

保存阻塞状态时，日志可能在确认提交前自行中断等待，也可能将存储错误和其他等待的取消合并成异常组。这两种情况下，只要应用没有取消 `run()`，引擎就会报告 `journal_commit_unknown`。事务仍可能生效，请等后台写入结束后重读日志，使用新引擎恢复。若 `save` 已正常返回，随后单独取消保存任务不会撤回确认，也不会改变本轮停止的原因。

外层到期时，若内层无法确认执行进度或阻塞状态是否已提交，调用方也会收到 `journal_commit_unknown`。外层只要仍有写入权，且自己的上一次提交已确认，就可以记录待核实的调用。若这一步超时，异常附注会保留 `deadline_finalization_timeout`。

在同一棵任务树中，提交结果明确后，引擎按以下规则处理未确认的调用。

- **只有上层时限已到。** 禁止自动重试的写入会让所在任务阻塞。对于允许安全重试的调用，只有所有祖先任务仍可运行，当前任务才能保持 `running` 状态。下一轮会根据原登记重新检查重试策略、权限和剩余次数。
- **操作自身的期限已到。** 如果快照已过期，或本轮用尽了按快照计算的等待时间，所有仍在运行且结果未知的调用都需记录阻塞状态，即使原计划允许重试。

父任务通过 `agent.wait` 等待子任务时，应用可以先核实子任务的写入，再恢复父任务。等待结束后，引擎先确认父任务仍可执行，再查询子任务的访问权限。即使子任务刚好完成，已到期的父任务也不会再发起授权请求。

如果父任务自己的写入需要核实，子任务也必须停止。引擎从最深的子任务开始，为每个未确认的调用分别记录阻塞事件。父任务经核实恢复为 `running` 后，应用还需单独核实已经阻塞的子任务，才能恢复该分支。

任务阻塞时，日志将 `blocked` 状态、`tool_result_unknown` 原因和指向原尝试的 `job_blocked` 事件一起保存。**从最后一个工作任务退出起，整棵任务树共用一秒收尾。** 等待调度、获取锁和确认全部阻塞记录都占用这段时间。时间耗尽后不再开始新的保存。引擎在锁内复查原尝试，已有回执或尝试已变化时跳过该笔记录。后台事务仍可能完成。自定义日志可调用 `remaining_execution_seconds(transport_timeout)` 限制等待时间。收尾不会延长模型、工具、查询或重试的期限。

- `RuntimeBudgetExhausted("deadline_exhausted")` 表示本轮已结束，即使所有阻塞记录都已保存，调用方仍会收到这个异常。请根据快照中的截止时间决定能否恢复。
- `RuntimeExecutionInterrupted("deadline_finalization_timeout")` 表示保存阻塞状态超时。同步写入可能占用事件循环，直到写入返回才能发现超时。即使最后一笔已经提交，引擎也会报告超时，并保留已确认的快照。
- `RuntimeExecutionInterrupted("journal_commit_unknown")` 表示提交结果不明。无论是保存超时还是提交结果不明，请等写入结束后用新的日志实例重新读取。
- 保存中断时，快照中的任务可能仍显示为运行中。若写入尚未确认且操作已经到期，请改用[只读查询](#核实已过期的工具调用)。

### 核实未确认的写入

`tool_started` 能证明引擎登记过这次尝试。进程可能刚登记就退出，也可能在服务保存评论后才退出。要区分这两种情况，应用需要用原执行标识查询评论服务。

1. **在日志中找到原来的尝试。** 等原执行者停止、后台写入结束。若使用 [SQLite 日志](sqlite.md#单机持久化)，用新实例加载最新快照。已有回执就直接复用。否则，读取 `record = state.job(job_ref).blocked_call`。若得到 `None`，说明任务当前没有因工具结果未知而阻塞的调用，请先检查任务状态和截止时间。
2. **在期限内查询服务。** 将 `record.attempt_ref` 传给 `reconcile_call`，指明本次核实针对哪一次尝试。应用提供的 `verify(record)` 则用 `record.reference` 查询原评论。即使重试多次，这个执行标识也保持不变。运行时会在查询前后分别检查权限。
3. **根据服务能确认的事实选择返回值。** `reconcile_call` 在原期限内查询服务并保存核实结果。若只是在等待提交确认时到期，调用方会收到 `deadline_exhausted`。若存储异常导致提交结果不明，或外层写入冲突打断了这次等待，则会收到 `journal_commit_unknown`。请等写入结束后重读日志。原操作已到期时改用[只读核实](#核实已过期的工具调用)。

| `verify` 返回什么                                            | 运行时接下来做什么                                       |
|--------------------------------------------------------------|----------------------------------------------------------|
| `None`，例如暂时查不到评论，原请求仍可能在途中               | 继续等待，不写日志。                                     |
| `NotApplied()`，服务保证此前的请求均未生效，今后也不可能生效 | 允许再尝试一次。                                         |
| 原始的 `ToolResult` 指明任务应当在哪个状态停止               | 一并保存回执和停止状态。子任务无需再占用并发名额。       |
| 原始的 `ToolResult` 没有指定停止状态                         | 保存回执，让任务可以继续。下次运行会跳过已经确认的调用。 |

如果继续运行子任务会超过 `active_children` 的限制，运行时会报告 `runtime_active_children_exceeded`，日志保持原样。等其他子任务释放并发名额后，再重新加载快照并核实同一次尝试。

```python
from dawnray_runtime.reconciliation import NotApplied, reconcile_call


async def settle(state, job_ref, attempt_ref, verify, journal, authorization):
    return await reconcile_call(
        state, job_ref=job_ref, attempt_ref=attempt_ref,
        verify=verify, journal=journal, authorization=authorization,
    )
```

`verify` 由应用实现。评论服务可以确认评论是否发布，应用则根据原工具的规则决定任务接下来应当继续、结束、等待输入还是暂停。重建 `ToolResult` 时，请保留原本应有的结束状态、结果、阻塞原因或回答所需的上下文。这样，恢复后的任务才会停在原工具指定的位置。拒绝回执不能证明写入成功。

将返回的快照和本次核实使用的日志实例一起交给新引擎。对于由模型规划的任务，即使工具已有结果，仍需提供模型。确认此前的请求未生效后，也只能在当前权限、剩余时间和调用次数允许的范围内再试一次。若再次中断，仍需核实。状态为 `cancelled` 的子任务不能重启。对于因结果未知而阻塞的子任务，只有父任务处于 `running` 状态时，才能单独核实并恢复。

### 核实已过期的工具调用

先等执行者退出、后台写入结束。系统时间达到快照中的 `deadline_unix` 后，即使任务仍显示为 `running`，也可以[只读核实](execution.md#核实过期写入)结果不明的写入。进程可能在记录阻塞状态前就已退出。

对于引擎管理的任务，请从 `dawnray_runtime.inspection` 导入 `NativeTarget`，用 `NativeTarget(root_ref=..., job_ref=..., call=..., operation_id=...)` 指定原来的 `ToolCall` 和操作标识。应用要单独检查目标资源和读取权限。这个接口不适用于内置的智能体工具。

父任务已经关闭时，获准的调用方仍可核实子任务中结果未知的调用，查询不会重启任何任务。若只需[查看执行历史](sqlite.md#工具事件)，传入根任务和目标任务的标识即可。日志中的登记次数、服务实际执行的次数和应用取得的回执数可能并不相同。

## 适配器接口

引擎负责安排下一步。接入自己的模型、存储或权限系统时，可以按下表确定哪些工作由应用完成。

| 接口                                                                  | 应用负责的工作                                                             |
|-----------------------------------------------------------------------|----------------------------------------------------------------------------|
| [ModelPort](../src/dawnray_runtime/ports.py)                          | 按模型提供方的限制检查请求，返回本轮完整的助手消息，工具调用留给引擎执行。 |
| [RuntimeToolsPort](../src/dawnray_runtime/execution_ports.py)         | 定义当前任务能使用的工具，为模型补充上下文，执行工具并校验最终回答。       |
| [RuntimeJournalPort](../src/dawnray_runtime/execution_ports.py)       | 在同一事务里保存快照与事件，拒绝用旧状态覆盖新进度。                       |
| [RuntimeAuthorizationPort](../src/dawnray_runtime/execution_ports.py) | 在恢复任务、请求模型或调用工具前重新检查权限，失去权限时中断执行。         |

### 如何控制工具访问

工具是否出现在模型请求中、任务能否调用它、调用方能否读取结果，需要分别判断。

**定义工具。** 只有一种操作时，可以省略 `selector`、`owner` 和 `category`。内置的 `FlatToolCatalog` 适用于扁平对象，支持字符串、整数、数值和布尔值。它会检查必填项、额外字段、枚举、数值范围和字符串长度。

如果需要嵌套参数，可以实现 [ToolCatalogPort](../src/dawnray_runtime/tool_catalog.py)。将 [AGENT_TOOL_SPECS](../src/dawnray_runtime/tool_specs.py) 和应用工具注册到同一目录。引擎已经提供内置工具的处理器，应用只需绑定自己的处理器。

**限定任务可以使用的操作。** `definitions(job)` 按固定顺序返回当前任务获准使用的操作。同名工具如果改动了已登记的参数约束或操作策略，引擎会将它排除。`delegatable=False` 的操作只对根任务开放。

**区分隐藏和撤权。** `ModelRequestContext.deferred_tools` 只让模型在本轮看不到某个工具。要撤销调用权限，请从 `definitions(job)` 移除相应操作，并在访问资源时检查权限。`required_scopes`、`resources`、`effect` 和 `risk` 用于描述操作，实际授权由应用负责。

**检查调用方的权限。** 授权回调允许访问时只返回 `None`，拒绝时抛出异常。返回布尔值或其他值会触发 `PermissionError`。要中断整棵任务树，抛出 `RuntimeExecutionInterrupted`。如果根任务已经停止，`run()` 直接返回快照，应用须自行检查调用方能否读取其中的结果。

### 长消息与结构化回答

过长的历史消息会挤占本轮模型输入的空间。引擎可以把消息折叠成索引，模型需要细节时再用 `agent.read_context` 分页读取原文。

普通请求和结构化请求都受 `RuntimeLimits.input_bytes` 限制。发送前，引擎把消息、应用补充的信息、工具定义和回答的 Schema 一起编码为紧凑的 UTF-8 JSON，按实际字节数检查。模型适配器还会检查提供方的令牌上限。如果还能压缩历史，引擎会压缩后重新检查。仍然超限就抛出 `ModelInputTooLarge`，不占用模型调用次数。

请等模型读完所需资料，再设置 `ModelRequestContext.response_schema_json`。进入 `StructuredModelRequest` 阶段后，模型不能再调用工具，因此引擎会保留已有索引，也不再折叠新的资料。

完整回答必须是键名唯一、数值有限的 JSON 对象。适配器按 Schema 校验字段，不符合要求时抛出 `ModelResponseInvalid`。如果模型以流式方式返回内容，应用可以等校验和授权通过后再统一发布。

### 模型请求日志

排查模型为何作出某项决定时，可以从 `model_started` 查看模型当时能读到哪些内容。默认情况下，它会保存通过预检的完整请求，包括本轮可见的消息、工具定义、应用提供的观测信息和适用的输出约束。这条记录写在发送之前，因此无法据此判断模型服务是否收到了请求。

`SQLiteJournal` 会保存事件及其私有数据。示例中的 `MemoryJournal` 只保留最新快照，`read_tool_history` 也只返回工具事件。请求可能包含提供方为接续对话返回的私有内容，请按原始输入的权限保护这些记录。

对话越长，后续请求中重复出现的历史就越多。如果只需要排查任务开始时的几轮请求，创建 `RuntimeEngine` 时可以设置 `log_first_n_model_requests`。

- 省略或传入 `None`，每次登记都保留完整请求。
- 传入正整数，例如 `log_first_n_model_requests=10`，只保留前 10 次登记的完整请求。之后仍写入 `model_started`，载荷为 `{}`。
- 传入 `0`，从第一次登记起就使用 `{}`。负数、布尔值和其他非整数会触发 `ValueError`。

这个上限适用于整棵任务树。根任务和所有子任务按提交顺序共用快照中的 `model_calls` 计数。重试和修订也按每次登记计数。新进程要沿用同一上限，需再次传入相同参数。修改参数只影响后续记录，既不会重置计数，也不会改写历史。

省略的是 `model_started` 中的请求正文，模型收到的输入和任务恢复方式都不变。有些观测信息只在当轮出现，省略后未必能从快照还原。即使设为 `0`，快照、回复和工具事件中仍可能有私有数据。

### 模型尝试与恢复

构建请求时，引擎会检查工具目录与处理器是否匹配。预检失败不计次。写入 `model_started` 后，这次尝试就已计数。由于等待日志提交期间权限或工具可能改变，引擎在真正发出请求前还会检查已保存任务的权限和可用工具。

- **可用工具发生变化。** 引擎记下这次请求没有发出，并在剩余次数内用新的工具列表重新构建请求。
- **发送前检查权限或读取目录时发生异常。** 如果任务仍在运行、日志仍可提交，引擎会写入 `model_failed`，注明 `dispatched=false` 和 `reason=model_not_dispatched`。根任务的调用方会收到异常。权限恢复后请重读日志。原截止时间不变，已计入的次数不会退还。
- **无法确认请求结果。** 日志提交被取消或提交结果不明时，请先重读日志。若模型生成后才失去权限，请求可能早已发出。当 `model_inflight` 仍为真时，引擎通常会暂停任务并报告 `model_result_unknown`。例外是 `response_context_json` 已设置且 `correcting_response` 为假的情况。此时只生成最终正文，模型无法再调用工具，可以在剩余次数内重新生成。

本轮模型调用一结束，即使后台任务仍持有本轮的正文和观测回调，也不能再通过它们发布内容。

### 工具执行与任务结束

**登记前检查请求。** 工具不可用、参数无效或目录校验失败时，应用返回标有 `rejected=True` 的 `ToolResult`。首次尝试在登记前就被拒绝时，引擎用一条 `tool_rejected` 同时保存回执并计一次调用，无需生成执行标识。如果被拒绝的是重试，先前的写入是否生效仍需核实。

**登记后再确认能否执行。** `tool_started` 记录本次尝试并计一次调用。真正执行前，引擎会复查权限、工具身份和生命周期、参数约束及操作策略，还会核对处理器和可选校验器是否仍与登记时一致。绑定已撤销、已替换或重复时，引擎不会调用工具，这次尝试也不会重复计数。

**一起保存结果和停止状态。** 工具可以用 `completed`、`waiting_input` 或 `blocked` 让任务停止。引擎在 `tool_completed` 时一并保存状态和结果，同一轮后续调用仍待执行。`blocked` 允许正文为空。

**校验模型的最终回答。** `finalize` 可以只返回非空的修改建议，让模型继续修订。若返回停止状态，引擎会记录 `job_finished`。如果中断时快照里只有回答，恢复后可能再次校验这份回答。

一个引擎实例同一时间只能运行一次 `run()`。如果已有调用尚未退出，再次调用会触发 `runtime_already_running`。父子任务共用截止时间和调用次数。`delegation_depth` 限制委派层数，`active_children` 限制整棵任务树中同时运行的子任务数。调用外部服务时，可以用 [remaining_execution_seconds](../src/dawnray_runtime/execution_budget.py) 限制等待时间。

## 代码审查示例

下列示例均可离线运行，评论只保存在模拟服务中。对照第六、七个示例，可以看到服务如何用执行标识消除重复请求，以及进程退出后应用如何找回原评论。

| 主题           | 源码                                                                                                                  |
|----------------|-----------------------------------------------------------------------------------------------------------------------|
| 模型与工具     | [提取 PR 标题](../examples/01_basic_agent.py) · [读取测试结果](../examples/02_tool_calling.py)                        |
| 执行恢复       | [中断后继续读取 CI 检查](../examples/03_crash_recovery.py) · [回复丢失后核对评论](../examples/06_idempotent_retry.py) |
| 任务树与上下文 | [汇总测试分片](../examples/04_multi_agent.py) · [回读静态检查日志末尾](../examples/05_context_management.py)          |
| 外部写入       | [三组故障恢复对照](experiment.md#评论已发出但回执丢失) · [运行实验](../examples/07_lost_reply.py)                     |

[共用的检查数据与工具定义](../examples/_review.py) · [运行辅助函数](../examples/_support.py)

[执行引擎](../src/dawnray_runtime/engine.py) · [工具选择与校验](../src/dawnray_runtime/tool_dispatcher.py) · [状态变更](../src/dawnray_runtime/transitions.py) · [贡献指南](../CONTRIBUTING.md)
