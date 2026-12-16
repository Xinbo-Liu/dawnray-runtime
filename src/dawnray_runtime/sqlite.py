"""单机文件日志。每次提交把根任务的快照、事件和校验摘要写入同一事务。"""

import asyncio
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import NamedTuple

from dawnray_runtime.errors import RuntimeExecutionInterrupted
from dawnray_runtime.execution_budget import execution_window
from dawnray_runtime.snapshot import UnsupportedSnapshotVersion, dumps_snapshot, loads_snapshot
from dawnray_runtime.state import RuntimeEvent, RuntimeSnapshot
from dawnray_runtime.strict_json import dumps_canonical_json

_LOCK_TIMEOUT = 5.0


class _Commit(NamedTuple):
    """提交序号、事件及两者与快照的联合摘要。归档较早的事件不影响当前校验。"""

    version: int
    event: RuntimeEvent
    digest: bytes


class _Revision(NamedTuple):
    """本实例最后确认的进度。续写要匹配读到的原文，即使只改了排版也不能覆盖。"""

    snapshot: RuntimeSnapshot | None
    raw: str | None
    commit: _Commit | None


_EMPTY = _Revision(None, None, None)


def _commit_digest(version: int, event: RuntimeEvent, canonical_snapshot: str) -> bytes:
    """将序号、完整事件和含根标识的规范快照绑定。摘要用于检测损坏，不代替文件访问控制。"""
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
    """只在短暂忙锁时重试。返回或取消前等待当前非阻塞查询释放连接。"""
    deadline = monotonic() + _LOCK_TIMEOUT
    delay = 0.005
    while True:
        reading = asyncio.create_task(asyncio.to_thread(read))
        try:
            await asyncio.wait((reading,))
            return reading.result()
        except asyncio.CancelledError:
            # 取消协程无法终止线程。等本次非阻塞查询关闭连接，丢弃迟到的版本和错误。
            released = asyncio.gather(reading, return_exceptions=True)
            while not released.done():
                try:
                    await asyncio.shield(released)
                except asyncio.CancelledError:
                    # 上层截止和显式取消可能先后命中，仍需等工作线程归还连接。
                    continue
            raise
        except sqlite3.OperationalError as error:
            remaining = deadline - monotonic()
            # SQLite 扩展结果码的低字节是主码。WAL 恢复等忙碌状态也可重开读事务。
            code = getattr(error, "sqlite_errorcode", None)
            if code is None or (code & 0xFF) != sqlite3.SQLITE_BUSY or remaining <= 0:
                raise
            await asyncio.sleep(min(remaining, delay))
            delay = min(delay * 2, 0.1)


async def _load[T](read: Callable[[], T]) -> T:
    """正常接管和只读核实共用错误分类，查询超时由调用方的预算决定。"""
    try:
        return await _read_when_available(read)
    except UnsupportedSnapshotVersion as error:
        raise RuntimeExecutionInterrupted("journal_snapshot_unsupported") from error
    except (sqlite3.Error, ValueError, TypeError) as error:
        raise RuntimeExecutionInterrupted("journal_read_failed") from error


def _read_revision(db: sqlite3.Connection, root_ref: str) -> _Revision:
    """从同一事务取得快照和最新事件，只有两者都不存在时才返回空状态。"""
    row = db.execute("SELECT version, snapshot FROM dawnray_snapshots WHERE root_ref=?",
                     (root_ref,)).fetchone()
    if row is None:
        if _latest_commit(db, root_ref) is not None:
            raise ValueError("journal_snapshot_missing")
        return _EMPTY
    version, data = row
    # 先识别快照格式，旧日志缺少摘要列时仍能区分不支持的版本。
    snapshot = loads_snapshot(data)
    commit = _latest_commit(db, root_ref)
    if (snapshot.root_ref != root_ref or type(version) is not int or version < 1
            or commit is None or commit.version != version
            or commit.digest != _commit_digest(version, commit.event, dumps_snapshot(snapshot))):
        raise ValueError("journal_snapshot_invalid")
    return _Revision(snapshot, data, commit)


