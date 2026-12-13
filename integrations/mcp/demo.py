"""通过内存传输连接本地 MCP 服务，核对结构化结果、错误与重入次数。"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import Client
from mcp.types import CallToolResult, TextContent
from mcp.server.mcpserver import Context, MCPServer

from dawnray_mcp import EXECUTION_REF, call_tool
from dawnray_runtime.execution import ToolExecutor, ToolOutcomeUnknown


async def demo(path: Path) -> None:
    """同一业务动作重新进入时复用结果，回执不明确时禁止再次派发。"""
    server = MCPServer("reviews")
    writes = []

    @server.tool()
    def post(body: str, ctx: Context) -> CallToolResult:
        """模拟写入后可能丢失回执的评论服务。"""
        writes.append(dict(ctx.request_context.meta or {})[EXECUTION_REF])
        if body == "timeout":
            return CallToolResult(is_error=True, content=[])
        return CallToolResult(content=[TextContent(type="text", text="saved")],
                              structured_content={"id": len(writes)})

    async with Client(server) as client:
        async def publish(key: str, body: str) -> CallToolResult:
            """模拟每次接手时创建一个新执行器。"""
            return await call_tool(ToolExecutor(path), client, "post", {"body": body},
                                   scope="tenant-a/reviews", key=key)

        first = await publish("pr-42", "ready")
        replay = await publish("pr-42", "ready")
        assert first.structured_content == {"id": 1} and replay == first
        try:
            await publish("pr-43", "timeout")
        except RuntimeError as error:
            assert str(error) == "mcp_outcome_unconfirmed"
        else:
            raise AssertionError("MCP error accepted as success")
        try:
            await publish("pr-43", "timeout")
        except ToolOutcomeUnknown as blocked:
            assert len(writes) == 2 and writes[1] == blocked.execution_ref != writes[0]
        else:
            raise AssertionError("Unconfirmed write replayed")
        print("MCP: 2 writes, 1 receipt reused, 1 unresolved")


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        asyncio.run(demo(Path(tmp) / "reviews.db"))
