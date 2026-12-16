"""用 SQLite 检查点和独立的工具日志，对照原线程恢复与业务键跨线程接手。"""

import asyncio
import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from sqlite3 import connect
from tempfile import TemporaryDirectory

from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.types import Command

from langchain_dawnray import DawnrayToolNode, execution_ref

CRASH = 42


async def worker(folder: Path, restart: bool, business: bool) -> None:
    """工具服务单独提交操作，回查时通过执行标识读取实际记录。"""
    handoff = business and restart
    evidence_available = not handoff
    with closing(connect(folder / "service.db")) as service:
        service.execute("CREATE TABLE IF NOT EXISTS effects(action TEXT, ref TEXT)")

        @tool
        async def review(action: str) -> str:
            """在模拟服务记录一次读取、评论或通知。"""
            with service:
                service.execute("INSERT INTO effects VALUES (?, ?)", (action, execution_ref()))
            print(f"  {action} committed", flush=True)
            if action == "comment" and not restart:
                os._exit(CRASH)
            return action

        async def lookup(request, identity):
            """只在外部服务中存在唯一匹配记录时确认这条评论。"""
            if not evidence_available:
                return None
            rows = service.execute("SELECT rowid FROM effects WHERE action='comment' AND ref=?", (identity,)).fetchall()
            return f"comment #{rows[0][0]}" if len(rows) == 1 else None

        async def authorize(request):
            """按宿主注入的上下文核对目标，避免新线程拿到其他仓库的评论。"""
            if request.runtime.context != "acme/reviews/pr-42":
                raise PermissionError("access denied")

        builder = StateGraph(MessagesState)
        # 本轮评审的三个动作各执行一次。下一轮有意重复时由宿主提供新的轮次键。
        options = {}
        if business:
            options = dict(
                identity_mode="business", scope="acme/reviews/pr-42", authorize=authorize,
                key=lambda request: "round-1/" + request.tool_call["args"]["action"],
            )
        node = DawnrayToolNode([review], journal=folder / "calls.db", reconcile=lookup, **options)
        builder.add_node("tools", node)
        builder.add_edge(START, "tools")
        builder.add_edge("tools", END)
        async with AsyncSqliteSaver.from_conn_string(str(folder / "graph.db")) as saver:
            app = builder.compile(checkpointer=saver)
            config = {"configurable": {"thread_id": "handoff" if handoff else "pr-42"}}
            run = dict(config=config, context="acme/reviews/pr-42", durability="sync")
            prefix = "new-" if handoff else ""
            request = None
            if not restart or handoff:
                request = {"messages": [AIMessage(content="", tool_calls=[
                    {"id": prefix + action, "name": "review", "args": {"action": action}}
                    for action in ("read", "comment", "notify")
                ])]}
            result = await app.ainvoke(request, **run)
            if handoff:
                paused = result["__interrupt__"][0].value
                if (paused["reason"] != "tool_result_unknown" or paused["tool_call_id"] != "new-comment"
                        or service.execute("SELECT count(*) FROM effects").fetchone()[0] != 2):
                    raise RuntimeError("unverified write did not stop the handoff")
                evidence_available = True
                result = await app.ainvoke(Command(resume=True), **run)
            replies = [(m.tool_call_id, m.content) for m in result["messages"][1:]]
            expected = [("read", "read"), ("comment", "comment #2"), ("notify", "notify")]
            if replies != [(prefix + name, text) for name, text in expected]:
                raise RuntimeError(f"Unexpected replies: {replies}")
            print("Recovered replies:", replies)


def demo(mode: str) -> None:
    """比对两次进程退出后的外部服务记录。表内没有去重约束。"""
    with TemporaryDirectory() as directory:
        for phase, code, expected in [
            ("start", CRASH, ["read", "comment"]),
            ("resume", 0, ["read", "comment", "notify"]),
        ]:
            print(mode, phase, flush=True)
            process = subprocess.run([sys.executable, "-B", __file__, directory, phase, mode], timeout=30)
            if process.returncode != code:
                raise RuntimeError(f"Unexpected exit code: {process.returncode}")
            with closing(connect(Path(directory) / "service.db")) as service:
                actual = [r[0] for r in service.execute("SELECT action FROM effects ORDER BY rowid")]
            if actual != expected:
                raise RuntimeError(f"Unexpected provider calls: {actual}")
    print("Verified one read, one comment and one notification.")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        demo("thread")
        demo("business")
    else:
        asyncio.run(worker(Path(sys.argv[1]), sys.argv[2] == "resume", sys.argv[3] == "business"))
