"""静态检查日志太长，无法放进一次模型请求。让智能体根据索引只读回末尾的检查摘要。"""

import asyncio
import json

from _review import FILE_COUNT, summary
from _support import call, run_demo, turn

from dawnray_runtime.local import LocalTools
from dawnray_runtime.native_model import MessageRole, ModelRequest, ModelTurn, ToolCall
from dawnray_runtime.state import RuntimeJob, RuntimeLimits, ToolResult
from dawnray_runtime.tool_catalog import ToolOperation, define_tool

LOG = define_tool(
    tool_ref="read_log",
    description="Read the lint log for this pull request.",
    operations=(ToolOperation("execute", recovery="safe_retry"),),
    parameters={"type": "object", "properties": {}, "additionalProperties": False},
)


class LintLogs(LocalTools):
    """在内存中生成一份超过请求上限的日志，让引擎实际触发折叠。"""

    async def execute(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """先返回完整日志。保留原文后，即使模型只看到索引，仍可按页读取。"""
        lines = (f"Checked module_{i}.py\n" for i in range(FILE_COUNT))
        return ToolResult("".join(lines) + summary("lint"))


def respond(request: ModelRequest) -> ModelTurn:
    """从索引中取出消息位置和原文字符数，计算最后一页从哪个字符开始。"""
    latest = request.messages[-1]
    if latest.role is MessageRole.USER:
        return turn(call("lint-log", "read_log"))
    receipt = json.loads(latest.content_text)
    if latest.tool_ref == "read_log":
        index = receipt["stored_message"]
        length = receipt["original_characters"]
        print(f"Input budget: {request.max_input_bytes} bytes | Folded message {index}: {length} characters")
        return turn(call("tail", "agent.read_context", message_index=index, start=max(0, length - 128), limit=128))
    last_line = receipt["text"].splitlines()[-1]
    if last_line != summary("lint"):
        raise RuntimeError("The final page did not contain the lint summary")
    return turn(answer=last_line)


if __name__ == "__main__":
    budget = RuntimeLimits(input_bytes=16_384)
    asyncio.run(run_demo("Read the last line of the lint log.", respond, LintLogs(LOG), budget))
