"""智能体读取 PR 的测试结果，再根据工具返回的内容作答。"""

import asyncio

from _review import CheckReader, summary
from _support import call, run_demo, turn

from dawnray_runtime.native_model import MessageRole, ModelRequest, ModelTurn


def respond(request: ModelRequest) -> ModelTurn:
    """第一轮申请读取测试结果，第二轮将工具返回的摘要交给用户。"""
    last = request.messages[-1]
    if last.role is MessageRole.USER:
        return turn(call("read-tests", "pull_request", action="read_check", check="tests"))
    return turn(answer=last.content_text)


async def main() -> None:
    """确认本次回答来自一次成功的只读调用。"""
    result = await run_demo("How many tests passed on this pull request?", respond, CheckReader())
    if result.tool_calls != 1 or result.job(result.root_ref).messages[-1].content_text != summary("tests"):
        raise RuntimeError("Expected the test summary from one read_check call")


if __name__ == "__main__":
    asyncio.run(main())