class HistoryRow(NamedTuple):
    """按根提交扫描，其他任务和非调用事件仅占据序号。"""

    version: int
    event: RuntimeEvent | None


async def _read_only(path: Path, root_ref: str, job_ref: str, *, kinds: tuple[str, ...] = (), after: int = 0,
                     through: int | None = None, limit: int = 0) -> tuple[_Revision, tuple[HistoryRow, ...]]:
    """打开已存在的文件，查询当前状态与同一事务中的历史窗口，不获得续写权。"""
    uri = path.as_uri() + "?mode=ro"

    def read() -> tuple[_Revision, tuple[HistoryRow, ...]]:
        """关闭连接后才允许等待外部证据，避免持有 SQLite 读锁。"""
        with closing(sqlite3.connect(uri, uri=True, timeout=0, autocommit=False)) as db:
            revision = _read_revision(db, root_ref)
            if not kinds or revision.commit is None or revision.snapshot is None:
                return revision, ()
            # 同一根保留全部任务。先核对每行的归属，只有目标任务的工具事件需要读取载荷。
            jobs = {job.job_ref for job in revision.snapshot.jobs}
            placeholders = ",".join("?" for _ in kinds)
            rows = db.execute(
                "SELECT version, kind, job_ref, CASE WHEN job_ref=? THEN call_ref END, "
                f"CASE WHEN job_ref=? AND kind IN ({placeholders}) THEN payload_json END "
                "FROM dawnray_events WHERE root_ref=? AND version>? AND version<=? ORDER BY version LIMIT ?",
                (job_ref, job_ref, *kinds, root_ref, after,
                 through if through is not None else revision.commit.version, limit))
            history = []
            # 中途拒绝坏行时也要先释放游标，不能让异常栈继续持有读锁。
            with closing(rows):
                for version, kind, owner, call, payload in rows:
                    if type(version) is not int or not isinstance(kind, str) or owner not in jobs:
                        raise ValueError("journal_history_invalid")
                    event = RuntimeEvent(kind, job_ref, call, payload) if payload is not None else None
                    history.append(HistoryRow(version, event))
            return revision, tuple(history)

    return await _load(read)


class SQLiteJournal:
    """一个实例跟踪一次运行的根任务与已提交版本。接管前须由宿主停止原执行者。"""

    def __init__(self, path: str | Path) -> None:
        """固定本地数据库路径。每次操作独立打开连接，不支持临时或内存数据库。"""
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
        """每个实例只加载一个根任务。快照和事件均不存在时返回 None。

        格式不受支持或读取失败时抛出 RuntimeExecutionInterrupted，当前实例不能继续写入。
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
        """接管时允许初始化空库。"""
        with self._connection(timeout=0) as db:
            return _read_revision(db, root_ref)

    async def save(self, snapshot: RuntimeSnapshot, event: RuntimeEvent, *,
                   expected: RuntimeSnapshot | None = None) -> None:
        """将快照、事件和摘要一并提交。续写前核对 expected、快照原文和完整的最新事件。

        写入冲突报告 journal_stale_writer。提交结果未知或写入被取消时，等待写入结束后用新实例重读。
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
        self._revision = None
        try:
            self._revision = await asyncio.to_thread(self._write, previous, snapshot, event)
        except (sqlite3.Error, ValueError, TypeError) as error:
            raise RuntimeExecutionInterrupted("journal_commit_unknown") from error

    def _write(self, previous: _Revision, snapshot: RuntimeSnapshot, event: RuntimeEvent) -> _Revision:
        """首写拒绝覆盖，续写核对原快照和完整事件，冲突时回滚整个事务。"""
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
            # 快照写入已取得写锁，确认最新事件仍是本实例读到或提交的那一条。
            if changed.rowcount != 1 or _latest_commit(db, root) != previous.commit:
                raise RuntimeExecutionInterrupted("journal_stale_writer")
            db.execute(
                "INSERT INTO dawnray_events(root_ref, version, kind, job_ref, call_ref, payload_json, commit_digest) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (root, version, event.kind, event.job_ref, event.call_ref, event.payload_json, commit.digest))
        return _Revision(snapshot, data, commit)
