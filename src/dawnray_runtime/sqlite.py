"""将根任务的快照、事件和摘要保存在同一个 SQLite 事务中。恢复时既检查内容是否完整，也检查进度是否仍是最新。"""

import asyncio
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from contextvars import copy_context
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import NamedTuple

from dawnray_runtime.errors import RuntimeExecutionInterrupted
from dawnray_runtime.execution_budget import _wait_for_cleanup, execution_window, remaining_execution_seconds
from dawnray_runtime.snapshot import UnsupportedSnapshotVersion, dumps_snapshot, loads_snapshot
from dawnray_runtime.state import RuntimeEvent, RuntimeSnapshot
from dawnray_runtime.strict_json import dumps_canonical_json

_LOCK_TIMEOUT = 5.0


class _Commit(NamedTuple):
    """用序号和摘要把最新事件与对应的快照关联起来。归档更早的事件不会影响这次校验。"""

    version: int
    event: RuntimeEvent
    digest: bytes


class _Revision(NamedTuple):
    """记住本实例最后确认的进度。续写时比对快照原文，即使只变了排版也不能覆盖。"""

    snapshot: RuntimeSnapshot | None
    raw: str | None
    commit: _Commit | None


_EMPTY = _Revision(None, None, None)


def _commit_digest(version: int, event: RuntimeEvent, canonical_snapshot: str) -> bytes:
    """用提交序号、完整事件和包含根标识的规范化快照计算摘要。摘要能发现损坏，文件访问权限仍须单独控制。"""
    digest = sha256(dumps_canonical_json((version, asdict(event))).encode())
    digest.update(canonical_snapshot.encode())
    return digest.digest()


def _latest_commit(db: sqlite3.Connection, root_ref: str) -> _Commit | None:
    """读写双方都在各自的事务内按根任务取得最新事件。"""
    row = db.execute(
        "SELECT version, kind, job_ref, call_ref, payload_json, commit_digest FROM dawnray_events "
        "WHERE root_ref=? ORDER BY version DESC LIMIT 1", (root_ref,)).fetchone()
    if row is None:
        return None
    version, kind, job, call, payload, digest = row
    return _Commit(version, RuntimeEvent(kind, job, call, payload), digest)


async def _read_when_available[T](read: Callable[[], T]) -> T:
    """仅在数据库暂时忙碌时重试。即使调用方取消了读取，也要等当前查询释放连接。"""
    loop = asyncio.get_running_loop()
    deadline = monotonic() + _LOCK_TIMEOUT
    delay = 0.005
    while True:
        # 锁等待期间入口可能收到取消。复查后立即把读取和当前上下文交给线程池。
        remaining_execution_seconds(_LOCK_TIMEOUT)
        reading = loop.run_in_executor(None, copy_context().run, read)
        try:
            await asyncio.wait((reading,))
            return reading.result()
        except asyncio.CancelledError:
            # 取消协程不会终止后台线程。先等查询关闭连接，迟到的版本和异常都不再交给调用方。
            await _wait_for_cleanup((reading,), None)
            raise
        except sqlite3.OperationalError as error:
            remaining = deadline - monotonic()
            # 低字节是 SQLite 主结果码。只比较这一部分，才能识别 WAL 恢复等原因造成的暂时忙碌。
            code = getattr(error, "sqlite_errorcode", None)
            if code is None or (code & 0xFF) != sqlite3.SQLITE_BUSY or remaining <= 0:
                raise
            await asyncio.sleep(min(remaining, delay))
            delay = min(delay * 2, 0.1)


async def _load[T](read: Callable[[], T]) -> T:
    """恢复任务和只读查询按同一规则报告存储错误，各自的调用方负责限制等待时间。"""
    try:
        return await _read_when_available(read)
    except UnsupportedSnapshotVersion as error:
        raise RuntimeExecutionInterrupted("journal_snapshot_unsupported") from error
    except (sqlite3.Error, ValueError, TypeError) as error:
        raise RuntimeExecutionInterrupted("journal_read_failed") from error


