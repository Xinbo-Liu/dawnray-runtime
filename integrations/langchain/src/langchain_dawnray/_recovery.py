"""图节点与中间件共用的计划验证、操作身份、参数注入和回执转换。"""

import json
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Annotated, Any, cast, get_args, get_origin

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import BaseTool, InjectedToolCallId
from langchain_core.tools.base import get_all_basemodel_annotations
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.constants import CONFIG_KEY_CHECKPOINTER
from langgraph.prebuilt import InjectedState, InjectedStore, ToolRuntime
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command, interrupt
from pydantic import ValidationError

from dawnray_runtime import RuntimeConfiguration
from dawnray_runtime.execution import NotApplied, ToolExecutor, ToolOutcomeUnknown, ToolRecovery
from dawnray_runtime.execution_ports import require_authorized
from dawnray_runtime.strict_json import dumps_canonical_json, loads_strict_json
from langchain_dawnray._identity import DEFAULT_SCOPE, IdentityMode, check_mode, check_scope, resolve_identity, saved_plan

_current = ContextVar[str]("dawnray_execution_ref")


def execution_ref() -> str:
    """在工具函数内取本次操作的稳定标识，可传给支持幂等键的服务。"""
    return _current.get()


def _isolate_plan(request: ToolCallRequest) -> tuple[ToolCallRequest, AIMessage]:
    """隔离本轮工具调用列表，防止回调改写同批其他调用。历史消息和宿主资源仍共享。"""
    if request.runtime.state is not request.state:
        raise ValueError("operation_identity_changed")
    message = saved_plan(request.state)
    call = request.tool_call
    calls = deepcopy(message.tool_calls)
    planned = next((item for item in calls if item["id"] == call["id"]), None)
    # 与执行器使用同一 JSON 语义。字典相等会混淆 true、1 和 1.0。
    if planned is None or dumps_canonical_json(planned) != dumps_canonical_json(call):
        raise ValueError("expected a registered tool and an unchanged call from the saved plan")
    plan = message.model_copy(update={"tool_calls": calls})
    state = {**request.state, "messages": [*request.state["messages"][:-1], plan]}
    return request.override(state=state, tool_call=planned), plan


def _matching(result: ToolMessage | Command, call_id: str, name: str) -> ToolMessage:
    """核对当前请求与回执的身份，缺名时使用计划中的名称。"""
    if (not isinstance(result, ToolMessage) or result.status != "success"
            or result.tool_call_id != call_id or result.name not in (None, name)):
        raise ValueError("expected a matching, successful ToolMessage")
    return result if result.name is not None else result.model_copy(update={"name": name})


def _receipt(result: ToolMessage | Command, call_id: str, name: str) -> str:
    """保存回执内容和附件，交付时按当前计划绑定调用编号。"""
    message = _matching(result, call_id, name)
    return json.dumps(message.model_dump(exclude={"id", "tool_call_id"}), allow_nan=False)


