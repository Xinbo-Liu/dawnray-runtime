"""只读取获准查看的 SQLite 记录。历史用来追查执行过程，判断哪次写入仍需核实则以最新快照为准。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from sys import float_info
from time import time
from typing import Literal

from dawnray_runtime.errors import RuntimeExecutionInterrupted
from dawnray_runtime.execution_budget import _timed, remaining_execution_seconds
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
    """用根任务和目标任务的标识查询历史。核实写入时还要指定原调用和操作标识。"""

    root_ref: str
    job_ref: str
    call: ToolCall | None = field(default=None, repr=False)
    operation_id: str | None = None


type Target = NativeTarget | OperationTarget


@dataclass(frozen=True, slots=True)
class HistoryCursor:
    """第一页固定本次查询的版本上限。after 记录已扫描到的版本，其他任务和模型的事件也算在内。"""

    source: tuple[Path, str, str] = field(repr=False)
    after: int
    through: int


@dataclass(frozen=True, slots=True)
class HistoryEvent:
    """旧事件可能缺少尝试信息。单项操作的调用编号可能含有业务键，因此不对外返回。"""

    version: int
    kind: str
    call_ref: str | None
    attempt: ToolAttempt | None


@dataclass(frozen=True, slots=True)
class ToolHistory:
    """has_gap 表示本页范围内缺少某些提交。是否还有下一页要看游标，不能只看事件列表。"""

    events: tuple[HistoryEvent, ...]
    through: int
    has_gap: bool
    next_cursor: HistoryCursor | None


@dataclass(frozen=True, slots=True)
class Observation:
    """说明查询时服务能够确认的事实，并标明对应的日志版本。这个结果不授予重试或返回回执的权限。"""

    status: Literal["applied", "not_applied", "unknown"]
    execution_ref: str
    attempt_ref: str
    version: int
    external_id: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class _Request:
    """在首次等待前确定要查的数据库、操作和授权回调，防止等待期间换成其他目标。"""

    path: Path
    root: str
    job: str
    target: Target
    operation: ToolCall | None
    authorize: Authorize

    async def check(self) -> None:
        """授权就绪与取消请求可能同时到达。访问日志或服务前，先确认入口仍在等待。"""
        remaining_execution_seconds(float("inf"))
        await require_authorized(self.authorize())
        remaining_execution_seconds(float("inf"))
        if isinstance(self.target, OperationTarget) and self.operation is not None:
            self.target.check_arguments(self.operation)

    def match(self, state: RuntimeSnapshot | None) -> RuntimeJob:
        """先检查读取权限，再告知调用方目标是否存在、类型是否相同、操作是否匹配。"""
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
    """无论查询整项任务还是单项操作，都要明确提供读取权限检查和有限的查询时长。"""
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
    """读取目标任务的工具事件。读取日志前和返回每页结果前都要检查权限。

    limit 限制每页扫描的提交次数，默认 50，可取 1 至 1000。其他任务的提交也占用扫描范围，
    因此空页仍可能带有 next_cursor。沿用原目标和返回的游标，直到读完第一页确定的版本范围。
    has_gap 表示提交序号有缺口。attempt 为 None 表示旧记录中没有尝试信息。
    取消等待后不再发起读取或重试。已交给线程的读取会先释放连接，迟到的结果会被丢弃。
    """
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

    async def read() -> ToolHistory:
        after, upper = (cursor.after, cursor.through) if cursor else (0, None)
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

    return await _timed(read, timeout_seconds, "inspection_timeout")


async def inspect_expired(
    path: str | Path, *, target: Target, authorize: Authorize, lookup: Lookup, timeout_seconds: float,
    expected_attempt_ref: str | None = None,
) -> Observation:
    """单独检查读取权限后，向服务核实已到期却仍无回执的写入。查询不会恢复任务或保存回执。

    本轮等待可能先于原操作到期。若系统时间尚未达到快照中的 deadline_unix，
    会抛出 ValueError("operation_not_expired")。请在原操作到期后再核实。

    expected_attempt_ref 可指定要核实的那次尝试。lookup 用原执行标识查询服务。确认写入时
    返回非空的外部编号，确认所有请求均未生效且今后也不会生效时返回 NotApplied()，否则返回 None。

    检查权限、读取日志和查询服务共用 timeout_seconds 指定的时间。若前后读到的提交或快照不同，
    就无法把查询结果归到原来的进度上，此时报告 inspection_stale。取消等待后，即使刚通过授权，
    也不会再读取日志或调用 lookup。已发出的查询仍可能完成。
    """
    request = _request(path, target, authorize, timeout_seconds)
    source = (request.path, request.root, request.job)

    async def inspect() -> Observation:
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

    return await _timed(inspect, timeout_seconds, "inspection_timeout")
