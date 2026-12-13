"""评论提交后立即终止进程。用同一个不去重的模拟服务对比三种恢复方式。"""

import asyncio
import os
import sqlite3
from contextlib import closing
from functools import partial
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory

from _review import summary

from dawnray_runtime.execution import ToolExecutor, ToolOutcomeUnknown

CRASH = 42
KEY = "review-42:tests"


def counts(db: sqlite3.Connection) -> tuple[int, int]:
    """独立统计服务收到的评论和通知，不使用运行时记录推测外部结果。"""
    comments, notifications = db.execute(
        "SELECT (SELECT count(*) FROM comments), (SELECT count(*) FROM notifications)").fetchone()
    return comments, notifications


async def review(db: sqlite3.Connection, journal: Path, mode: str, crash: bool) -> None:
    """按相同顺序发布摘要、通知审查人。服务支持回查标识，但允许重复写入。"""
    body = summary("tests")

    async def post(ref: str) -> str:
        """先完成服务端事务，再模拟客户端丢失回复。"""
        with db:
            comment = db.execute("INSERT INTO comments(ref, body) VALUES (?, ?)", (ref, body)).lastrowid
        if crash:
            print(f"  Comment #{comment} committed. Worker exits before reply.", flush=True)
            os._exit(CRASH)
        return str(comment)

    async def lookup(ref: str) -> str | None:
        """只采信唯一且内容匹配的评论，未找到或有歧义时保持未知。"""
        matches = db.execute("SELECT id, body FROM comments WHERE ref=?", (ref,)).fetchall()
        if len(matches) != 1 or matches[0][1] != body:
            return None
        print(f"  Found comment #{matches[0][0]} by reference.")
        return str(matches[0][0])

    receipt: str | None
    if mode == "Dawnray":
        execute = partial(ToolExecutor(journal).execute, scope="demo", key=KEY,
                          tool="post_summary", arguments={"body": body}, invoke=post)
        try:
            receipt = await execute()
        except ToolOutcomeUnknown:
            comments, sent = counts(db)
            print(f"  Outcome unknown. comments={comments}  notifications={sent}")
            if (comments, sent) != (1, 0):
                raise RuntimeError("The write repeated or the notification ran too soon")
            receipt = await execute(reconcile=lookup)
    elif mode == "Manual lookup":
        intent = journal.with_suffix(".txt")
        if intent.exists():
            receipt = await lookup(intent.read_text(encoding="utf-8"))
            if receipt is None:
                raise RuntimeError("Cannot verify the original comment")
        else:
            intent.write_text(KEY, encoding="utf-8")
            receipt = await post(KEY)
    else:
        receipt = await post(KEY)

    with db:
        db.execute("INSERT INTO notifications VALUES (?)", (int(receipt),))


def worker(directory: Path, mode: str, crash: bool) -> None:
    """每次启动重新打开服务数据库，Dawnray 日志使用独立文件。"""
    with closing(sqlite3.connect(directory / "service.db")) as db:
        asyncio.run(review(db, directory / "journal.db", mode, crash))


def compare(mode: str, expected_comments: int) -> None:
    """核对中断时的实际写入数、重启后的评论数和通知所引用的评论。"""
    print(f"\n[{mode}]", flush=True)
    with TemporaryDirectory() as temp:
        directory = Path(temp)
        with closing(sqlite3.connect(directory / "service.db")) as db:
            db.execute("CREATE TABLE comments(id INTEGER PRIMARY KEY, ref TEXT, body TEXT)")
            db.execute("CREATE TABLE notifications(comment_id INTEGER)")
            for crash in (True, False):
                process = get_context("spawn").Process(target=worker, args=(directory, mode, crash))
                process.start()
                process.join(15)
                if process.is_alive():
                    process.terminate()
                    process.join()
                    raise TimeoutError("Review did not finish")
                if process.exitcode != (CRASH if crash else 0):
                    raise RuntimeError(f"Unexpected exit code {process.exitcode}")
                if crash:
                    if counts(db) != (1, 0):
                        raise RuntimeError("Expected a committed comment and no notification")
                    print("  Restarting worker...", flush=True)
            comments, sent = counts(db)
            receipt, = db.execute("SELECT comment_id FROM notifications").fetchone()
            if (comments, sent, receipt) != (expected_comments, 1, expected_comments):
                raise RuntimeError("Unexpected service records")
            print(f"  comments={comments}  notifications={sent}  notified about #{receipt}")


if __name__ == "__main__":
    compare("Blind retry", 2)
    compare("Manual lookup", 1)
    compare("Dawnray", 1)
