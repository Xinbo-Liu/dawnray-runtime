"""逐个调用原生 ToolNode，未确认的前置动作会暂停后续派发。"""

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
    """用于 MessagesState 的异步工具节点。当前调用未确认时，后续调用不会派发。"""

    tools: Sequence[BaseTool | Callable]

    def __post_init__(self) -> None:
        """拒绝重复工具名，让处理器异常直接传给调用方，防止后续调用误用错误回执。"""
        super().__post_init__()
        self._node = ToolNode(self.tools, handle_tool_errors=False, awrap_tool_call=self.awrap_tool_call)
        if len(self._node.tools_by_name) != len(self.tools):
            raise ValueError("duplicate tool names")

    async def __call__(self, state: dict[str, Any], config: RunnableConfig) -> dict[str, list[ToolMessage]]:
        """沿用原图的线程、状态、上下文和工具参数注入。"""
        results = []
        calls = saved_plan(state).tool_calls
        if any(call["name"] not in self._node.tools_by_name for call in calls):
            raise ValueError("expected registered tools")
        for call in calls:
            output = await self._node.ainvoke([call], config)
            results.extend(output["messages"])
        return {"messages": results}
