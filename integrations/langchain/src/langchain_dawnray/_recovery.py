"""图节点和中间件各自决定调用顺序，在这里按同一规则核对计划、执行单项操作，并把回执交还给当前调用。"""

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
    """在工具内部取得本次操作的执行标识。重试时标识不变，可传给支持幂等键的服务。"""
    return _current.get()


def _isolate_plan(request: ToolCallRequest) -> tuple[ToolCallRequest, AIMessage]:
    """为每项调用复制本轮计划，避免回调改写同批其他调用。历史消息和应用资源仍与原图共享。"""
    if request.runtime.state is not request.state:
        raise ValueError("operation_identity_changed")
    message = saved_plan(request.state)
    call = request.tool_call
    calls = deepcopy(message.tool_calls)
    planned = next((item for item in calls if item["id"] == call["id"]), None)
    # Python 的字典比较会把 true、1 和 1.0 视为相等。按执行器使用的 JSON 规则比较才能区分它们。
    if planned is None or dumps_canonical_json(planned) != dumps_canonical_json(call):
        raise ValueError("expected a registered tool and an unchanged call from the saved plan")
    plan = message.model_copy(update={"tool_calls": calls})
    state = {**request.state, "messages": [*request.state["messages"][:-1], plan]}
    return request.override(state=state, tool_call=planned), plan


def _matching(result: ToolMessage | Command, call_id: str, name: str) -> ToolMessage:
    """确认回执属于当前调用。工具名缺失时可按计划补齐，名称冲突时不能替换。"""
    if (not isinstance(result, ToolMessage) or result.status != "success"
            or result.tool_call_id != call_id or result.name not in (None, name)):
        raise ValueError("expected a matching, successful ToolMessage")
    return result if result.name is not None else result.model_copy(update={"name": name})


def _receipt(result: ToolMessage | Command, call_id: str, name: str) -> str:
    """保存回执及附件时去掉原消息和调用编号。返回结果时使用当前计划的编号，避免混用不同线程的消息。"""
    message = _matching(result, call_id, name)
    return json.dumps(message.model_dump(exclude={"id", "tool_call_id"}), allow_nan=False)


def _validate_input(tool: BaseTool, request: ToolCallRequest) -> None:
    """用工具声明的输入模型检查本次注入的值。操作记录只保留模型可见的参数，避免把图状态一起保存。"""
    visible = tool.tool_call_schema
    if isinstance(visible, dict):
        return  # 工具只声明了 JSON 参数时，由应用的工具实现解释这些约束。
    args = request.tool_call["args"].copy()
    full = tool.get_input_schema()
    # 派生模型只用来识别框架注入的字段。自定义校验器仍在原模型上，实际校验必须使用原模型。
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
        # 缺少字段或整体验证失败时，异常可能带出整份图状态。只向调用方展示模型原本提供的输入。
        if hidden and any(not issue["loc"] or issue["loc"][0] in hidden or issue["input"] is args
                          for issue in error.errors()):
            raise ValidationError.from_exception_data(full.__name__, [{
                "type": "value_error", "loc": (), "input": request.tool_call["args"],
                "ctx": {"error": ValueError("invalid tool arguments for this request")},
            }]) from None
        raise


@dataclass(kw_only=True, eq=False)
class _Recovery:
    """默认按线程隔离回执。跨线程复用时，应用用 scope 和 key 指明同一项操作，
    再用 authorize 判断当前调用方能否访问目标资源和回执。

    本次请求按 recovery 选择策略，未指定时使用 block_unknown。恢复时原计划也必须允许重试。
    保存回执时去掉消息和调用编号，返回时再绑定到当前计划，以免新线程收到旧线程的编号。
    """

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
        """固定日志路径，并检查应用是否已为跨线程共享指定作用域、业务键和授权回调。"""
        self._check_options()
        if not callable(self.scope):
            check_scope(self.identity_mode, self.scope)
        self._executor = ToolExecutor(self.journal, configuration=self.configuration,
                                      delivery_timeout_seconds=self.delivery_timeout_seconds)

    def _check_options(self) -> None:
        """使用前重新核对身份模式，防止构造后修改配置，导致业务模式缺少键或权限检查。"""
        check_mode(self.identity_mode)
        if self.identity_mode == "business" and (not callable(self.key) or not callable(self.authorize)):
            raise ValueError("business identity requires key and authorize callbacks")

    def _identity(self, request: ToolCallRequest, thread: str, message: str, ref: str) -> tuple[str, str]:
        """根据当前模式确定操作的作用域和键。线程模式始终把线程号算在作用域内。"""
        self._check_options()
        return resolve_identity(request, mode=self.identity_mode, thread=thread, message=message, ref=ref,
                                scope=self.scope, key=self.key)

    async def awrap_tool_call(
        self, request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage:
        """用已保存的计划恢复当前调用。只有确实要执行工具时才进入 handler。

        查询服务和复用回执都要重新核对计划、作用域和权限。结果仍不明确时暂停图。
        收到恢复信号后，节点会重新读取日志并核实结果，不能直接把信号中的值当成服务回执。
        """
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
            """确认线程、工具和计划都没有变化，保证框架注入工具的状态就是刚才检查权限时使用的状态。"""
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
            """等待授权或查询服务时，图注入的资源可能已改变。因此还要核对原来的作用域、键和计划。"""
            if self.authorize is not None:
                await require_authorized(self.authorize(request))
            if self._identity(request, thread, message, ref) != (scope, key):
                raise ValueError("operation_identity_changed")
            check_binding()

        async def invoke(identity: str) -> str:
            """只在工具运行期间提供执行标识。参数校验、资源注入和调用跟踪仍由原框架处理。"""
            token = _current.set(identity)
            try:
                return _receipt(await handler(request), ref, name)
            finally:
                _current.reset(token)

        async def reconcile(identity: str) -> str | NotApplied | None:
            """由应用查询可信的服务记录，判断能否找回原回执或确认此前所有尝试均未生效。"""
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
            # 恢复时节点会从头查询。若仍无法确认，就跳过已经保存的恢复信号，等待新的核实机会。
            while True:
                interrupt({"reason": error.reason, "tool": name,
                           "tool_call_id": ref, "execution_ref": error.execution_ref})
        receipt = loads_strict_json(saved)
        if not isinstance(receipt, dict) or "id" in receipt or "tool_call_id" in receipt:
            raise ValueError("invalid tool receipt")
        return _matching(ToolMessage(**receipt, tool_call_id=ref), ref, name)