def _read_revision(db: sqlite3.Connection, root_ref: str) -> _Revision:
    """在同一事务中读取快照和最新事件。只有两者都不存在，才能把它当成新任务。"""
    row = db.execute("SELECT version, snapshot FROM dawnray_snapshots WHERE root_ref=?",
                     (root_ref,)).fetchone()
    if row is None:
        if _latest_commit(db, root_ref) is not None:
            raise ValueError("journal_snapshot_missing")
        return _EMPTY
    version, data = row
    # 先识别快照格式。即使旧日志没有摘要列，也能准确报告版本不受支持。
    snapshot = loads_snapshot(data)
    commit = _latest_commit(db, root_ref)
    if (snapshot.root_ref != root_ref or type(version) is not int or version < 1
            or commit is None or commit.version != version
            or commit.digest != _commit_digest(version, commit.event, dumps_snapshot(snapshot))):
        raise ValueError("journal_snapshot_invalid")
    return _Revision(snapshot, data, commit)


class HistoryRow(NamedTuple):
    """按根任务的提交序号扫描。同一棵树中其他任务的事件也会占用本页的扫描范围。"""

    version: int
    event: RuntimeEvent | None


async def _read_only(path: Path, root_ref: str, job_ref: str, *, kinds: tuple[str, ...] = (), after: int = 0,
                     through: int | None = None, limit: int = 0) -> tuple[_Revision, tuple[HistoryRow, ...]]:
    """以只读方式打开已有文件，在同一事务里查询当前进度和一页历史。查询结果不能用来续写。"""
    uri = path.as_uri() + "?mode=ro"

    def read() -> tuple[_Revision, tuple[HistoryRow, ...]]:
        """先关闭数据库连接，避免查询外部服务期间一直持有 SQLite 读锁。"""
        with closing(sqlite3.connect(uri, uri=True, timeout=0, autocommit=False)) as db:
            revision = _read_revision(db, root_ref)
            if not kinds or revision.commit is None or revision.snapshot is None:
                return revision, ()
            # 同一根任务下可能有多个子任务。每行都要核对归属，只解析目标任务的工具事件内容。
            jobs = {job.job_ref for job in revision.snapshot.jobs}
            placeholders = ",".join("?" for _ in kinds)
            rows = db.execute(
                "SELECT version, kind, job_ref, CASE WHEN job_ref=? THEN call_ref END, "
                f"CASE WHEN job_ref=? AND kind IN ({placeholders}) THEN payload_json END "
                "FROM dawnray_events WHERE root_ref=? AND version>? AND version<=? ORDER BY version LIMIT ?",
                (job_ref, job_ref, *kinds, root_ref, after,
                 through if through is not None else revision.commit.version, limit))
            history = []
            # 遇到损坏的行也要立即释放游标，避免异常栈保留游标、延迟释放读锁。
            with closing(rows):
                for version, kind, owner, call, payload in rows:
                    if type(version) is not int or not isinstance(kind, str) or owner not in jobs:
                        raise ValueError("journal_history_invalid")
                    event = RuntimeEvent(kind, job_ref, call, payload) if payload is not None else None
                    history.append(HistoryRow(version, event))
            return revision, tuple(history)

    return await _load(read)


