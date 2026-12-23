"""服务保存评论后立即退出工作进程。在允许重复写入的同一个模拟服务上，对照三种恢复方式。"""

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
    """直接统计服务里的评论和通知。运行时的调用次数无法说明服务实际写入了几次。"""
    comments, notifications = db.execute(
        "SELECT (SELECT count(*) FROM comments), (SELECT count(*) FROM notifications)").fetchone()
    return comments, notifications


async def review(db: sqlite3.Connection, journal: Path, mode: str, crash: bool) -> None:
    """先发布摘要，再通知审查人。服务支持按标识查询，但不会自动拦截重复写入。"""
    body = summary("tests")

    async def post(ref: str) -> str:
        """等服务端提交事务后再中断，确保丢失的只是客户端应当收到的回复。"""
        with db:
            comment = db.execute("INSERT INTO comments(ref, body) VALUES (?, ?)", (ref, body)).lastrowid
        if crash:
            print(f"  Comment #{comment} committed. Worker exits before reply.", flush=True)
            os._exit(CRASH)
        return str(comment)

    async def lookup(ref: str) -> str | None:
        """只有一条评论与标识匹配且正文相同时才返回编号。查不到或有多条匹配时都需要继续核实。"""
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
    """两个进程分别重新连接同一服务数据库。Dawnray 用另一个文件保存进度，避免混用两边的记录。"""
    with closing(sqlite3.connect(directory / "service.db")) as db:
        asyncio.run(review(db, directory / "journal.db", mode, crash))


def compare(mode: str, expected_comments: int) -> None:
    """三种方式都可能只通知一次。还要核对中断前后的评论总数和通知中的编号，才能看出重复写入。"""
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
