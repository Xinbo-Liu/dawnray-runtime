"""同一条审查摘要先后经由同步、异步和结构化工具入口提交。用同一业务键找回原评论，避免重复发布。"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel, ConfigDict

from dawnray_crew import RecoveryTool
from dawnray_runtime.execution import ToolExecutor


class Summary(BaseModel):
    """模型只能指定摘要，不能修改业务身份。"""

    model_config = ConfigDict(extra="forbid")
    body: str


def demo(path: Path) -> None:
    """首次响应丢失后，从服务查回原编号。再换一个入口调用，仍应复用这份已核实的回执。"""
    comments: list[str] = []

    async def post(reference: str, arguments: dict[str, object]) -> str:
        """模拟已保存评论但丢失回复。"""
        assert arguments == {"body": "128 passed"}
        comments.append(reference)
        raise ConnectionError("response lost")

    async def lookup(reference: str) -> str | None:
        """仅在能确认写入时返回原编号。"""
        return f"comment #{comments.index(reference) + 1}" if reference in comments else None

    def bind() -> RecoveryTool:
        """从应用配置重建工具。保留原业务键，才能跨入口找到同一次操作。"""
        return RecoveryTool(
            name="post_summary", description="Post a PR summary.", args_schema=Summary,
            executor=ToolExecutor(path), scope="tenant-a/reviews", key="pr-42/report-1",
            handler=post, reconcile=lookup,
        )

    values = {"body": "128 passed"}
    try:
        bind().run(**values)
    except ConnectionError:
        pass
    else:
        raise AssertionError("Expected a lost reply")
    original = asyncio.run(bind().arun(**values))
    replay = asyncio.run(bind().to_structured_tool().ainvoke(values))
    assert original == replay == "comment #1" and len(comments) == 1
    print("CrewAI: 1 write, 1 receipt recovered, 1 replay")


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        demo(Path(tmp) / "reviews.db")
