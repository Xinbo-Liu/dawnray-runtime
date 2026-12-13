# Dawnray 接入指南

[返回首页](../README.zh-CN.md) · [English](integration.md)

审查 Pull Request（PR）时，你可能会问智能体：“这次有多少项测试通过了？”我们先让智能体从 CI 读取答案，再看服务重启后如何继续这项任务。

## 安装

请在虚拟环境中使用 Python 3.12 或更高版本。本指南的代码只用到[核心包](https://pypi.org/project/dawnray-runtime/0.1.0b2/)。从 PyPI 安装 Beta 2 后，使用 `dawnray_runtime` 导入。

```sh
python -m pip install dawnray-runtime==0.1.0b2
```

如果要接入已有的 LangChain 智能体或 LangGraph 工作流，直接安装[适配器](https://pypi.org/project/langchain-dawnray/0.1.0b2/)即可。pip 会一并安装同版核心包。从 `langchain_dawnray` 导入[工具节点](../integrations/langchain/README.md)，从 `langchain_dawnray.middleware` 导入[中间件](../integrations/langchain/middleware.md)。

```sh
python -m pip install langchain-dawnray==0.1.0b2
```

### 离线安装

从 [Beta 2 发布页](https://github.com/Xinbo-Liu/dawnray-runtime/releases/tag/v0.1.0b2)下载核心包的 wheel 和 `SHA256SUMS.txt`。核对 wheel 的 SHA-256 与清单中的对应值一致后，在下载目录运行以下命令。

```sh
python -m pip install --no-index --no-deps ./dawnray_runtime-0.1.0b2-py3-none-any.whl
```

离线接入 **LangChain 或 LangGraph** 时，请在能联网的机器上新建一个空目录，用以下命令把适配器、同版核心包和框架依赖一并下载到 `wheelhouse`。这台机器的操作系统、处理器架构和 Python 版本应与目标机器一致。

```sh
python -m pip download --only-binary=:all: --dest ./wheelhouse langchain-dawnray==0.1.0b2
```

将整个 `wheelhouse` 目录复制到目标机器。用同一发布页的 `SHA256SUMS.txt` 和 `LANGCHAIN-SHA256SUMS.txt` 分别核对核心包和适配器的 wheel，然后在 `wheelhouse` 的上级目录执行以下命令。

```sh
python -m pip install --no-index --find-links ./wheelhouse langchain-dawnray==0.1.0b2
```

### 从源码安装

下文引用的脚本和测试都在[源码压缩包](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip)中。解压后进入包含 `pyproject.toml` 的项目根目录。只构建核心包时运行 `python -m pip install .`，同时构建核心包和适配器时运行 `python -m pip install . ./integrations/langchain`。两个包的构建都需要 `setuptools>=77`。pip 可能联网下载构建工具和框架依赖。

恢复未完成的任务时，请沿用保存快照时的版本。新任务可以使用升级后的版本。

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
print(json.loads(state.job(state.root_ref).outcome_json)["answer"])
```

运行后输出 `tests: 128 passed`，这是本地数据里记录的测试结果。`AllowAllAccess` 批准任务的授权请求，`definitions(job)` 进一步限定了该任务可以使用的工具操作。

## 服务重启后如何继续任务

### 保存进度

上面的 [MemoryJournal](../src/dawnray_runtime/local.py) 将进度保存在进程内存里，进程退出时这份记录也会消失。要让新进程接手任务，可以把日志接到应用已有的持久存储上。

Dawnray 用一份快照保存任务当前的状态，包括消息、工具调用和已用额度。应用接收任务时先保存初始快照。之后，日志须拒绝已失效的前态，同一实例也不能用旧快照覆盖新尝试。过期任务不得通过核实重启。执行进度变化时，Dawnray 会调用 `journal.save(snapshot, event, expected=previous)`。

在 `save` 中，用 `dumps_snapshot(snapshot)` 将快照编码成 JSON，把它与本次事件一起提交，等提交成功后再返回。如果多个进程共用日志，在同一事务中检查当前进程的写入权和快照版本。

### 读取进度

新进程取得写入权后，从可信日志中读取最近一次提交的快照，使用与保存时相同的 Dawnray 版本。把快照文本传给下面的 `resume`，新引擎就会沿用原任务的截止时间和剩余调用次数。

```python
from dawnray_runtime import RuntimeEngine, loads_snapshot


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

### 恢复时会发生什么

如果日志中已有 `tests: 128 passed`，新进程会直接使用这个结果。如果日志只记录了 `read_check` 已经开始，Dawnray 就要判断能否再次读取。

Dawnray 会核对两件事。第一，模型提出请求时，这项操作是否允许重试。第二，现在的工具定义是否仍然允许重试。两次都允许，而且当前任务仍有权限、时间和调用次数时，Dawnray 才会再次调用工具。每次重试都会消耗一次调用额度。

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

使用 [SQLite 日志](sqlite.md#单机持久化) 时，等原执行者停止后再用新实例加载最新快照。任务因 `tool_result_unknown` 阻塞时，将决定绑定到对应的 `attempt_ref`。由可信服务根据 `record.reference` 回查。已生效时返回原始 `ToolResult`，不确定时返回 `None`。只有确认之前的请求均未生效且不会迟到生效，才返回 `NotApplied()`。暂时搜索不到记录不足以证明未执行。核实前后都会复核权限。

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

## 适配器接口

| 接口                                                                  | 接口行为                                             |
|-----------------------------------------------------------------------|------------------------------------------------------|
| [ModelPort](../src/dawnray_runtime/ports.py)                          | 校验提供方容量并返回完整的助手轮次，工具由引擎执行。 |
| [RuntimeToolsPort](../src/dawnray_runtime/execution_ports.py)         | 提供工具目录、处理器、上下文和最终回答校验。         |
| [RuntimeJournalPort](../src/dawnray_runtime/execution_ports.py)       | 原子保存快照与事件，拒绝过期的写入者。               |
| [RuntimeAuthorizationPort](../src/dawnray_runtime/execution_ports.py) | 任务恢复、模型请求和工具调用前复核权限，失权时中断。 |

### 如何控制工具访问

- 单操作工具可以省略 `selector`、`owner` 和 `category`。内置的 `FlatToolCatalog` 支持扁平对象，字段类型包括字符串、整数、数值和布尔值。它可以检查必填项、额外字段、枚举、数值范围和字符串长度。
- 如果工具使用嵌套参数，可以实现 [ToolCatalogPort](../src/dawnray_runtime/tool_catalog.py)。把 [AGENT_TOOL_SPECS](../src/dawnray_runtime/tool_specs.py) 和应用工具一起注册到目录中。引擎已经提供内置工具的处理器，应用只需绑定自己的处理器。
- `definitions(job)` 按固定顺序返回当前任务有权使用的操作。你可以从已注册的操作中选一部分。如果返回的同名工具改动了参数约束或操作策略，引擎会将它排除。标记为 `delegatable=False` 的操作只对根任务开放。
- `ModelRequestContext.deferred_tools` 只在本轮隐藏工具定义。要撤销权限，从 `definitions(job)` 移除相应操作，并在访问资源时检查权限。`required_scopes`、`resources`、`effect` 和 `risk` 用于描述操作。

### 长消息与结构化回答

长消息可以折叠，模型通过 `agent.read_context` 按页读回原文。

发送请求前，引擎将消息、应用提供的补充信息、工具定义和响应 Schema 编码为紧凑的 UTF-8 JSON，再与 `RuntimeLimits.input_bytes` 比较。普通请求与结构化请求使用相同的计算方法。超限时引擎抛出 `ModelInputTooLarge`，不扣减模型调用次数。模型适配器另行检查提供方的令牌上限。如果还能压缩历史，引擎会在压缩后重新检查。

模型读完需要的资料后，再设置 `ModelRequestContext.response_schema_json`。此时 `StructuredModelRequest` 保留已有的折叠索引，不再折叠新资料，也不再提供工具。完整回答应为 JSON 对象，键名唯一，数值有限。适配器按 Schema 校验字段，不符时抛出 `ModelResponseInvalid`。流式内容可以在校验和授权后统一发布。

### 任务并发与结束条件

- 一个引擎同时运行一个 `run()`。父子任务共享截止时间和调用次数。`delegation_depth` 控制委派深度，`active_children` 控制整棵任务树同时运行的子任务数。调用外部服务时，可用 [remaining_execution_seconds](../src/dawnray_runtime/execution_budget.py) 设置超时上限。
- 引擎在 `model_started` 时计入一次模型尝试。如果保存期间可用工具发生变化，引擎会重新构建请求，已登记的尝试仍然计数。模型完成本轮回答后，后台任务继承的正文和观测回调随之失效。
- 引擎先核对计划中的操作和参数。工具不可用、参数无效或目录校验失败时，宿主返回标有 `rejected=True` 的 `ToolResult`。引擎在 `tool_rejected` 中一次保存拒绝回执并扣除一份工具额度，无需创建执行标识。若重试被拒绝，之前结果未知的调用仍需核实。
- 通过校验后，`tool_started` 登记一次尝试并扣除一份额度。引擎随即复核权限和工具绑定。若保存期间发生变化，本次调用可能停止派发，额度只计一次。
- 工具可以返回 `completed`、`waiting_input` 或 `blocked`。引擎在 `tool_completed` 时一起保存任务状态和工具结果，同一轮后续工具保持未执行。`blocked` 允许空正文。
- `finalize` 可以返回非空的修改建议并省略终态，让模型修订回答。如果返回终态，引擎记录 `job_finished`。当快照中只有回答时，恢复后可能再次校验同一份回答。终态已经保存时，引擎直接返回已有结果。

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
