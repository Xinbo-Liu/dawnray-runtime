"""服务已经提交事务，客户端却还没收到编号。让手工恢复和 Dawnray 面对同一次中断，用允许重复写入的服务比较结果。"""

import asyncio
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from dawnray_runtime.execution import NotApplied, ToolExecutor, ToolOutcomeUnknown
from dawnray_runtime.identity import OperationTarget
from dawnray_runtime.inspection import inspect_expired

TICKET = ("create", "comment", "notify")
TASK = ("submit", "deliver")
EXIT_AFTER_COMMIT = 42


class Service:
    """分别统计请求次数和实际写入次数。服务受理任务与生成最终结果分属两个事务。"""

    def __init__(self, db):
        self.db = db
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS requests(action, parent, ref, applied)")
            db.execute("CREATE TABLE IF NOT EXISTS results(task, result)")
        self.visibility = "visible"
        self.queries = []

    def effects(self):
        return self.db.execute("SELECT action, parent, applied FROM requests ORDER BY rowid").fetchall()

    def send(self, action, parent, ref, *, applied=True):
        with self.db:
            number = self.db.execute("INSERT INTO requests VALUES (?, ?, ?, ?)",
                                     (action, parent, ref, applied)).lastrowid
        return str(number)

    def lookup(self, action, parent, ref):
        if self.visibility == "denied":
            raise PermissionError("access revoked")
        self.queries.append(ref)
        rows = self.db.execute("SELECT rowid, action, parent, applied FROM requests WHERE ref=?", (ref,)).fetchall()
        if not rows or self.visibility == "delayed":
            return None
        if self.visibility == "ambiguous":
            rows += rows
        if self.visibility == "mismatch":
            parent = "other"
        if any((name, target) != (action, parent) for _, name, target, _ in rows):
            return None
        ids = [str(number) for number, _, _, applied in rows if applied]
        if not ids:
            # 服务确认此前请求均已最终拒绝，不能再生效。
            return NotApplied()
        return ids[0] if len(ids) == 1 else None

    def finish(self, task):
        with self.db:
            self.db.execute("INSERT INTO results VALUES (?, ?)", (task, "report-" + task))

    def result(self, task):
        row = self.db.execute("SELECT result FROM results WHERE task=?", (task,)).fetchone()
        return row[0] if row else None


async def manual(path, action, parent, send, lookup):
    """手工恢复也要先保存要做的操作、原参数和执行标识。结果不明确时，同样要暂停后续步骤。"""
    with closing(sqlite3.connect(path)) as db:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS intent(action PRIMARY KEY, parent, ref, receipt)")
            row = db.execute("SELECT parent, ref, receipt FROM intent WHERE action=?", (action,)).fetchone()
            if row is None:
                ref = uuid4().hex
                db.execute("INSERT INTO intent VALUES (?, ?, ?, NULL)", (action, parent, ref))
        if row is not None:
            previous, ref, receipt = row
            if previous != parent:
                raise ValueError("intent conflict")
            if receipt is not None:
                return receipt
            evidence = await lookup(ref)
            if evidence is None:
                return None
            receipt = await send(ref) if isinstance(evidence, NotApplied) else evidence
        else:
            receipt = await send(ref)
        with db:
            db.execute("UPDATE intent SET receipt=? WHERE action=?", (receipt, action))
        return receipt


async def protected(path, action, parent, send, lookup):
    """为相互依赖的每一步分别保存回执。执行器据此识别已完成的操作、尚未确认的调用和参数冲突。"""
    try:
        return await ToolExecutor(path).execute(scope="trial", key=action, tool=action, arguments={"parent": parent},
                                                invoke=send, reconcile=lookup)
    except ToolOutcomeUnknown:
        return None


async def workflow(service, path, execute, steps, *, crash=None, reject=False):
    """必须把实际取得的结果交给原接收方。结果未经确认时，后续步骤仍需等待。"""
    parent = "tenant/recipient"
    for action in steps:
        if action == "deliver":
            result = service.result(parent)
            if result is None:
                return None
            parent = "tenant/recipient/" + result

        async def send(ref):
            receipt = service.send(action, parent, ref, applied=not reject)
            if action == "submit" and crash == "deliver":
                service.finish(receipt)
            if action == crash:
                os._exit(EXIT_AFTER_COMMIT)
            if reject:
                raise TimeoutError("lost rejection")
            return receipt

        async def lookup(ref):
            return service.lookup(action, parent, ref)

        parent = await execute(path, action, parent, send, lookup)
        if parent is None:
            return None
    return parent


