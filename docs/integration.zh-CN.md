# Dawnray 接入指南

[返回首页](../README.zh-CN.md) · [English](integration.md)

审查 Pull Request（PR）时，你可能会问智能体：“这次有多少项测试通过了？”我们先让智能体从 CI 读取答案，再看服务重启后如何继续这项任务。

## 安装

使用 Python 3.12 或更高版本创建虚拟环境。本文示例只需核心包，导入名为 `dawnray_runtime`。在包含 `pyproject.toml` 的源码根目录运行以下命令。

```sh
python -m pip install .
```

如果要接入 LangChain 或 LangGraph，改用下方命令一次安装两个包。从 `langchain_dawnray` 导入[工具节点](../integrations/langchain/README.md)，从 `langchain_dawnray.middleware` 导入[中间件](../integrations/langchain/middleware.md)。

```sh
python -m pip install . ./integrations/langchain
```

pip 可能联网下载构建工具和框架依赖。使用发行包时，请选用对应[源码压缩包](https://github.com/Xinbo-Liu/dawnray-runtime/releases)中的指南和示例。下文的 `VERSION` 代表所选发行包的版本号，不含标签前缀 `v`。

### 从 PyPI 安装

只使用[核心包](https://pypi.org/project/dawnray-runtime/)时，执行 `python -m pip install "dawnray-runtime==VERSION"`。使用[适配器](https://pypi.org/project/langchain-dawnray/)时，执行 `python -m pip install "langchain-dawnray==VERSION"`。适配器精确依赖同版核心包，选定版本前请确认两个包均已发布。

### 离线安装

只安装核心包时，从同一发布页下载 wheel 和 `SHA256SUMS.txt`。核对 wheel 的 SHA-256 与清单一致后，在下载目录运行以下命令。

```sh
python -m pip install --no-index --no-deps ./dawnray_runtime-VERSION-py3-none-any.whl
```

安装适配器时，在操作系统、处理器架构和 Python 版本与目标机器一致的联网机器上，准备空目录 `wheelhouse`。以下命令会同时下载适配器、核心包和框架依赖。

```sh
python -m pip download --only-binary=:all: --dest ./wheelhouse "langchain-dawnray==VERSION"
```

用同一发布页的 `SHA256SUMS.txt` 和 `LANGCHAIN-SHA256SUMS.txt` 分别核对核心包和适配器的 wheel。将整个目录复制到目标机器，在其上级目录执行以下命令。

```sh
python -m pip install --no-index --find-links ./wheelhouse "langchain-dawnray==VERSION"
```

### 快照格式与升级

快照 v1 的外层只有两个字段。`format_version` 是整数 `1`，`snapshot` 对象保存完整状态。格式版本、软件包版本和 SQLite 提交序号各自独立。

`dumps_snapshot` 在编码时逐层展开数据类。每次提交都保存完整的 v1 状态。折叠上下文可以缩短模型输入，快照仍保留原始消息供授权回读。

- **识别记录。** 缺少版本或版本不受支持时，`loads_snapshot` 抛出 `dawnray_runtime.snapshot.UnsupportedSnapshotVersion`，它是 `ValueError` 的子类。数据损坏时抛出 `ValueError`。两种情况都要保留原记录并停止接管。只有记录确实不存在时才可新建操作。
- **核对历史。** 文本必须能以 UTF-8 编码。每个任务都要按唯一调用编号和工具名配对历史回执，包括已经结束的子任务。只有最后一批中仍待处理的调用可以缺少回执。
- **从 SQLite 恢复。** 使用 [`SQLiteJournal.load`](sqlite.md#读取失败和写入冲突) 核对快照与对应的提交事件。单独解码 JSON 无法确认两者来自同一次提交。缺少提交摘要的日志由原版本处理。
- **切换版本。** 升级前暂停新请求，用原软件包、日志、图检查点和身份配置完成或核实已有操作，包括图仍可能读取回执的写入。无法核实的写入继续暂停。更换日志、键或身份模式可能重复写入。新版本只接收新操作。回退时保留能处理 v1 任务的配套软件包。

## 接入代码审查工具

将下面三段 Python 代码按顺序放进同一个文件。这里用本地脚本模拟模型的回答和 CI 检查结果，整个过程可以离线运行。

### 1. 定义操作和恢复策略

`pull_request` 工具可以读取一项 CI 检查的结果（`read_check`），也可以把这项检查的摘要作为评论发布到 PR（`post_summary`）。

读取中断后可以重试。发布评论时，即使没收到确认，评论也可能已经发出，所以这里沿用默认策略 `block_unknown`。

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

`selector="action"` 表示用 `action` 字段选择操作。这个必填字段的取值来自 `operations`，`check` 则指定要查看哪一项检查。

### 2. 让当前任务只读

调用 `review.for_operations("read_check")` 后，模型只能看到读取选项。即使模型请求 `post_summary`，引擎也会在调用处理器之前拒绝请求。因此，这个处理器只需要从本地数据里读取结果。

```python
class ReviewTools(LocalTools):
    def definitions(self, job):
        return (review.for_operations("read_check"),)

    async def execute(self, job, call):
        name = json.loads(call.arguments_json)["check"]
        return ToolResult(f"{name}: {checks[name]}")
```

### 3. 让模型读取测试结果

模型发出请求，Dawnray 校验参数并调用工具。第二轮中，模型直接用工具返回的检查结果作答。

`review-42` 标识当前任务，`read-tests` 标识其中一次工具调用。每个任务都有自己的编号。同一任务里，每次新调用也要使用不同的编号。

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

运行后输出 `tests: 128 passed`，这是本地数据里记录的测试结果。`AllowAllAccess` 批准任务的授权请求，`definitions(job)` 进一步限定了该任务可以使用的工具操作。

## 服务重启后如何继续任务

### 保存进度

上面的 [MemoryJournal](../src/dawnray_runtime/local.py) 将进度保存在进程内存里，进程退出时这份记录也会消失。要让新进程接手任务，可以把日志接到应用已有的持久存储上。

快照保存任务的消息、工具调用和已用额度。如果任务在开始执行前就需要持久记录，请在受理时保存初始快照。执行期间，引擎通过 `journal.save(snapshot, event, expected=previous)` 提交进度。

在 `save` 中，用 `dumps_snapshot` 编码快照。在同一事务内检查写入权和预期的前一份状态，再一并提交快照和事件。即使复用同一个日志实例，也要拒绝用过期状态覆盖较新的进度。提交成功后再返回。

### 读取进度

新进程取得写入权后，从可信日志中读取最近一次提交的快照，使用与保存时相同的 Dawnray 版本。把快照文本传给下面的 `resume`，新引擎就会沿用原任务的截止时间和剩余调用次数。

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

用上面已经完成的任务验证恢复结果。重读后答案保持一致，模型和工具的调用次数均不增加。

```python
restored = asyncio.run(resume(
    dumps_snapshot(state), model=engine.model, tools=engine.tools,
    journal=engine.journal, authorization=engine.authorization,
))
assert restored == state
```

### 恢复时会发生什么

如果日志中已有 `tests: 128 passed`，新进程会直接使用这个结果。如果日志只记录了 `read_check` 已经开始，Dawnray 就要判断能否再次读取。

原计划禁止重试时，结果未知的调用会直接阻塞，无需在线查询该工具。允许重试时，还须确认当前策略同样允许，并检查当前权限、剩余时间和调用额度。下表列出工具调用中断后的处理方式。

| 中断时的情况                       | 恢复后的行为                                                                                                               |
|------------------------------------|----------------------------------------------------------------------------------------------------------------------------|
| 已记录调用开始，结果未知           | 默认将任务标记为 `blocked`，原因为 `tool_result_unknown`。同一轮后面的调用暂不执行。                                       |
| 服务已接受请求，但回复丢失         | 工具可以把 `job.record_for(call).reference` 传给服务，用于查询原请求或去重。重试沿用这个标识，`attempt_ref` 则每次都不同。 |
| 子任务在调用工具时遇到连接错误     | 如果调用结果未知，`run()` 会把异常传给调用方。父任务可用 `agent.wait` 等待，或用 `agent.read` 查看进度。                   |
| 已保存 `blocked` 状态              | 再次加载直接返回该状态。父任务先结束时，仍有未确认调用的子任务会保留停止原因。                                             |
| 日志提交结果未知，或进程失去写入权 | `RuntimeExecutionInterrupted` 中止本轮执行。提交结果未知时，原因为 `journal_commit_unknown`。                              |

如果子任务在启动前或执行中被单独取消，`run()` 会向调用方抛出 `asyncio.CancelledError`。无论父任务是在等结果还是查进度，应用都应先读取日志中最近一次提交的快照，再决定如何恢复。父任务正常结束时，引擎会一并关闭仍在运行的子任务。

保存期间发生取消时，调用方也会收到 `asyncio.CancelledError`。此时已经发出的外部请求仍可能生效。

### 核实未确认的写入

回查外部结果和等待日志提交共用原任务的截止时间。若等待超时，先等原写入结束，再加载最新快照。此时回执可能已经保存。

使用 [SQLite 日志](sqlite.md#单机持久化) 时，等原执行者停止后再用新实例加载最新快照。读取 `record = state.job(job_ref).blocked_call`，若为 `None`，当前没有可核实的阻塞尝试。将决定绑定到 `record.attempt_ref`，使用 `record.reference` 向可信服务回查。回查前后都要复核权限。

| `verify` 返回的证据         | 运行时如何处理                                                     |
|-----------------------------|--------------------------------------------------------------------|
| `None`，包括暂时查不到记录  | 保持阻塞，不写日志。                                               |
| `NotApplied()`              | 仅在服务确认此前所有尝试均未生效且不会迟到生效时，才允许重新执行。 |
| 带终态的原始 `ToolResult`   | 直接提交终态。子任务无需占用新的并发名额。                         |
| 不带终态的原始 `ToolResult` | 保存回执并继续任务，跳过已经确认的调用。                           |

若继续执行子任务会超出 `active_children`，运行时报告 `runtime_active_children_exceeded`，日志保持原样。等名额释放后，重新加载并核实同一次尝试。

```python
from dawnray_runtime.reconciliation import NotApplied, reconcile_call


async def settle(state, job_ref, attempt_ref, verify, journal, authorization):
    return await reconcile_call(
        state, job_ref=job_ref, attempt_ref=attempt_ref,
        verify=verify, journal=journal, authorization=authorization,
    )
```

核实函数由应用提供。先用执行标识核对服务记录，再按原工具的规则重建完整的 `ToolResult`。保留任务终态、结果、阻塞原因或答复上下文。服务响应只提供业务事实，任务状态由应用决定。原工具要求结束任务、等待输入或暂停时，恢复也会在同一处停止。拒绝回执不能证明写入成功。

在同一个日志实例上把返回的快照交给新引擎。模型任务恢复时仍需提供模型，即使当前工具已经返回结果。确认未执行时，仅允许在原权限和预算约束下再尝试一次。再次中断必须重新核实。父任务已关闭的子任务不能重启。

### 核实已过期的工具调用

执行者退出后，可[只读核实](execution.md#核实过期写入)未决写入。进程可能在写入阻塞事件前退出，此时任务仍在运行状态。原生任务通过 `dawnray_runtime.inspection` 的 `NativeTarget(root_ref=..., job_ref=..., call=..., operation_id=...)` 指定原 `ToolCall` 与原操作标识。宿主须独立复核资源及读取权限。内置智能体工具不适用。

父任务已关闭时，也可在获权后核实未决子调用，父子任务均不会重启。按任务读取[执行历史](sqlite.md#工具事件)时只传根标识和任务标识。登记、服务生效与取得回执是不同事实，不能把登记次数当作生效次数。

## 适配器接口

| 接口                                                                  | 接口行为                                             |
|-----------------------------------------------------------------------|------------------------------------------------------|
| [ModelPort](../src/dawnray_runtime/ports.py)                          | 校验提供方容量并返回完整的助手轮次，工具由引擎执行。 |
| [RuntimeToolsPort](../src/dawnray_runtime/execution_ports.py)         | 提供工具目录、处理器、上下文和最终回答校验。         |
| [RuntimeJournalPort](../src/dawnray_runtime/execution_ports.py)       | 原子保存快照与事件，拒绝过期的写入者。               |
| [RuntimeAuthorizationPort](../src/dawnray_runtime/execution_ports.py) | 任务恢复、模型请求和工具调用前复核权限，失权时中断。 |

### 如何控制工具访问

授权回调通过时返回 `None`，拒绝时抛出异常。返回布尔值或其他值会触发 `PermissionError`。需要中断整棵任务树时，抛出 `RuntimeExecutionInterrupted`。根任务已停止时，`run()` 直接返回快照，应用须自行检查对已保存结果的访问权限。

- 单操作工具可以省略 `selector`、`owner` 和 `category`。内置的 `FlatToolCatalog` 支持扁平对象，字段类型包括字符串、整数、数值和布尔值。它可以检查必填项、额外字段、枚举、数值范围和字符串长度。
- 如果工具使用嵌套参数，可以实现 [ToolCatalogPort](../src/dawnray_runtime/tool_catalog.py)。把 [AGENT_TOOL_SPECS](../src/dawnray_runtime/tool_specs.py) 和应用工具一起注册到目录中。引擎已经提供内置工具的处理器，应用只需绑定自己的处理器。
- `definitions(job)` 按固定顺序返回当前任务有权使用的操作。你可以从已注册的操作中选一部分。如果返回的同名工具改动了参数约束或操作策略，引擎会将它排除。标记为 `delegatable=False` 的操作只对根任务开放。
- `ModelRequestContext.deferred_tools` 只在本轮隐藏工具定义。要撤销权限，从 `definitions(job)` 移除相应操作，并在访问资源时检查权限。`required_scopes`、`resources`、`effect` 和 `risk` 用于描述操作。

### 长消息与结构化回答

长消息可以折叠，模型通过 `agent.read_context` 按页读回原文。

发送请求前，引擎将消息、应用提供的补充信息、工具定义和响应 Schema 编码为紧凑的 UTF-8 JSON，再与 `RuntimeLimits.input_bytes` 比较。普通请求与结构化请求使用相同的计算方法。超限时引擎抛出 `ModelInputTooLarge`，不扣减模型调用次数。模型适配器另行检查提供方的令牌上限。如果还能压缩历史，引擎会在压缩后重新检查。

模型读完需要的资料后，再设置 `ModelRequestContext.response_schema_json`。此时 `StructuredModelRequest` 保留已有的折叠索引，不再折叠新资料，也不再提供工具。完整回答应为 JSON 对象，键名唯一，数值有限。适配器按 Schema 校验字段，不符时抛出 `ModelResponseInvalid`。流式内容可以在校验和授权后统一发布。

### 模型请求日志

默认情况下，`model_started` 包含通过预检的完整模型请求，包括当轮可见的消息、工具定义、宿主观测和适用的输出约束。登记不能证明请求已派发。

`SQLiteJournal` 会保存事件及其私有载荷。示例中的 `MemoryJournal` 只保留最新快照。`read_tool_history` 只返回工具事件。存储的请求可能包含私有续接内容，请按原始输入的权限保护。

长任务可能反复记录相同的历史。创建 `RuntimeEngine` 时可用 `log_first_n_model_requests` 控制记录范围。

- 省略或传入 `None`，每次登记都保留完整请求。
- 传入正整数，例如 `log_first_n_model_requests=10`，只保留前 10 次登记的完整请求。之后仍写入 `model_started`，载荷为 `{}`。
- 传入 `0`，从第一次登记起就使用 `{}`。负数、布尔值和其他非整数会触发 `ValueError`。

根任务和所有子任务按提交顺序共享快照中的 `model_calls` 计数。重试和修订每次登记都计数。接管时若要沿用限制，请再次传入同一参数。调整参数只影响后续登记，不重置计数，也不改写历史。

该参数只控制 `model_started` 的请求正文。即使设为 `0`，快照、回复和工具事件仍可能包含私有数据。省略的请求可能含有仅当轮有效的观测，无法保证从快照还原。模型输入和恢复规则均不受影响。

### 模型尝试与恢复

引擎构建请求时会核对当前目录和处理器绑定。预检失败不消耗调用次数。写入 `model_started` 时计入一次尝试，随后引擎检查已保存任务的权限，并重新核对可用工具。

- **可用工具变化。** 引擎记录本次未派发，在剩余额度内重新构建请求。
- **生成前检查权限或读取目录时抛出异常。** 如果任务仍在运行且日志可以提交，引擎写入 `model_failed`，记录 `dispatched=false` 和 `reason=model_not_dispatched`。根任务的调用方会收到异常。恢复访问权限后重读日志，原截止时间不变，已用次数不退还。
- **派发结果未知。** 提交被取消或结果无法确认时，先重读日志。生成后撤权不能证明请求未发出。若 `model_inflight` 仍为真，恢复时通常会阻塞任务并报告 `model_result_unknown`。当 `response_context_json` 已设置且 `correcting_response` 为假时，最终正文生成阶段不提供工具，可以在原额度内重新生成。

本轮模型调用结束后，后台任务继承的正文和观测回调随之失效。

### 工具派发与任务结束

- 写入 `tool_started` 前，引擎先检查计划中的操作和参数。工具不可用、参数无效或目录校验失败时，宿主返回标有 `rejected=True` 的 `ToolResult`。首次尝试在登记前被拒绝时，`tool_rejected` 一次保存回执并扣除一份额度，无需创建执行标识。若重试被拒绝，之前结果未知的调用仍需核实。
- `tool_started` 登记一次尝试并扣除一份额度。派发前，引擎复核权限、工具身份、生命周期、参数约束、操作策略，以及登记的处理器和可选校验器。撤销、替换或重复绑定都会阻止派发，额度只计一次。
- 工具可以用 `completed`、`waiting_input` 或 `blocked` 结束任务。引擎在 `tool_completed` 时一并保存状态和结果，同一轮后续调用保持待执行。`blocked` 允许空正文。
- `finalize` 可以返回非空建议并省略终态，让模型修订回答。返回终态时，引擎记录 `job_finished`。快照中只保存了回答时，恢复后可能再次校验这份回答。

一个引擎同一时间只运行一个 `run()`。父子任务共享截止时间和调用次数。`delegation_depth` 控制委派深度，`active_children` 控制整棵任务树同时运行的子任务数。调用外部服务时，可用 [remaining_execution_seconds](../src/dawnray_runtime/execution_budget.py) 设置超时上限。

## 代码审查示例

示例可离线运行，评论只保存在模拟服务中。可以对比按执行标识去重与进程退出后回查服务的两种做法。

| 主题           | 源码                                                                                                                  |
|----------------|-----------------------------------------------------------------------------------------------------------------------|
| 模型与工具     | [提取 PR 标题](../examples/01_basic_agent.py) · [读取测试结果](../examples/02_tool_calling.py)                        |
| 执行恢复       | [中断后继续读取 CI 检查](../examples/03_crash_recovery.py) · [回复丢失后核对评论](../examples/06_idempotent_retry.py) |
| 任务树与上下文 | [汇总测试分片](../examples/04_multi_agent.py) · [回读静态检查日志末尾](../examples/05_context_management.py)          |
| 外部写入       | [三组故障恢复对照](experiment.md#评论已发出但回执丢失) · [运行实验](../examples/07_lost_reply.py)                     |

[共用的检查数据与工具定义](../examples/_review.py) · [运行辅助函数](../examples/_support.py)

[执行引擎](../src/dawnray_runtime/engine.py) · [工具派发](../src/dawnray_runtime/tool_dispatcher.py) · [状态变更](../src/dawnray_runtime/transitions.py) · [贡献指南](../CONTRIBUTING.md)
