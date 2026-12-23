"""让模型先读 PR 的测试结果再作答，观察工具回执怎样把两轮对话连接起来。"""

import asyncio

from _review import CheckReader, summary
from _support import call, run_demo, turn

from dawnray_runtime.native_model import MessageRole, ModelRequest, ModelTurn


def respond(request: ModelRequest) -> ModelTurn:
    """第一轮请求读取测试结果，第二轮从工具回执中取出摘要作为回答。"""
    last = request.messages[-1]
    if last.role is MessageRole.USER:
        return turn(call("read-tests", "pull_request", action="read_check", check="tests"))
    return turn(answer=last.content_text)


async def main() -> None:
    """核对回答和调用次数，确认模型只读了一次测试结果。"""
    result = await run_demo("How many tests passed on this pull request?", respond, CheckReader())
    if result.tool_calls != 1 or result.job(result.root_ref).messages[-1].content_text != summary("tests"):
        raise RuntimeError("Expected the test summary from one read_check call")


if __name__ == "__main__":
    asyncio.run(main())
