# langchain-dawnray

Recover interrupted tool calls in LangGraph and LangChain. Use `DawnrayToolNode` when a later call needs an earlier result, such as the ID of a posted comment. Use `RecoveryMiddleware` with `create_agent` when calls can run independently. Both use your existing graph checkpointer and a Dawnray journal.

Python 3.12+ · MIT · Beta

## Installation

Install [langchain-dawnray](https://pypi.org/project/langchain-dawnray/0.1.0b2/) from PyPI in a fresh virtual environment.

```sh
python -m pip install langchain-dawnray==0.1.0b2
```

Pip installs [dawnray-runtime](https://pypi.org/project/dawnray-runtime/0.1.0b2/) at the same version, LangChain `>=1.6,<2` and LangGraph `>=1.3,<2`. Import the node from `langchain_dawnray` and the middleware from `langchain_dawnray.middleware`.

[Current middleware guide](https://github.com/Xinbo-Liu/dawnray-runtime/blob/main/integrations/langchain/middleware.md) · [Cross-process example](https://github.com/Xinbo-Liu/dawnray-runtime/blob/v0.1.0b2/integrations/langchain/examples/disk_recovery.py) · [Source and checksums](https://github.com/Xinbo-Liu/dawnray-runtime/releases/tag/v0.1.0b2)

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
        print(result["messages"][-1].content)


asyncio.run(review())
```

This prints `tests passed`. In an existing graph, replace just the tools node. Use `ainvoke` or `astream` with a checkpointer and a unique, stable thread ID. For process recovery, keep both a durable graph checkpointer and a persistent journal file. The temporary directory and in-memory checkpointer above last only for this example. Commit the model message before dispatch with synchronous graph durability.

## Recover a write

The first tool exception reaches the caller. After the original worker stops, resume the failed node with `await app.ainvoke(None, config, durability="sync")`. The node reuses saved results. A missing result blocks by default. To verify it, pass an async `reconcile(request, identity)` callback to the node.

- Return the original text or a successful JSON-compatible `ToolMessage` for the current call when the provider confirms the write. Match the call ID and the tool name. A missing name is filled from the plan. A conflicting name keeps the operation unresolved.
- Return `None` when uncertain. The graph raises an interrupt with the execution reference and leaves subsequent calls pending. When new evidence is available, send `Command(resume=True)` on the same thread. Only the trusted callback can resolve the outcome. Resume values are never accepted as receipts.
- Return `dawnray_runtime.execution.NotApplied()` only if the provider confirms all prior attempts had no effect and cannot complete later. This permits one new attempt, subject to authorization and the original budget.

Set `recovery` to a tool-name mapping or a function of `ToolCallRequest`. Choose `safe_retry` only for repeatable operations. Inside a tool, pass `langchain_dawnray.execution_ref()` to providers supporting idempotency keys. Always enforce permissions on the resource. Use an async `authorize(request)` callback that raises on denial to check current access even when reusing results.

## Configuration

Both the node and middleware accept `configuration=RuntimeConfiguration(timeout_seconds=3600)` from `dawnray_runtime` and `delivery_timeout_seconds` for the final authorization check. Choose a deadline that includes the expected time for human review. Resuming a pending operation keeps its original deadline. After expiry, check with the provider separately. Reading an already saved receipt only requires a new, time-limited authorization check.

The adapter requires a checkpointer and a nonempty thread ID. Pass only model-visible arguments in the plan. Before each attempt, the node and middleware run the original Pydantic model with the current call ID, graph state, store or runtime where declared. A retry with the same key uses the latest injected values. Reading or verifying an earlier result skips this input check. Keep validators free of side effects because the framework also runs them when it calls the tool.

- The default identity uses the thread ID, persisted assistant message ID and tool call ID. For a replan, supply `key(request)` returning a stable business operation ID within the thread. Use separate journals or supply a distinct `scope` for each application and tenant. A scope can be a string or a function of the trusted request context. Isolate the graph checkpointer itself by tenant as well. Keep the same key strategy across deployments. Never reuse a key for a different operation.
- Use a single active owner per operation. Restrict access to the journal, which stores private arguments, replies and artifacts. A provider may complete a request even after an interrupt.
- Use a mapping state ending in a persisted `AIMessage` in `messages`. The adapter supports registered tools returning a single successful JSON-compatible `ToolMessage`, including plain functions converted by LangGraph. Route tools that return graph commands, signal errors as results or raise their own interrupts through a separate node. Keep retries outside protected tools.

## Working from a checkout

To build both packages from the [repository](https://github.com/Xinbo-Liu/dawnray-runtime) root, run `python -m pip install . ./integrations/langchain`. The adapter source distribution includes `middleware.md` and `examples/disk_recovery.py`. The cross-process example also needs `langgraph-checkpoint-sqlite>=3.2,<4`.

## 中文说明

在 Python 3.12 或更高版本的虚拟环境中运行 `python -m pip install langchain-dawnray==0.1.0b2`。pip 会自动安装同版核心包、LangChain 和 LangGraph。工具调用有先后依赖时使用 `DawnrayToolNode`，相互独立的调用可以通过 `RecoveryMiddleware` 并行处理。

计划只携带模型可见的参数。每次准备执行工具时，节点和中间件都会用工具原有的 Pydantic 模型校验参数。即使沿用同一业务键，调用编号、图状态、存储或运行上下文也取自本次请求。读取或核实已有结果时跳过这一步。框架实际调用工具时还会校验一次，因此校验器应避免产生副作用。

节点和中间件都接受 `configuration=RuntimeConfiguration(timeout_seconds=3600)` 及交付核权时限 `delivery_timeout_seconds`。首次设置操作期限时请预留人工核实时间，恢复沿用原期限。回查返回的消息必须匹配当前调用编号，工具名缺失时从计划补齐，名称冲突时暂停后续执行。

将原图的工具节点替换为 `DawnrayToolNode`，使用异步接口和持久化检查点。图负责保存模型计划，Dawnray 单独记录每项操作。任务中断后，先确认原工作进程已停止，再沿用同一线程和日志恢复。首次异常向调用方传播，恢复时遇到未确认的写入会暂停后续调用。由 `reconcile` 查询外部服务，确认成功后补录原结果，证据不足时返回 `None`。只有服务明确保证此前所有尝试均未生效且不会迟到生效时，才返回 `NotApplied()`。人工恢复信号只触发核实，不能充当成功回执。
