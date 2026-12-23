"""评论已经发布，回复却在途中丢失。比较默认暂停和允许重试时，服务实际保存了几条评论。"""

import asyncio
import json
import sqlite3
from contextlib import closing

from _review import review_tool, summary
from _support import call, snapshot, turn

from dawnray_runtime import JobStatus, RuntimeEngine, RuntimeSnapshot
from dawnray_runtime.local import (
    AllowAllAccess,
    LocalTools,
    MemoryJournal,
    ScriptedModel,
)
from dawnray_runtime.native_model import MessageRole, ModelRequest, ModelTurn, ToolCall
from dawnray_runtime.snapshot import dumps_snapshot, loads_snapshot
from dawnray_runtime.state import RuntimeJob, ToolResult
from dawnray_runtime.tool_catalog import ToolRecovery


def plan(request: ModelRequest) -> ModelTurn:
    """请求在本地 PR 中发布测试摘要，收到确认后返回评论编号。"""
    last = request.messages[-1]
    if last.role is MessageRole.TOOL:
        return turn(answer=last.content_text)
    return turn(call("share-tests", "pull_request", action="post_summary", check="tests"))


class Comments(LocalTools):
    """用执行标识识别重试。即使再次收到请求，模拟服务也只返回第一次分配的评论编号。"""

    def __init__(self, db: sqlite3.Connection, policy: ToolRecovery) -> None:
        """重启时重建工具，但沿用原服务的数据，避免把清空评论误认为去重成功。"""
        super().__init__(review_tool(post_policy=policy).for_operations("post_summary"))
        self.db = db

    async def execute(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """服务凭不变的 reference 找回原评论，日志凭每次不同的 attempt_ref 区分各次尝试。"""
        record = job.record_for(call)
        body = summary(json.loads(call.arguments_json)["check"])
        with self.db:
            self.db.execute(
                "INSERT INTO comments(ref, body) VALUES (?, ?) ON CONFLICT(ref) DO NOTHING",
                (record.reference, body),
            )
            comment_id, = self.db.execute("SELECT id FROM comments WHERE ref = ?", (record.reference,)).fetchone()
        if record.attempts == 1:
            # 此时写入已提交，但调用方尚未收到评论编号。
            raise ConnectionError("Reply lost after saving the comment")
        return ToolResult(f"Comment #{comment_id}")


async def demo(policy: ToolRecovery) -> None:
    """从最新快照恢复，再对照任务状态、调用次数和服务中的评论数，确认重试有没有重复写入。"""
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE comments(id INTEGER PRIMARY KEY, ref TEXT NOT NULL UNIQUE, body TEXT NOT NULL)")
        journal = MemoryJournal()

        async def run(state: RuntimeSnapshot) -> RuntimeSnapshot:
            """使用本轮策略和同一个评论服务执行或恢复任务。"""
            return await RuntimeEngine(
                state, model=ScriptedModel(plan), tools=Comments(db, policy),
                journal=journal, authorization=AllowAllAccess(),
            ).run()

        try:
            await run(snapshot("Post the test summary as a PR comment."))
        except ConnectionError:
            if journal.latest is None:
                raise
        else:
            raise RuntimeError("Expected the first reply to be lost")

        # 先独立读取服务记录，确认中断发生在写入之后，再让引擎恢复。
        saved = db.execute("SELECT id, ref, body FROM comments").fetchall()
        original = journal.latest.job(journal.latest.root_ref).calls[0]
        if len(saved) != 1 or saved[0][1:] != (original.reference, summary("tests")) or original.result is not None:
            raise RuntimeError("Expected a saved comment and an unconfirmed tool call")
        result = await run(loads_snapshot(dumps_snapshot(journal.latest)))
        root = result.job(result.root_ref)
        if db.execute("SELECT id, ref, body FROM comments").fetchall() != saved:
            raise RuntimeError("Recovery duplicated or changed the original comment")

        expected: tuple[JobStatus, int, str | None]
        if policy == "safe_retry":
            expected = (JobStatus.COMPLETED, 2, None)
            if root.messages[-1].content_text != f"Comment #{saved[0][0]}":
                raise RuntimeError("Retry did not return the saved comment ID")
        else:
            expected = (JobStatus.BLOCKED, 1, "tool_result_unknown")
        actual = (root.status, result.tool_calls, root.reason)
        if actual != expected:
            raise RuntimeError(f"{policy} expected {expected}, got {actual}")
        print(f"{policy}: {root.status}, attempts={result.tool_calls}, comments={len(saved)} ({saved[0][2]})")


if __name__ == "__main__":
    asyncio.run(demo("block_unknown"))
    asyncio.run(demo("safe_retry"))
