"""通过 MCP 客户端恢复单项工具调用，保留结构化结果和元数据，让重启后的调用方能取回完整回执。"""

from collections.abc import Awaitable, Callable
from copy import deepcopy
from typing import cast

from mcp import Client
from mcp.types import CallToolResult, RequestParamsMeta

from dawnray_runtime.execution import Authorize, NotApplied, ToolExecutor, ToolRecovery

EXECUTION_REF = "dawnray/execution-ref"


def _receipt(result: CallToolResult) -> str:
    """服务可能在写入后才返回错误。只有成功的结果可以保存为回执，结构化内容和元数据也要一并保留。"""
    if result.is_error or result.result_type != "complete":
        raise RuntimeError("mcp_outcome_unconfirmed")
    return result.model_dump_json(by_alias=True)


async def call_tool(
    executor: ToolExecutor, client: Client, name: str, arguments: dict[str, object], *,
    scope: str, key: str, recovery: ToolRecovery = "block_unknown",
    reconcile: Callable[[str], Awaitable[CallToolResult | NotApplied | None]] | None = None,
    authorize: Authorize | None = None,
) -> CallToolResult:
    """应用指定服务范围和业务键。若服务支持去重，可从请求元数据读取每次重试都相同的执行标识。"""
    params = deepcopy(arguments)

    async def invoke(reference: str) -> str:
        """将执行标识放在元数据中，让工具的公开参数保持不变。"""
        meta = cast(RequestParamsMeta, {EXECUTION_REF: reference})
        return _receipt(await client.call_tool(name, params, meta=meta))

    async def lookup(reference: str) -> str | NotApplied | None:
        """查询得到的回执也必须满足直接调用时的成功条件。"""
        result = await reconcile(reference) if reconcile is not None else None
        if result is None or isinstance(result, NotApplied):
            return result
        return _receipt(result)

    saved = await executor.execute(
        scope=scope, key=key, tool=name, arguments=params, invoke=invoke,
        recovery=recovery, reconcile=lookup if reconcile is not None else None, authorize=authorize,
    )
    return CallToolResult.model_validate_json(saved)
