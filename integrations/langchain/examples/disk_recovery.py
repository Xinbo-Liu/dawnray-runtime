"""在两个独立进程中运行同一张图。另装 langgraph-checkpoint-sqlite>=3.2,<4。"""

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

from langchain_dawnray import DawnrayToolNode, execution_ref

CRASH = 42


async def worker(folder: Path, restart: bool) -> None:
    """工具服务单独提交操作，回查时通过执行标识读取实际记录。"""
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
            rows = service.execute("SELECT rowid FROM effects WHERE action='comment' AND ref=?", (identity,)).fetchall()
            return f"comment #{rows[0][0]}" if len(rows) == 1 else None

        builder = StateGraph(MessagesState)
        node = DawnrayToolNode([review], journal=folder / "calls.db", reconcile=lookup)
        builder.add_node("tools", node)
        builder.add_edge(START, "tools")
        builder.add_edge("tools", END)
        async with AsyncSqliteSaver.from_conn_string(str(folder / "graph.db")) as saver:
            app = builder.compile(checkpointer=saver)
            config = {"configurable": {"thread_id": "pr-42"}}
            request = None
            if not restart:
                request = {"messages": [AIMessage(content="", tool_calls=[
                    {"id": action, "name": "review", "args": {"action": action}}
                    for action in ("read", "comment", "notify")
                ])]}
            result = await app.ainvoke(request, config, durability="sync")
            replies = [(m.tool_call_id, m.content) for m in result["messages"][1:]]
            if replies != [("read", "read"), ("comment", "comment #2"), ("notify", "notify")]:
                raise RuntimeError(f"Unexpected replies: {replies}")
            print("Recovered replies:", replies)


def demo() -> None:
    """比对两次进程退出后的外部服务记录。表内没有去重约束。"""
    with TemporaryDirectory() as directory:
        for phase, code, expected in [
            ("start", CRASH, ["read", "comment"]),
            ("resume", 0, ["read", "comment", "notify"]),
        ]:
            print(phase, flush=True)
            process = subprocess.run([sys.executable, __file__, directory, phase], timeout=30)
            if process.returncode != code:
                raise RuntimeError(f"Unexpected exit code: {process.returncode}")
            with closing(connect(Path(directory) / "service.db")) as service:
                actual = [r[0] for r in service.execute("SELECT action FROM effects ORDER BY rowid")]
            if actual != expected:
                raise RuntimeError(f"Unexpected provider calls: {actual}")
    print("Verified one read, one comment and one notification.")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        demo()
    else:
        asyncio.run(worker(Path(sys.argv[1]), sys.argv[2] == "resume"))