async def worker(folder, mode, action):
    """在每个会产生外部写入的步骤中断进程，保留服务和日志当时各自保存的内容。"""
    with closing(sqlite3.connect(folder / "service.db")) as db:
        service = Service(db)
        await workflow(service, folder / "client.db", protected if mode == "protected" else manual,
                       TICKET if action in TICKET else TASK, crash=action)
    raise AssertionError("worker did not reach the requested crash point")


class WorkflowTests(unittest.TestCase):
    def test_each_external_commit_can_lose_its_reply(self):
        """按服务的独立记录比较两种恢复方式，也要覆盖通知发出或结果交付后丢失回执的情况。"""
        for execute in (manual, protected):
            for action in (*TICKET, *TASK):
                with self.subTest(mode=execute.__name__, action=action), TemporaryDirectory() as tmp:
                    folder = Path(tmp)
                    flags = ["-I"] if sys.flags.isolated else []
                    child = subprocess.run([sys.executable, *flags, "-B", __file__, "--worker", tmp,
                                            execute.__name__, action], timeout=15)
                    self.assertEqual(child.returncode, EXIT_AFTER_COMMIT)
                    with closing(sqlite3.connect(folder / "service.db")) as db:
                        asyncio.run(self.recover(Service(db), folder / "client.db", execute, action))

    async def recover(self, service, path, execute, action):
        """先检查结果不明或已到期时能否保持暂停，再沿用仍在有效期内的原操作继续执行。"""
        steps = TICKET if action in TICKET else TASK
        initial = service.effects()
        self.assertEqual(tuple(name for name, _, _ in initial), steps[:steps.index(action) + 1])
        ref, = service.db.execute("SELECT ref FROM requests WHERE action=?", (action,)).fetchone()
        for visibility in ("delayed", "ambiguous", "mismatch"):
            service.visibility = visibility
            self.assertIsNone(await workflow(service, path, execute, steps))
            self.assertEqual(service.effects(), initial)
        service.visibility = "denied"
        with self.assertRaises(PermissionError):
            await workflow(service, path, execute, steps)
        self.assertEqual(service.effects(), initial)
        self.assertEqual(service.queries, [ref] * 3)
        service.visibility = "visible"
        parent = initial[-1][1]
        if execute is protected:
            target = OperationTarget(scope="trial", key=action, tool=action, arguments={"parent": parent})

            async def authorize():
                if target.scope != "trial":
                    raise PermissionError

            async def lookup(identity):
                return service.lookup(action, parent, identity)

            before = path.read_bytes()
            with patch("dawnray_runtime.inspection.time", return_value=10**12):
                observed = await inspect_expired(path, target=target, lookup=lookup,
                                                 authorize=authorize, timeout_seconds=3)
            self.assertEqual((observed.execution_ref, observed.external_id), (ref, str(len(initial))))
            self.assertEqual(path.read_bytes(), before)
        else:
            self.assertEqual(service.lookup(action, parent, ref), str(len(initial)))
        self.assertEqual(service.effects(), initial)
        if action == "submit":
            # 找回受理编号尚不能交付。只有服务明确完成后才可读取原任务的结果。
            self.assertIsNone(await workflow(service, path, execute, steps))
            self.assertEqual(service.effects(), initial)
            service.finish("1")
        for _ in range(2):
            self.assertEqual(await workflow(service, path, execute, steps), str(len(steps)))
        expected = ([("create", "tenant/recipient", 1), ("comment", "1", 1), ("notify", "2", 1)]
                    if steps == TICKET else
                    [("submit", "tenant/recipient", 1), ("deliver", "tenant/recipient/report-1", 1)])
        self.assertEqual(service.effects(), expected)

    def test_definitive_absence_allows_a_single_new_submission(self):
        for execute in (manual, protected):
            with self.subTest(mode=execute.__name__), TemporaryDirectory() as tmp:
                path = Path(tmp) / "client.db"
                with closing(sqlite3.connect(Path(tmp) / "service.db")) as db:
                    service = Service(db)
                    with self.assertRaises(TimeoutError):
                        asyncio.run(workflow(service, path, execute, TASK, reject=True))
                    for _ in range(2):
                        self.assertIsNone(asyncio.run(workflow(service, path, execute, TASK)))
                    self.assertEqual(service.effects(), [("submit", "tenant/recipient", 0),
                                                         ("submit", "tenant/recipient", 1)])
                    self.assertEqual(db.execute("SELECT count(DISTINCT ref) FROM requests").fetchone()[0], 1)


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--worker":
        asyncio.run(worker(Path(sys.argv[2]), sys.argv[3], sys.argv[4]))
    else:
        unittest.main()
