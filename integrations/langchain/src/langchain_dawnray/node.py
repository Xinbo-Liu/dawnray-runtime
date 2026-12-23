"""按计划依次调用工具。前一步的结果尚未确认时，后续请求都要等待。"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.prebuilt import ToolNode

from langchain_dawnray._identity import saved_plan
from langchain_dawnray._recovery import _Recovery, execution_ref as execution_ref


@dataclass(eq=False)
class DawnrayToolNode(_Recovery):
    """每次调用都使用原计划中的参数。节点返回时才把整批回执交给图，供后续步骤使用。"""

    tools: Sequence[BaseTool | Callable]

    def __post_init__(self) -> None:
        """拒绝重名工具，并保留处理器抛出的异常。若把异常变成普通回执，后续调用就可能误以为写入成功。"""
        super().__post_init__()
        self._node = ToolNode(self.tools, handle_tool_errors=False, awrap_tool_call=self.awrap_tool_call)
        if len(self._node.tools_by_name) != len(self.tools):
            raise ValueError("duplicate tool names")

    async def __call__(self, state: dict[str, Any], config: RunnableConfig) -> dict[str, list[ToolMessage]]:
        """复用原图的线程和运行上下文，让框架按原来的规则注入状态与工具参数。"""
        results = []
        calls = saved_plan(state).tool_calls
        if any(call["name"] not in self._node.tools_by_name for call in calls):
            raise ValueError("expected registered tools")
        for call in calls:
            output = await self._node.ainvoke([call], config)
            results.extend(output["messages"])
        return {"messages": results}