def _validate_input(tool: BaseTool, request: ToolCallRequest) -> None:
    """用工具声明的输入模型校验本次注入值，只把模型可见参数写入操作记录。"""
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
        markers: list[Any] = []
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
    identity_mode: IdentityMode = "thread"
    scope: str | Callable[[ToolCallRequest], str] = DEFAULT_SCOPE
    key: Callable[[ToolCallRequest], str] | None = None
    reconcile: Callable[[ToolCallRequest, str], Awaitable[str | ToolMessage | NotApplied | None]] | None = None
    authorize: Callable[[ToolCallRequest], Awaitable[None]] | None = None

    def __post_init__(self) -> None:
        """拒绝缺少隔离或核权条件的跨线程配置，构造时固定日志路径。"""
        self._check_options()
        if not callable(self.scope):
            check_scope(self.identity_mode, self.scope)
        self._executor = ToolExecutor(self.journal, configuration=self.configuration,
                                      delivery_timeout_seconds=self.delivery_timeout_seconds)

    def _check_options(self) -> None:
        """构造和使用时都核对身份模式，业务模式必须同时提供键和授权回调。"""
        check_mode(self.identity_mode)
        if self.identity_mode == "business" and (not callable(self.key) or not callable(self.authorize)):
            raise ValueError("business identity requires key and authorize callbacks")

    def _identity(self, request: ToolCallRequest, thread: str, message: str, ref: str) -> tuple[str, str]:
        """线程模式把线程号纳入作用域，业务模式用独立的作用域结构跨线程识别同一操作。"""
        self._check_options()
        return resolve_identity(request, mode=self.identity_mode, thread=thread, message=message, ref=ref,
                                scope=self.scope, key=self.key)

    async def awrap_tool_call(
        self, request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage:
        """核对已保存的计划，按操作身份执行、回查或复用回执，交付时绑定当前调用编号。"""
        info = request.runtime.execution_info
        saver = request.runtime.config.get("configurable", {}).get(CONFIG_KEY_CHECKPOINTER)
        if (info is None or not isinstance(info.thread_id, str) or not info.thread_id.strip()
                or not isinstance(saver, BaseCheckpointSaver)):
            raise ValueError("Dawnray requires a checkpointer and a nonempty thread_id")
        request, plan = _isolate_plan(request)
        runtime, state = request.runtime, request.state
        store, context = runtime.store, runtime.context
        call = request.tool_call
        ref, name = call["id"], call["name"]
        tool = request.tool
        if not ref or tool is None or tool.name != name:
            raise ValueError("expected a registered tool and an unchanged call from the saved plan")
        original = dumps_canonical_json(plan.tool_calls)
        thread, message, arguments = info.thread_id, cast(str, plan.id), call["args"]

        def check_binding() -> None:
            """核对线程、工具和原计划，确保授权与框架注入使用同一份调用状态。"""
            config = runtime.config.get("configurable", {})
            if (request.runtime is not runtime or request.state is not state or runtime.state is not state
                    or runtime.store is not store or runtime.context is not context
                    or runtime.execution_info is None or runtime.execution_info.thread_id != thread
                    or config.get("thread_id") != thread or config.get(CONFIG_KEY_CHECKPOINTER) is not saver
                    or runtime.tool_call_id != ref or request.tool is not tool or tool.name != name):
                raise ValueError("operation_identity_changed")
            if (not state.get("messages") or state["messages"][-1] is not plan or plan.id != message
                    or request.tool_call is not call or call["id"] != ref or call["name"] != name
                    or call["args"] is not arguments or not any(item is call for item in plan.tool_calls)):
                raise ValueError("operation_identity_changed")
            if plan.invalid_tool_calls or dumps_canonical_json(plan.tool_calls) != original:
                raise ValueError("operation_arguments_changed")

        check_binding()
        scope, key = self._identity(request, thread, message, ref)
        policy = self.recovery(request) if callable(self.recovery) else self.recovery.get(name, "block_unknown")
        check_binding()

        async def authorize() -> None:
            """注入资源可能在等待授权或外部回查时变化，只有原计划可以继续。"""
            if self.authorize is not None:
                await require_authorized(self.authorize(request))
            if self._identity(request, thread, message, ref) != (scope, key):
                raise ValueError("operation_identity_changed")
            check_binding()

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
                scope=scope, key=key, tool=name, arguments=arguments,
                invoke=invoke, validate=partial(_validate_input, tool, request), recovery=policy,
                reconcile=reconcile if self.reconcile else None,
                authorize=authorize,
            )
        except ToolOutcomeUnknown as error:
            # 恢复会从节点开头重查。跳过已保存的 resume 值，绝不把这些值当作外部收据。
            while True:
                interrupt({"reason": error.reason, "tool": name,
                           "tool_call_id": ref, "execution_ref": error.execution_ref})
        receipt = loads_strict_json(saved)
        if not isinstance(receipt, dict) or "id" in receipt or "tool_call_id" in receipt:
            raise ValueError("invalid tool receipt")
        return _matching(ToolMessage(**receipt, tool_call_id=ref), ref, name)
