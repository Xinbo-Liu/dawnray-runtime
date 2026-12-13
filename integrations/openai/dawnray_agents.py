"""将有明确业务身份的文本操作注册为 OpenAI Agents SDK 函数工具。"""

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
    """每项业务动作绑定一个工具，模型只能提供公开参数，不能指定执行标识。"""
    async def invoke(context: ToolContext, raw: str) -> str:
        """先校验参数。派发异常直接传给调用方，避免将错误文本保存为成功结果。"""
        arguments = read_json_object(raw)
        params = schema.model_validate(arguments, strict=True, extra="forbid")
        return await executor.execute(
            scope=scope, key=key, tool=name, arguments=arguments,
            invoke=lambda reference: handler(reference, params), recovery=recovery,
            reconcile=reconcile, authorize=authorize,
        )

    return FunctionTool(name=name, description=description,
                        params_json_schema=schema.model_json_schema(), on_invoke_tool=invoke)
