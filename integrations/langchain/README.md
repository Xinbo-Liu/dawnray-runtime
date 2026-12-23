# langchain-dawnray

Recover interrupted tool calls in LangGraph and LangChain. Use `DawnrayToolNode` when calls have known arguments and must run in order. Use `RecoveryMiddleware` with `create_agent` when calls can run independently. Both use your existing graph checkpointer and a Dawnray journal.

Python 3.12+ · MIT

## Installation

From the repository root, install both packages in a fresh environment.

```sh
python -m pip install . ./integrations/langchain
```

For PyPI installation, choose a version published for both [langchain-dawnray](https://pypi.org/project/langchain-dawnray/) and [dawnray-runtime](https://pypi.org/project/dawnray-runtime/). Replace `VERSION` in `python -m pip install "langchain-dawnray==VERSION"` with that version. Pip installs the matching runtime and the required LangChain and LangGraph dependencies.

Import the node from `langchain_dawnray` and the middleware from `langchain_dawnray.middleware`. For the middleware guide and cross-process example, see `middleware.md` and `examples/README.md` in the adapter source distribution. The [source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases) for the same release contains both under `integrations/langchain/`.

## Add the node

For example, a notification can wait until a comment is confirmed. The node runs the saved calls in order and returns their `ToolMessage` results together. During the batch, later tools see the original graph messages. If the notification needs the new comment ID as an argument, read it from the result in a later graph step and save the notification plan before dispatch.

```python
import asyncio
from tempfile import TemporaryDirectory
from pathlib import Path

from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph

from langchain_dawnray import DawnrayToolNode


@tool
def read_check(check: str) -> str:
    """Read a CI check."""
    return f"{check} passed"


async def review():
    with TemporaryDirectory() as folder:
        node = DawnrayToolNode(
            [read_check], journal=Path(folder) / "calls.db",
            recovery={"read_check": "safe_retry"},
        )
        graph = StateGraph(MessagesState)
        graph.add_node("tools", node)
        graph.add_edge(START, "tools")
        graph.add_edge("tools", END)
        app = graph.compile(checkpointer=InMemorySaver())
        message = AIMessage(content="", tool_calls=[
            {"id": "ci-1", "name": "read_check", "args": {"check": "tests"}}
        ])
        config = {"configurable": {"thread_id": "review-42"}}
        result = await app.ainvoke({"messages": [message]}, config, durability="sync")
        assert result["messages"][-1].content == "tests passed"
        print(result["messages"][-1].content)


asyncio.run(review())
```

This prints `tests passed`. The temporary journal and in-memory checkpointer last only for this example. For process recovery, replace the tools node in your graph and persist **both** the checkpointer and the journal. Use `ainvoke` or `astream` with a stable, nonempty `configurable.thread_id` and `durability="sync"` so the graph saves its plan before dispatch.

## Recover a write

If a tool raises an exception, stop the original worker and let any pending journal write finish. While the operation is within its deadline, resume the failed node on the same thread with `await app.ainvoke(None, config, durability="sync")`. The node reuses confirmed results. For an unresolved write, supply an async `reconcile(request, identity)` to look up the original execution reference. After expiry, [inspect the write](#inspect-an-expired-write) without resuming the graph.

- Return the original text or a successful JSON-compatible `ToolMessage` for the current call when the provider confirms the write. Match the call ID and the tool name. A missing name is filled from the plan. A conflicting name keeps the operation unresolved.
- Return `None` when uncertain. The graph raises an interrupt with the execution reference and leaves subsequent calls pending. When new evidence is available, send `Command(resume=True)` on the same thread. Only the trusted callback can resolve the outcome. Resume values are never accepted as receipts.
- Return `dawnray_runtime.execution.NotApplied()` only if the provider confirms all prior attempts had no effect and cannot complete later. This permits one new attempt, subject to authorization and the original budget.

Set `recovery` to a tool-name mapping or a function of `ToolCallRequest`. Choose `safe_retry` only for repeatable operations. Inside a tool, pass `langchain_dawnray.execution_ref()` to providers supporting idempotency keys.

## Operation identity

- **Thread-local, the default.** With `identity_mode="thread"`, the scope includes the thread ID. Without a key, the persisted assistant message ID and tool call ID identify the action. A stable `key(request)` lets a new plan reuse the result within that thread.
- **Cross-thread handoff.** Set `identity_mode="business"`. Supply a trusted, nonempty scope distinct from the default `"langchain"`, a stable key and an async authorization callback. Include the tenant and all target selectors, including injected resources, in the scope or key.

Pass the following options to either constructor with the same persistent journal. This example protects one action. The application supplies the tenant, repository, operation ID and permission check. JSON encoding keeps the scope components distinct.

```python
import json


def business_options(tenant, repo, operation_id, check_access):
    return dict(
        identity_mode="business",
        scope=json.dumps(["reviews", tenant, repo]),
        key=lambda request: operation_id,
        authorize=check_access,
    )
```

For a multi-action plan, give each action its own key. A different tool or different visible arguments for the same identity cause a conflict. Intentional repeats need new keys.

Stop the previous worker and wait for pending journal writes to finish before another thread submits the same intent in its own checkpointed plan. The new thread receives the original receipt and artifacts with its **current** call ID. An uncertain write still needs a trusted lookup. Resume an interrupted graph on its original thread. Switching identity modes or journals can bypass earlier records.

## Configuration

### Authorization and deadlines

Enforce permissions at the service. An async `authorize(request)` checks current access to the target and the full receipt, including artifacts. Return `None` on success and raise on denial. Other return values, including booleans, raise `PermissionError`. This callback is optional in thread mode and required in business mode.

Set the operation deadline through `configuration` with `RuntimeConfiguration` from `dawnray_runtime`. Allow time for human review. Recovery keeps the original deadline. Previously completed receipts remain available to authorized readers after expiry.

The adapter checks the operation identity before journal lookup, during execution and before delivery. If supplied, `authorize` runs at each of these boundaries and around provider lookup. The pre-read and delivery checks each get `delivery_timeout_seconds`, which defaults to the configured operation timeout. Their own timeouts report `authorization_timeout` and `delivery_timeout` respectively. If the operation expires first during the final check and the outcome is still unknown, the executor reports `deadline_exhausted`. A newly obtained receipt must be delivered within the remaining operation time.

### Inspect an expired write

Stop the original worker and wait for pending commits. Retrieve the failed plan's `StateSnapshot` from trusted storage. Use the original identity mode, thread, scope and key policy. The example uses business identity. The async `authorize` callback is required in **every** mode for inspection. It receives the checkpoint, as do any `scope` and `key` functions. Keep those functions free of side effects. Deny access if the original tenant or injected resource cannot be verified.

```python
from langchain_dawnray.inspection import inspect_expired_tool


async def inspect_comment(path, checkpoint, call_id, authorize_read, lookup, scope, key):
    return await inspect_expired_tool(
        path, checkpoint=checkpoint, tool_call_id=call_id, identity_mode="business",
        scope=scope, key=key, authorize=authorize_read, lookup=lookup, timeout_seconds=10,
    )
```

The read-only `lookup` receives the execution reference. Return a nonempty external ID for a unique matching record, `None` for uncertainty or `NotApplied()` only if all attempts are guaranteed to have no effect, even later. The observation never resumes the graph, delivers a message or artifact, or changes a checkpoint.

Authorization, journal reads and lookup share one `timeout_seconds` window. A shorter enclosing budget takes precedence. Exhausting this window raises `inspection_timeout`. A changed plan, checkpoint or business identity invalidates the check. A changed journal revision raises `inspection_stale`.

### Plans and inputs

- Use a mapping state whose `messages` end in a saved `AIMessage`. Give each call a unique, nonempty ID. Include only model-visible arguments. Register tools that return one successful JSON-compatible `ToolMessage`, including plain functions wrapped by LangGraph. Route graph commands, errors returned as results and tool-specific interrupts through separate nodes.
- Each call gets its own copy of the current tool plan. Older messages and host resources remain shared. Treat them as read-only. Keep `scope`, `key` and `recovery` callbacks deterministic and free of side effects. Scope and key callbacks can run repeatedly.
- Authorization and framework injection must use the same state. The adapter rechecks the target, tool, call ID, thread, checkpointer, store and runtime context after authorization. A changed binding raises `operation_identity_changed`. Changing argument values raises `operation_arguments_changed`. JSON distinguishes `true`, `1` and `1.0`. If the handler already started, verify any uncertain write.
- For tools with a Pydantic input model, each attempt validates current inputs, including the call ID, graph state, store or runtime where declared. Reading or verifying a saved result skips this input check. Keep validators free of side effects because the framework validates again at execution.

Isolate the journal and checkpointer by application and tenant. Restrict access to stored arguments, results and artifacts. Allow only one active worker per operation. Keep retries outside protected tools. Finish existing operations with their original packages and identity settings. Unversioned snapshots cannot be resumed as v1.

## 中文说明

如果各项调用的参数已经确定，但必须按顺序执行，请使用 `DawnrayToolNode`。若各项调用互不依赖，可以用 `RecoveryMiddleware` 保留 `create_agent` 的并行调度。

请在 Python 3.12 或更高版本的虚拟环境中安装。使用源码时，在仓库根目录运行 `python -m pip install . ./integrations/langchain`。

从 PyPI 安装时，请先选择[适配器](https://pypi.org/project/langchain-dawnray/)和[核心包](https://pypi.org/project/dawnray-runtime/)都已发布的版本。将 `VERSION` 替换为该版本号后，运行 `python -m pip install "langchain-dawnray==VERSION"`。pip 会一并安装同版本的核心包和所需的框架依赖。

例如，通知必须等评论发布成功后才能发送。节点按已保存的计划逐项执行，返回时才将整批 `ToolMessage` 一起交给图。同一批次中，后续工具从图状态读到的仍是执行前的消息。如果通知需要新生成的评论编号，请在后续图步骤中从回执读取编号，将它写入通知参数，保存新计划后再执行。

### 恢复与交接

图检查点记录模型安排了哪些调用，Dawnray 日志记录每项操作执行到了哪一步。只保存其中一份，新进程就可能找不到原计划或已取得的回执。请将两者都持久化，按应用和租户隔离。上例的临时目录和内存检查点仅供演示。

调用 `ainvoke` 或 `astream` 时，请提供稳定的 `configurable.thread_id` 并设置 `durability="sync"`，确保图先保存计划，再执行工具。接下来要区分两种恢复方式。

- **继续原线程的计划。** 默认模式 `identity_mode="thread"` 通过线程、助手消息编号和调用编号找到原操作。提供 `key(request)` 后，即使模型在同一线程内重新规划，也能找到原回执。换到其他线程，即使键相同也会视为另一项操作。
- **让另一个线程接手同一项操作。** 参照上面的 `business_options` 设置 `identity_mode="business"`。应用必须提供可信的作用域、稳定的业务键和异步授权回调。作用域不能为空，也不能用默认值 `"langchain"`。作用域与业务键的组合应能区分租户和目标资源，包括从图状态注入的资源。每个独立动作都要有自己的键。同一身份下更换工具或模型可见的参数会被拒绝。

每项操作在同一时间只能由一个执行者处理。等原执行者退出、后台写入结束后，新线程可以提交自己的计划，用当前的调用编号接收原回执和附件。跨线程共享的范围限于操作结果。要从原图暂停的位置继续执行，仍须回到原线程。

处理尚未完成的操作时，请沿用原日志、身份配置和配套软件包。没有版本标记的快照无法按 v1 恢复。

### 核实写入

工具抛出异常后，先等原执行者停止、日志写入结束。若操作仍在有效期内，请在原线程调用 `await app.ainvoke(None, config, durability="sync")`，让失败的节点再次运行。节点会复用已确认的结果。若操作已经到期，可以直接[只读核实](#核实过期写入)，无需恢复图。

对于尚未确认的写入，应用可以提供异步回调 `reconcile(request, identity)`，用原执行标识向服务查询。请按查到的结果选择返回值。

- 服务已确认成功，返回原始文本或表示成功的 `ToolMessage`。消息必须对应当前调用编号。若缺少工具名，节点会按计划补齐，名称冲突时则拒绝这条消息。
- 暂时无法确定结果，返回 `None`。获得新信息后，可以用 `Command(resume=True)` 让节点再查一次。恢复信号本身不能证明写入成功。
- 只有服务确认此前的尝试均未生效，今后也不可能生效，才返回 `NotApplied()`。若仍有时间和调用次数，节点可以再试一次。

同一工具可能既能读取也能写入。`recovery` 可以按工具名配置，也可以用函数根据本次调用选择策略。只对重复执行没有额外影响的操作使用 `safe_retry`。如果服务支持幂等键，工具可以把 `langchain_dawnray.execution_ref()` 的返回值传给它。

### 权限、期限与参数

一个线程保存的结果可能由另一个线程读取。`authorize(request)` 要检查当前调用方能否访问目标资源、完整回执和附件。线程模式下可省略该回调，业务模式下必须提供。允许访问时只返回 `None`，拒绝时抛出异常。返回布尔值或其他值会触发 `PermissionError`。业务服务也须自行检查权限。

通过 `configuration` 传入 `RuntimeConfiguration` 时，请把人工核实所需的时间算在内。恢复不会延长原期限。读取前和返回结果前的权限检查分别计时，时限由 `delivery_timeout_seconds` 指定，默认与配置的操作时限相同。两次检查达到自身时限时，分别报告 `authorization_timeout` 和 `delivery_timeout`。若在最后一次检查期间操作先到期且结果仍未知，则报告 `deadline_exhausted`。本次取得的回执须在原期限内返回，此前已保存的回执到期后仍可经授权读取。

每项调用都会复制一份本轮工具计划，但历史消息和应用资源仍然共享。授权时看到的状态必须和框架注入工具的状态一致，否则可能批准了对一个资源的访问，实际操作的却是另一个。请让 `scope`、`key` 和 `recovery` 回调返回稳定的结果，并避免副作用。

授权或查询服务期间，若目标资源的绑定发生变化，适配器会报告 `operation_identity_changed`。若改动参数值，则报告 `operation_arguments_changed`。比较 JSON 时，`true`、`1` 和 `1.0` 是三个不同的值。

保存的计划只包含模型可见的参数。如果工具声明了 Pydantic 输入模型，适配器会在每次尝试前结合当前调用编号、图状态、存储或运行上下文校验输入。读取或核实已有回执时跳过这一步。框架执行工具时还会校验一次，因此校验器应避免副作用。

### 核实过期写入

等原执行者停止、后台提交结束，从可信存储中取出失败计划对应的 `StateSnapshot`。参照上方 `inspect_comment`，调用 `langchain_dawnray.inspection.inspect_expired_tool`。示例采用业务模式，实际查询时请沿用原来的身份模式、线程以及确定作用域和业务键的规则。

**两种模式都必须提供异步回调，单独检查读取权限。** 授权回调和计算作用域、业务键的回调都能读取检查点。计算作用域和键时不得引入副作用。若无法核对原租户或注入的目标资源，请拒绝访问。

只读回调 `lookup` 用原执行标识向服务查询。查到唯一匹配的写入时，返回非空的外部编号。结果不明确时返回 `None`。只有全部尝试均未生效且以后也不可能生效，才返回 `NotApplied()`。查询不会恢复图、返回工具消息或附件，也不会改动检查点。

检查权限、读取数据库和查询服务共用 `timeout_seconds`。如果上层任务先到期，查询会提前结束。超时报告 `inspection_timeout`。计划、检查点或业务身份变化时，接口会停止查询。查询前后的日志版本或内容不一致时，接口会报告 `inspection_stale`。
