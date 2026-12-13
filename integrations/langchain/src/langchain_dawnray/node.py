"""逐个调用原生 ToolNode，外部操作的恢复与核实交给 Dawnray。"""

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Annotated, Any, get_args, get_origin

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, InjectedToolCallId
from langchain_core.tools.base import get_all_basemodel_annotations
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.constants import CONFIG_KEY_CHECKPOINTER
from langgraph.prebuilt import InjectedState, InjectedStore, ToolNode, ToolRuntime
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command, interrupt
from pydantic import ValidationError

from dawnray_runtime import RuntimeConfiguration
from dawnray_runtime.execution import NotApplied, ToolExecutor, ToolOutcomeUnknown, ToolRecovery

_current = ContextVar[str]("dawnray_execution_ref")


def execution_ref() -> str:
    """在工具函数内取本次操作的稳定标识，可传给支持幂等键的服务。"""
    return _current.get()


def _plan(state: dict[str, Any]) -> AIMessage:
    """在首项派发前核对本轮计划，避免两个请求共用同一个消息回执。"""
    message = state["messages"][-1]
    if not isinstance(message, AIMessage) or not message.id or message.invalid_tool_calls:
        raise ValueError("expected a checkpointed AIMessage with valid tool calls")
    ids = [call["id"] for call in message.tool_calls]
    if not all(ref and ref.strip() for ref in ids) or len(ids) != len(set(ids)):
        raise ValueError("tool call IDs must be nonempty and unique")
    return message


def _matching(result: ToolMessage | Command, call_id: str, name: str) -> ToolMessage:
    """核对当前请求与回执的身份，缺名时使用计划中的名称。"""
    if (not isinstance(result, ToolMessage) or result.status != "success"
            or result.tool_call_id != call_id or result.name not in (None, name)):
        raise ValueError("expected a matching, successful ToolMessage")
    return result if result.name is not None else result.model_copy(update={"name": name})


def _receipt(result: ToolMessage | Command, call_id: str, name: str) -> str:
    """重放时由当前计划提供消息和调用编号。"""
    message = _matching(result, call_id, name)
    return json.dumps(message.model_dump(exclude={"id", "tool_call_id"}), allow_nan=False)


def _validate_input(tool: BaseTool, request: ToolCallRequest) -> None:
    """每次派发前在原模型上校验本次注入值。日志和业务键仅使用原计划。"""
    visible = tool.tool_call_schema
    if isinstance(visible, dict):
        return  # 纯 JSON 描述由宿主工具解释。
    args = request.tool_call["args"].copy()
    full = tool.get_input_schema()
    # 只用派生模型识别哪些字段由框架提供。它不保留原模型的自定义验证器。
    annotations = get_all_basemodel_annotations(full)
    hidden = annotations.keys() - get_all_basemodel_annotations(visible).keys()
    if hidden.intersection(args):
        raise ValueError("expected only model-visible tool arguments")
    runtime = request.runtime
    for name in hidden:
        annotation = annotations[name]
        markers = ()
        if get_origin(annotation) is Annotated:
            annotation, *markers = get_args(annotation)
        if (get_origin(annotation) or annotation) is ToolRuntime:
            args[name] = runtime
        for marker in markers:
            kind = marker if isinstance(marker, type) else type(marker)
            if issubclass(kind, InjectedToolCallId):
                args[name] = request.tool_call["id"]
            elif issubclass(kind, InjectedState):
                key = marker.field if isinstance(marker, InjectedState) else None
                if not key:
                    args[name] = runtime.state
                elif key in runtime.state:
                    args[name] = runtime.state[key]
            elif issubclass(kind, InjectedStore):
                if runtime.store is None:
                    raise ValueError("expected a graph store for InjectedStore")
                args[name] = runtime.store
    if not hasattr(full, "model_validate"):
        full.parse_obj(args)
        return
    try:
        full.model_validate(args)
    except ValidationError as error:
        # 缺字段和整体校验的错误可能携带整份图状态。只向调用者展示原始模型输入。
        if hidden and any(not issue["loc"] or issue["loc"][0] in hidden or issue["input"] is args
                          for issue in error.errors()):
            raise ValidationError.from_exception_data(full.__name__, [{
                "type": "value_error", "loc": (), "input": request.tool_call["args"],
                "ctx": {"error": ValueError("invalid tool arguments for this request")},
            }]) from None
        raise


