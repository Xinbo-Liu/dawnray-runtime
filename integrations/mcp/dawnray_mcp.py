"""通过 MCP 客户端派发一项可恢复操作，保留完整的工具回执。"""

from collections.abc import Awaitable, Callable
from copy import deepcopy
from typing import cast

from mcp import Client
from mcp.types import CallToolResult, RequestParamsMeta

from dawnray_runtime.execution import Authorize, NotApplied, ToolExecutor, ToolRecovery

EXECUTION_REF = "dawnray/execution-ref"


def _receipt(result: CallToolResult) -> str:
    """错误回执无法证明没有写入。仅保存完整成功结果，保留结构化内容与元数据。"""
    if result.is_error or result.result_type != "complete":
        raise RuntimeError("mcp_outcome_unconfirmed")
    return result.model_dump_json(by_alias=True)


async def call_tool(
    executor: ToolExecutor, client: Client, name: str, arguments: dict[str, object], *,
    scope: str, key: str, recovery: ToolRecovery = "block_unknown",
    reconcile: Callable[[str], Awaitable[CallToolResult | NotApplied | None]] | None = None,
    authorize: Authorize | None = None,
) -> CallToolResult:
    """宿主指定服务范围和业务键。服务端可读取请求元数据中的稳定执行标识。"""
    params = deepcopy(arguments)

    async def invoke(reference: str) -> str:
        """将执行标识放入元数据，不改变工具公开参数。"""
        meta = cast(RequestParamsMeta, {EXECUTION_REF: reference})
        return _receipt(await client.call_tool(name, params, meta=meta))

    async def lookup(reference: str) -> str | NotApplied | None:
        """用相同的成功判据核对外部回执。"""
        result = await reconcile(reference) if reconcile is not None else None
        if result is None or isinstance(result, NotApplied):
            return result
        return _receipt(result)

    saved = await executor.execute(
        scope=scope, key=key, tool=name, arguments=params, invoke=invoke,
        recovery=recovery, reconcile=lookup if reconcile is not None else None, authorize=authorize,
    )
    return CallToolResult.model_validate_json(saved)