class SQLiteJournal:
    """每个实例跟踪一次运行中确认过的版本。应用须先停止原执行者，版本检查无法阻止并发的外部请求。"""

    def __init__(self, path: str | Path) -> None:
        """固定数据库的绝对路径。每次操作都会重新连接，空路径和 :memory: 无法让不同连接读到同一份进度。"""
        if str(path) in {"", ":memory:"}:
            raise ValueError("journal_file_required")
        self._path = Path(path).absolute()
        self._root: str | None = None
        self._revision: _Revision | None = _EMPTY

    @contextmanager
    def _connection(self, *, timeout: float = _LOCK_TIMEOUT) -> Iterator[sqlite3.Connection]:
        """先创建共享表，再启用事务。离开上下文时提交或回滚并关闭连接。"""
        with closing(sqlite3.connect(self._path, timeout=timeout, autocommit=True)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS dawnray_snapshots (
                root_ref TEXT PRIMARY KEY, version INTEGER NOT NULL, snapshot TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS dawnray_events (
                root_ref TEXT NOT NULL, version INTEGER NOT NULL, kind TEXT NOT NULL,
                job_ref TEXT NOT NULL, call_ref TEXT, payload_json TEXT NOT NULL,
                commit_digest BLOB NOT NULL, PRIMARY KEY (root_ref, version))""")
            db.autocommit = False
            with db:
                yield db

    async def load(self, root_ref: str) -> RuntimeSnapshot | None:
        """加载根任务并记住续写时需要核对的版本。每个实例只能加载一次。

        快照和事件都不存在时返回 None，允许用当前实例保存初始快照。格式不受支持或读取失败时
        抛出 RuntimeExecutionInterrupted，此时不能再用本实例写入。
        """
        if self._root is not None or not isinstance(root_ref, str) or not root_ref.strip():
            raise RuntimeExecutionInterrupted("journal_root_invalid")
        self._root = root_ref
        self._revision = None
        async with execution_window():
            revision = await _load(lambda: self._read(root_ref))
        self._revision = revision
        return revision.snapshot

    def _read(self, root_ref: str) -> _Revision:
        """恢复或新建任务时允许初始化空库。只读查询使用独立入口，避免误建数据库。"""
        with self._connection(timeout=0) as db:
            return _read_revision(db, root_ref)

    async def save(self, snapshot: RuntimeSnapshot, event: RuntimeEvent, *,
                   expected: RuntimeSnapshot | None = None) -> None:
        """在同一事务里保存快照、事件和摘要。续写前先确认 expected 与本实例记住的进度相同，
        再核对数据库中的快照原文和最新事件，避免覆盖其他执行者已提交的变更。

        写入冲突报告 journal_stale_writer。若提交结果不明或保存被取消，请等写入结束后用新实例重读。
        """
        if (self._root is not None and self._root != snapshot.root_ref
                or not any(job.job_ref == event.job_ref for job in snapshot.jobs)):
            raise RuntimeExecutionInterrupted("journal_root_invalid")
        previous = self._revision
        if previous is None:
            raise RuntimeExecutionInterrupted("journal_version_unavailable")
        if previous.commit is not None and previous.snapshot != expected:
            raise RuntimeExecutionInterrupted("journal_stale_writer")
        self._root = snapshot.root_ref
        # 取消等待无法撤回后台事务。先清除本地版本，只有收到提交确认，才能据此继续写入。
        self._revision = None
        try:
            self._revision = await asyncio.to_thread(self._write, previous, snapshot, event)
        except (sqlite3.Error, ValueError, TypeError) as error:
            raise RuntimeExecutionInterrupted("journal_commit_unknown") from error

    def _write(self, previous: _Revision, snapshot: RuntimeSnapshot, event: RuntimeEvent) -> _Revision:
        """首次写入不得覆盖已有记录。续写时核对原快照和完整事件，任何一处冲突都回滚整个事务。"""
        root, data = snapshot.root_ref, dumps_snapshot(snapshot)
        version = 1 if previous.commit is None else previous.commit.version + 1
        commit = _Commit(version, event, _commit_digest(version, event, data))
        with self._connection() as db:
            if previous.commit is None:
                changed = db.execute(
                    "INSERT INTO dawnray_snapshots(root_ref, version, snapshot) VALUES (?, ?, ?) "
                    "ON CONFLICT(root_ref) DO NOTHING", (root, version, data))
            else:
                changed = db.execute(
                    "UPDATE dawnray_snapshots SET version=?, snapshot=? "
                    "WHERE root_ref=? AND version=? AND snapshot=?",
                    (version, data, root, previous.commit.version, previous.raw))
            # 写入快照后已持有写锁，此时再检查最新事件是否仍是本实例上次确认的那一条。
            if changed.rowcount != 1 or _latest_commit(db, root) != previous.commit:
                raise RuntimeExecutionInterrupted("journal_stale_writer")
            db.execute(
                "INSERT INTO dawnray_events(root_ref, version, kind, job_ref, call_ref, payload_json, commit_digest) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (root, version, event.kind, event.job_ref, event.call_ref, event.payload_json, commit.digest))
        return _Revision(snapshot, data, commit)