@dataclass(kw_only=True, eq=False)
class _Recovery:
    """工具执行和外部查询共享调用身份及当前授权。"""

    journal: str | Path
    configuration: RuntimeConfiguration = field(default_factory=RuntimeConfiguration)
    delivery_timeout_seconds: float | None = None
    recovery: Mapping[str, ToolRecovery] | Callable[[ToolCallRequest], ToolRecovery] = field(default_factory=dict)
    scope: str | Callable[[ToolCallRequest], str] = "langchain"
    key: Callable[[ToolCallRequest], str] | None = None
    reconcile: Callable[[ToolCallRequest, str], Awaitable[str | ToolMessage | NotApplied | None]] | None = None
    authorize: Callable[[ToolCallRequest], Awaitable[None]] | None = None

    def __post_init__(self) -> None:
        """构造时绑定日志文件，进程切换工作目录后仍按原路径恢复。"""
        self._executor = ToolExecutor(self.journal, configuration=self.configuration,
                                      delivery_timeout_seconds=self.delivery_timeout_seconds)

    async def awrap_tool_call(
        self, request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage:
        """从持久化的线程、消息和调用确定身份。业务键可跨模型重新规划复用。"""
        info = request.runtime.execution_info
        saver = request.runtime.config.get("configurable", {}).get(CONFIG_KEY_CHECKPOINTER)
        if (info is None or not isinstance(info.thread_id, str) or not info.thread_id.strip()
                or not isinstance(saver, BaseCheckpointSaver)):
            raise ValueError("Dawnray requires a checkpointer and a nonempty thread_id")
        plan = _plan(request.state)
        call = request.tool_call
        ref, name = call["id"], call["name"]
        tool = request.tool
        if not ref or tool is None or tool.name != name or call not in plan.tool_calls:
            raise ValueError("expected a registered tool and an unchanged call from the saved plan")
        namespace = self.scope(request) if callable(self.scope) else self.scope
        if not isinstance(namespace, str) or not namespace.strip():
            raise ValueError("expected a nonempty application scope")
        scope = json.dumps([namespace, info.thread_id, "business" if self.key else "message"])
        key = self.key(request) if self.key else json.dumps([plan.id, ref])
        policy = self.recovery(request) if callable(self.recovery) else self.recovery.get(name, "block_unknown")

        async def invoke(identity: str) -> str:
            """让原生节点处理参数校验、工具注入与追踪。"""
            token = _current.set(identity)
            try:
                return _receipt(await handler(request), ref, name)
            finally:
                _current.reset(token)

        async def reconcile(identity: str) -> str | NotApplied | None:
            """仅宿主的可信回查可补录结果或确认操作未发生。"""
            if self.reconcile is None:
                return None
            result = await self.reconcile(request, identity)
            if result is None or isinstance(result, NotApplied):
                return result
            if isinstance(result, str):
                result = ToolMessage(content=result, name=name, tool_call_id=ref)
            return _receipt(result, ref, name)

        try:
            saved = await self._executor.execute(
                scope=scope, key=key, tool=name, arguments=call["args"],
                invoke=invoke, validate=partial(_validate_input, tool, request), recovery=policy,
                reconcile=reconcile if self.reconcile else None,
                authorize=partial(self.authorize, request) if self.authorize else None,
            )
        except ToolOutcomeUnknown as error:
            # 恢复会从节点开头重查。跳过已保存的 resume 值，绝不把这些值当作外部收据。
            while True:
                interrupt({"reason": "tool_result_unknown", "tool": name,
                           "tool_call_id": ref, "execution_ref": error.execution_ref})
        return _matching(ToolMessage(**json.loads(saved), tool_call_id=ref), ref, name)


@dataclass(eq=False)
class DawnrayToolNode(_Recovery):
    """用于 MessagesState 的异步工具节点。当前调用未确认时，后续调用不会派发。"""

    tools: Sequence[BaseTool | Callable]

    def __post_init__(self) -> None:
        """不将派发异常作为可正常继续的工具消息。"""
        super().__post_init__()
        self._node = ToolNode(self.tools, handle_tool_errors=False, awrap_tool_call=self.awrap_tool_call)
        if len(self._node.tools_by_name) != len(self.tools):
            raise ValueError("duplicate tool names")

    async def __call__(self, state: dict[str, Any], config: RunnableConfig) -> dict[str, list[ToolMessage]]:
        """沿用原图的线程、状态、上下文和工具参数注入。"""
        results = []
        calls = _plan(state).tool_calls
        if any(call["name"] not in self._node.tools_by_name for call in calls):
            raise ValueError("expected registered tools")
        for call in calls:
            output = await self._node.ainvoke([call], config)
            results.extend(output["messages"])
        return {"messages": results}
