"""把应用选定的一项操作注册为 OpenAI Agents SDK 函数工具，让模型在重新规划时仍能复用同一份文本回执。"""

from collections.abc import Awaitable, Callable

from agents import FunctionTool
from agents.tool_context import ToolContext
from pydantic import BaseModel

from dawnray_runtime.execution import Authorize, Reconcile, ToolExecutor, ToolRecovery
from dawnray_runtime.native_model import read_json_object


def recovery_tool[T: BaseModel](
    executor: ToolExecutor, *, name: str, description: str, schema: type[T],
    scope: str, key: str, handler: Callable[[str, T], Awaitable[str]],
    recovery: ToolRecovery = "block_unknown", reconcile: Reconcile | None = None,
    authorize: Authorize | None = None,
) -> FunctionTool:
    """应用为每项操作绑定一个工具。模型可以填写公开参数，执行标识由应用和执行器确定。"""
    async def invoke(context: ToolContext, raw: str) -> str:
        """先检查参数，再执行工具。保留执行时抛出的异常，避免把错误信息当成成功回执保存。"""
        arguments = read_json_object(raw)
        params = schema.model_validate(arguments, strict=True, extra="forbid")
        return await executor.execute(
            scope=scope, key=key, tool=name, arguments=arguments,
            invoke=lambda reference: handler(reference, params), recovery=recovery,
            reconcile=reconcile, authorize=authorize,
        )

    return FunctionTool(name=name, description=description,
                        params_json_schema=schema.model_json_schema(), on_invoke_tool=invoke)
