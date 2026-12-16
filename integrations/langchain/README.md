# langchain-dawnray

Recover interrupted tool calls in LangGraph and LangChain. Use `DawnrayToolNode` when a later call needs an earlier result, such as the ID of a posted comment. Use `RecoveryMiddleware` with `create_agent` when calls can run independently. Both use your existing graph checkpointer and a Dawnray journal.

Python 3.12+ · MIT

## Installation

From the repository root, install both packages in a fresh environment.

```sh
python -m pip install . ./integrations/langchain
```

For a published release, replace `VERSION` with the version on the [adapter package page](https://pypi.org/project/langchain-dawnray/) and run `python -m pip install "langchain-dawnray==VERSION"`. Pip installs the same version of [dawnray-runtime](https://pypi.org/project/dawnray-runtime/) and the required LangChain and LangGraph dependencies.

Import the node from `langchain_dawnray` and the middleware from `langchain_dawnray.middleware`. The adapter source distribution includes [the middleware guide](https://github.com/Xinbo-Liu/dawnray-runtime/blob/main/integrations/langchain/middleware.md) and [the cross-process example](https://github.com/Xinbo-Liu/dawnray-runtime/blob/main/integrations/langchain/examples/README.md).

## Add the node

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

The first tool exception reaches the caller. Once the original worker stops, resume the failed node on its thread with `await app.ainvoke(None, config, durability="sync")`. The node reuses confirmed results. An uncertain write blocks by default. Supply an async `reconcile(request, identity)` to query the service using the original execution reference.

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

Stop the previous worker before another thread submits the same intent in its own checkpointed plan. The new thread receives the original receipt and artifacts with its **current** call ID. An uncertain write still needs a trusted lookup. Resume an interrupted graph on its original thread. Switching identity modes or journals can bypass earlier records.

## Configuration

### Authorization and deadlines

Enforce permissions at the service. An async `authorize(request)` checks current access to the target and the full receipt, including artifacts. Return `None` on success and raise on denial. Other return values, including booleans, raise `PermissionError`. This callback is optional in thread mode and required in business mode.

Set the operation deadline through `configuration` with `RuntimeConfiguration` from `dawnray_runtime`. Allow time for human review. Recovery keeps the original deadline. Previously completed receipts remain available to authorized readers after expiry.

When supplied, `authorize` runs before journal lookup and again before delivery, including after a provider lookup. Each check gets `delivery_timeout_seconds`, which defaults to the configured operation timeout. The two timeout reasons are `authorization_timeout` and `delivery_timeout` respectively. Delivery of a newly obtained receipt also uses the remaining operation time.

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

在 Python 3.12 或更高版本的虚拟环境中，从仓库根目录执行 `python -m pip install . ./integrations/langchain`。有先后依赖的调用使用 `DawnrayToolNode`，相互独立的调用可以用 `RecoveryMiddleware` 并行处理。

### 恢复与交接

图检查点保存计划，Dawnray 日志保存各项操作。跨进程恢复需要同时持久化两者，并按应用和租户隔离。调用 `ainvoke` 或 `astream` 时提供稳定的 `configurable.thread_id`，设置 `durability="sync"`，让图在派发前保存计划。上例的临时目录和内存检查点只用于演示。

- **线程内恢复。** 默认的 `identity_mode="thread"` 按线程、助手消息编号和调用编号定位操作。提供 `key(request)` 后，同一线程内重新规划也能复用回执。换线程会产生独立的操作。
- **跨线程交接。** 按上方 `business_options` 示例设置 `identity_mode="business"`。必须提供非空且区别于默认值 `"langchain"` 的可信作用域、稳定业务键和异步授权回调。作用域或键应包含租户和实际目标资源，包括由图状态注入的资源。每个动作分配独立的键。用同一身份更换工具或可见参数会被拒绝。

同一操作只允许一个活动执行者。等原执行者停止后，新线程可以提交独立计划，使用当前调用编号接收原回执和附件。恢复原图的中断仍须回到原线程。未完成的操作应沿用原日志、身份配置和配套软件包。无版本快照不能按 v1 恢复。

### 核实写入

首次工具异常会传给调用方。原执行者停止后，用 `await app.ainvoke(None, config, durability="sync")` 恢复失败的节点。节点复用已确认的结果，遇到未确认的写入会暂停后续调用。通过异步 `reconcile(request, identity)` 按原执行标识查询服务。

- 已确认成功时，返回原始文本或成功的 `ToolMessage`。消息须匹配当前调用编号，缺少工具名时按计划补齐，名称冲突会被拒绝。
- 证据不足时返回 `None`。有新证据后，用 `Command(resume=True)` 触发回查。恢复信号本身不能充当回执。
- 只有服务确认此前所有尝试均未生效且不会迟到生效时，才返回 `NotApplied()`，允许在剩余额度内重新尝试一次。

`recovery` 可按工具名称配置，也可用函数按调用选择策略。仅对可安全重复的操作使用 `safe_retry`。服务支持幂等键时，可在工具内传入 `langchain_dawnray.execution_ref()` 的返回值。

### 权限、期限与参数

`authorize(request)` 检查当前主体对目标、完整回执和附件的访问权限。线程模式下可选，业务模式下必填。通过时只返回 `None`，拒绝时抛出异常。返回布尔值或其他值会触发 `PermissionError`。业务服务也须检查权限。

通过 `configuration` 传入 `RuntimeConfiguration`，为人工核实预留时间。恢复沿用原操作期限。读取前和交付前的权限检查分别使用 `delivery_timeout_seconds`，默认采用配置的操作时限，超时分别报告 `authorization_timeout` 和 `delivery_timeout`。本次取得的结果交付还受原操作期限约束。过期后，原先已完成的回执仍可授权读取。

每次调用独立复制本轮工具计划。授权与框架注入必须使用相同的状态。`scope`、`key` 和 `recovery` 回调应保持结果稳定且无副作用，历史消息和宿主资源仍然共享。授权或回查期间改变目标绑定会触发 `operation_identity_changed`，改写参数值会触发 `operation_arguments_changed`。JSON 比较会区分 `true`、`1` 和 `1.0`。

计划只携带模型可见的参数。工具声明了 Pydantic 输入模型时，每次尝试都使用当前请求的调用编号、图状态、存储或运行上下文进行校验。读取或核实已有回执会跳过这一步。框架执行工具时还会校验一次，因此校验器应避免副作用。

### 核实过期写入

先停止执行者并等待后台提交结束。从可信存储取出原失败计划的 `StateSnapshot`，按上方 `inspect_comment` 示例调用 `langchain_dawnray.inspection.inspect_expired_tool`。示例使用业务模式，实际查询须沿用原身份模式、线程、作用域和键策略。**所有模式都必须提供异步读取授权**。授权、作用域和键回调都接收检查点。作用域和键回调须无副作用。无法核对原租户或注入资源时，必须拒绝访问。

只读 `lookup` 按原执行标识查询。唯一匹配时返回非空外部编号，证据不足时返回 `None`，只有在全部尝试都未生效且以后也不会生效时才能返回 `NotApplied()`。任何结论都不会恢复图、交付工具消息或附件，也不会改变检查点。

授权、读库和外查共用 `timeout_seconds`，上层预算更短时沿用上层截止，超时报 `inspection_timeout`。计划、检查点或业务身份变化时停止查询。前后日志版本或内容不一致时报告 `inspection_stale`。
