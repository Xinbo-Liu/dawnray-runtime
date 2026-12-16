"""仅查询 SQLite 中单个获权目标。历史事件供追溯，只有当前快照能确定未决操作。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from sys import float_info
from time import time
from typing import Literal

from dawnray_runtime.errors import RuntimeExecutionInterrupted
from dawnray_runtime.execution_budget import execution_window, remaining_execution_seconds
from dawnray_runtime.execution_ports import require_authorized
from dawnray_runtime.identity import OperationTarget, operation_job
from dawnray_runtime.native_model import ToolCall, read_json_object
from dawnray_runtime.reconciliation import NotApplied
from dawnray_runtime.sqlite import _read_only
from dawnray_runtime.state import RuntimeJob, RuntimeSnapshot
from dawnray_runtime.strict_json import dumps_canonical_json
from dawnray_runtime.tool_events import ToolAttempt, ToolEventKind, read_attempt
from dawnray_runtime.tool_specs import AGENT_TOOL_SPECS
from dawnray_runtime.transitions import unconfirmed_call

type Authorize = Callable[[], Awaitable[None]]
type Lookup = Callable[[str], Awaitable[str | NotApplied | None]]


@dataclass(frozen=True, slots=True, kw_only=True)
class NativeTarget:
    """按根和任务读取历史。核实未决写入还要提供原调用和操作标识。"""

    root_ref: str
    job_ref: str
    call: ToolCall | None = field(default=None, repr=False)
    operation_id: str | None = None


type Target = NativeTarget | OperationTarget


@dataclass(frozen=True, slots=True)
class HistoryCursor:
    """固定根提交上界。after 是已扫描的版本，包含其他任务和模型事件。"""

    source: tuple[Path, str, str] = field(repr=False)
    after: int
    through: int


@dataclass(frozen=True, slots=True)
class HistoryEvent:
    """旧事件无尝试信息。单操作的调用编号可能含业务键，不对外返回。"""

    version: int
    kind: str
    call_ref: str | None
    attempt: ToolAttempt | None


@dataclass(frozen=True, slots=True)
class ToolHistory:
    """has_gap 表示本页范围内有根提交缺失。空页仍可能有后续事件。"""

    events: tuple[HistoryEvent, ...]
    through: int
    has_gap: bool
    next_cursor: HistoryCursor | None


@dataclass(frozen=True, slots=True)
class Observation:
    """按查证时的日志版本描述外部事实，不授予重试或交付权限。"""

    status: Literal["applied", "not_applied", "unknown"]
    execution_ref: str
    attempt_ref: str
    version: int
    external_id: str | None = field(repr=False)


def _cancellations() -> int:
    """只比较本次查询期间新增的取消请求，保留调用方已有的取消状态。"""
    task = asyncio.current_task()
    return task.cancelling() if task is not None else 0


@dataclass(frozen=True, slots=True)
class _Request:
    """在第一次等待前固定数据库、操作和授权入口。"""

    path: Path
    root: str
    job: str
    target: Target
    operation: ToolCall | None
    authorize: Authorize
    initial_cancels: int = field(default_factory=_cancellations)

    def _check_active(self) -> None:
        """回调可能捕获取消后正常返回，也可能没有挂起就耗尽预算。"""
        if _cancellations() > self.initial_cancels:
            raise asyncio.CancelledError
        remaining_execution_seconds(float("inf"))

    async def check(self) -> None:
        """核权前后检查查询是否仍可继续，回调返回后再核对原始参数。"""
        self._check_active()
        await require_authorized(self.authorize())
        self._check_active()
        if isinstance(self.target, OperationTarget) and self.operation is not None:
            self.target.check_arguments(self.operation)

    def match(self, state: RuntimeSnapshot | None) -> RuntimeJob:
        """只在读取授权通过后区分不存在、类型冲突和意图不符。"""
        if state is None:
            raise LookupError("operation_not_found")
        if self.operation is not None:
            return operation_job(state, self.operation)
        if state.host_operation:
            raise ValueError("operation_identity_conflict")
        try:
            return state.job(self.job)
        except StopIteration:
            raise LookupError("job_not_found") from None


def _request(path: str | Path, target: Target, authorize: Authorize, timeout: float) -> _Request:
    """两种目标均要求显式授权和独立的有限读取预算。"""
    if str(path) in {"", ":memory:"}:
        raise ValueError("journal_file_required")
    if type(timeout) not in (float, int) or not 0 < timeout <= float_info.max:
        raise ValueError("inspection_timeout_invalid")
    if not callable(authorize):
        raise ValueError("inspection_authorization_required")
    if isinstance(target, OperationTarget):
        root, call = target.bind()
        return _Request(Path(path).absolute(), root, root, target, call, authorize)
    if not isinstance(target, NativeTarget) or not all(
            isinstance(v, str) and v.strip() for v in (target.root_ref, target.job_ref)):
        raise ValueError("inspection_target_invalid")
    return _Request(Path(path).absolute(), target.root_ref, target.job_ref, target, None, authorize)


async def read_tool_history(
    path: str | Path, *, target: Target, authorize: Authorize, timeout_seconds: float,
    cursor: HistoryCursor | None = None, limit: int = 50,
) -> ToolHistory:
    """按单个任务读取私有事件的有限投影。每页核权，归档缺口与旧事件分别标明。"""
    request = _request(path, target, authorize, timeout_seconds)
    if isinstance(target, NativeTarget) and (target.call is not None or target.operation_id is not None):
        raise ValueError("history_requires_job_target")
    source = (request.path, request.root, request.job)
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("history_limit_invalid")
    # 版本来自 SQLite 的有符号整数列。拒绝超出绑定范围的游标。
    if cursor is not None and (
            not isinstance(cursor, HistoryCursor) or cursor.source != source or type(cursor.after) is not int
            or type(cursor.through) is not int or not 0 < cursor.after < cursor.through < 1 << 63):
        raise ValueError("history_cursor_invalid")
    after, upper = (cursor.after, cursor.through) if cursor else (0, None)
    async with execution_window(timeout_seconds, reason="inspection_timeout"):
        await request.check()
        revision, rows = await _read_only(*source, kinds=tuple(ToolEventKind), after=after, through=upper, limit=limit)
        job = request.match(revision.snapshot)
        operation = job.calls[0] if request.operation is not None else None
        if revision.commit is None or (upper is not None and upper > revision.commit.version):
            raise ValueError("history_cursor_invalid")
        through = upper if upper is not None else revision.commit.version
        gap = False
        events = []
        for version, event in rows:
            gap |= version != after + 1
            after = version
            if event is None:
                continue
            try:
                attempt = read_attempt(event, operation)
            except (ValueError, TypeError):
                raise RuntimeExecutionInterrupted("journal_read_failed") from None
            if event.call_ref is not None:
                call_ref = event.call_ref if operation is None else None
                events.append(HistoryEvent(version, event.kind, call_ref, attempt))
        more = len(rows) == limit and after < through
        gap |= not more and after < through
        await request.check()
        return ToolHistory(tuple(events), through, gap, HistoryCursor(source, after, through) if more else None)


async def inspect_expired(
    path: str | Path, *, target: Target, authorize: Authorize, lookup: Lookup, timeout_seconds: float,
    expected_attempt_ref: str | None = None,
) -> Observation:
    """只读核实已过期的未决工具调用。提供方仅返回外部编号、确定未生效证明或 None。"""
    request = _request(path, target, authorize, timeout_seconds)
    source = (request.path, request.root, request.job)
    async with execution_window(timeout_seconds, reason="inspection_timeout"):
        await request.check()
        revision, _ = await _read_only(*source)
        state = revision.snapshot
        job = request.match(state)
        if state is None or revision.commit is None or time() < state.deadline_unix:
            raise ValueError("operation_not_expired")
        record = unconfirmed_call(job) or job.blocked_call
        if record is None or (expected_attempt_ref is not None and expected_attempt_ref != record.attempt_ref):
            raise ValueError("unconfirmed_attempt_required")
        if isinstance(target, NativeTarget):
            call = target.call
            if (not isinstance(call, ToolCall)
                    or call.call_ref != record.call.call_ref or call.tool_ref != record.call.tool_ref
                    or target.operation_id != record.operation_id
                    or any(spec.tool_ref == call.tool_ref for spec in AGENT_TOOL_SPECS)
                    or dumps_canonical_json(read_json_object(call.arguments_json))
                    != dumps_canonical_json(read_json_object(record.call.arguments_json))):
                raise ValueError("operation_identity_conflict")

        await request.check()
        evidence = await lookup(record.reference)
        await request.check()
        current, _ = await _read_only(*source)
        if current != revision:
            raise RuntimeExecutionInterrupted("inspection_stale")
        await request.check()
        status: Literal["applied", "not_applied", "unknown"]
        if evidence is None:
            status = "unknown"
        elif type(evidence) is NotApplied:
            status = "not_applied"
        elif type(evidence) is str and evidence.strip():
            evidence.encode("utf-8")
            status = "applied"
        else:
            raise ValueError("invalid_inspection_evidence")
        return Observation(status, record.reference, record.attempt_ref, revision.commit.version,
                           evidence if isinstance(evidence, str) else None)
