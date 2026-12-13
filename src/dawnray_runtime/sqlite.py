"""单机文件日志。每个根任务保留最新快照和按提交版本排列的事件。"""

import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from time import monotonic

from dawnray_runtime.errors import RuntimeExecutionInterrupted
from dawnray_runtime.execution_budget import execution_window
from dawnray_runtime.snapshot import dumps_snapshot, loads_snapshot
from dawnray_runtime.state import RuntimeEvent, RuntimeSnapshot

_LOCK_TIMEOUT = 5.0


class SQLiteJournal:
    """一个实例跟踪一次运行的根任务与已提交版本。接管前须由宿主停止原执行者。"""

    def __init__(self, path: str | Path) -> None:
        """固定本地数据库路径。每次操作独立打开连接，不支持临时或内存数据库。"""
        if str(path) in {"", ":memory:"}:
            raise ValueError("journal_file_required")
        self._path = Path(path).absolute()
        self._root: str | None = None
        self._version: int | None = 0
        self._latest: RuntimeSnapshot | None = None

    @contextmanager
    def _connection(self, *, timeout: float = _LOCK_TIMEOUT) -> Iterator[sqlite3.Connection]:
        """先创建共享表，再启用事务。离开上下文时提交或回滚并关闭连接。"""
        with closing(sqlite3.connect(self._path, timeout=timeout, autocommit=True)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS dawnray_snapshots (
                root_ref TEXT PRIMARY KEY, version INTEGER NOT NULL, snapshot TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS dawnray_events (
                root_ref TEXT NOT NULL, version INTEGER NOT NULL, kind TEXT NOT NULL,
                job_ref TEXT NOT NULL, call_ref TEXT, payload_json TEXT NOT NULL,
                PRIMARY KEY (root_ref, version))""")
            db.autocommit = False
            with db:
                yield db

    async def load(self, root_ref: str) -> RuntimeSnapshot | None:
        """仅在接管时读取一次。损坏的快照不能当作新任务重新执行。"""
        if self._root is not None or not isinstance(root_ref, str) or not root_ref.strip():
            raise RuntimeExecutionInterrupted("journal_root_invalid")
        self._root = root_ref
        self._version = None
        try:
            async with execution_window():
                version, snapshot = await self._load_when_available(root_ref)
        except (sqlite3.Error, ValueError, TypeError) as error:
            raise RuntimeExecutionInterrupted("journal_read_failed") from error
        self._version = version
        self._latest = snapshot
        return snapshot

    async def _load_when_available(self, root_ref: str) -> tuple[int, RuntimeSnapshot | None]:
        """读锁等待放在协程内。取消等待时，工作线程不会继续持有连接等锁。"""
        deadline = monotonic() + _LOCK_TIMEOUT
        delay = 0.005
        while True:
            reading = asyncio.create_task(asyncio.to_thread(self._read, root_ref))
            try:
                await asyncio.wait((reading,))
                return reading.result()
            except asyncio.CancelledError:
                # 取消协程无法终止线程。等本次非阻塞查询关闭连接，丢弃迟到的版本和错误。
                await asyncio.gather(reading, return_exceptions=True)
                raise
            except sqlite3.OperationalError as error:
                remaining = deadline - monotonic()
                if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY or remaining <= 0:
                    raise
                await asyncio.sleep(min(remaining, delay))
                delay = min(delay * 2, 0.1)

    def _read(self, root_ref: str) -> tuple[int, RuntimeSnapshot | None]:
        """核对索引与快照的根标识，避免串用其他任务的执行结果。"""
        with self._connection(timeout=0) as db:
            row = db.execute("SELECT version, snapshot FROM dawnray_snapshots WHERE root_ref=?",
                             (root_ref,)).fetchone()
        if row is None:
            return 0, None
        version, data = row
        snapshot = loads_snapshot(data)
        if snapshot.root_ref != root_ref or type(version) is not int or version < 1:
            raise ValueError("journal_snapshot_invalid")
        return version, snapshot

    async def save(self, snapshot: RuntimeSnapshot, event: RuntimeEvent, *,
                   expected: RuntimeSnapshot | None = None) -> None:
        """提交后才推进本地版本。并发、取消或失败时禁止从未确认的版本继续写入。"""
        if (self._root is not None and self._root != snapshot.root_ref
                or not any(job.job_ref == event.job_ref for job in snapshot.jobs)):
            raise RuntimeExecutionInterrupted("journal_root_invalid")
        version = self._version
        if version is None:
            raise RuntimeExecutionInterrupted("journal_version_unavailable")
        if version and self._latest != expected:
            raise RuntimeExecutionInterrupted("journal_stale_writer")
        self._root = snapshot.root_ref
        self._version = None
        try:
            await asyncio.to_thread(self._write, version, snapshot, event)
        except (sqlite3.Error, ValueError, TypeError) as error:
            raise RuntimeExecutionInterrupted("journal_commit_unknown") from error
        self._version = version + 1
        self._latest = snapshot

    def _write(self, version: int, snapshot: RuntimeSnapshot, event: RuntimeEvent) -> None:
        """初次写入拒绝覆盖，后续写入按原版本比较并交换，事件和快照共用事务。"""
        root, data = snapshot.root_ref, dumps_snapshot(snapshot)
        with self._connection() as db:
            if version == 0:
                changed = db.execute(
                    "INSERT INTO dawnray_snapshots(root_ref, version, snapshot) VALUES (?, 1, ?) "
                    "ON CONFLICT(root_ref) DO NOTHING", (root, data))
            else:
                changed = db.execute(
                    "UPDATE dawnray_snapshots SET version=version+1, snapshot=? WHERE root_ref=? AND version=?",
                    (data, root, version))
            if changed.rowcount != 1:
                raise RuntimeExecutionInterrupted("journal_stale_writer")
            db.execute(
                "INSERT INTO dawnray_events(root_ref, version, kind, job_ref, call_ref, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (root, version + 1, event.kind, event.job_ref, event.call_ref, event.payload_json))
