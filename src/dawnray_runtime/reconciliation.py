"""应用向服务查询原请求，引擎把核实结果记到原尝试上。查询和保存期间都不会再次调用工具。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from time import time

from dawnray_runtime._execution_control import current_scope, journal_commit
from dawnray_runtime.execution_budget import (
    ExecutionBudget,
    _remaining_operation,
    _timed,
    bind_execution_budget,
    execution_window,
)
from dawnray_runtime.execution_ports import RuntimeAuthorizationPort, RuntimeJournalPort, require_authorized
from dawnray_runtime.state import CallRecord, JobStatus, RuntimeEvent, RuntimeJob, RuntimeSnapshot, ToolResult
from dawnray_runtime.tool_events import ToolEventKind, tool_event
from dawnray_runtime.transitions import settle_call


@dataclass(frozen=True, slots=True)
class NotApplied:
    """服务确认此前所有尝试都没有生效，今后也不会生效。暂时查不到记录不足以得出这个结论。"""


async def reconcile_call(
    snapshot: RuntimeSnapshot, *, job_ref: str, attempt_ref: str,
    verify: Callable[[CallRecord], Awaitable[ToolResult | NotApplied | None]],
    journal: RuntimeJournalPort, authorization: RuntimeAuthorizationPort,
) -> RuntimeSnapshot:
    """由持有写入权的应用核实当前阻塞的尝试。查询前后都要检查权限和剩余时间。

    attempt_ref 必须与快照中的尝试一致。通过授权后，verify 接收原调用记录并只读查询服务。
    返回 None 时保留原快照。返回未被拒绝的回执时保存结果。返回 NotApplied() 时确认此前所有
    尝试都不会生效，允许再试一次。两种更新都受原期限和写入权约束。

    等待提交确认时若只发生超时，仍报告原期限已到。若外层写入冲突打断等待，还需重读本次核实的日志。
    授权、verify 和 journal.save 收到取消后应在有限时间内完成清理并重新抛出原异常。
    发起核实的分支若已关闭，请单独检查这份日志。根任务随后的独立错误不会包含这笔提交的结果。
    授权、查询和保存共用原操作的截止时间。取消等待后不再调用 verify，已开始的保存仍可能提交。
    原操作已到期时请改用 inspect_expired。
    此函数只返回快照，由应用决定是否继续执行。
    """
    job = snapshot.job(job_ref)
    record = job.blocked_call
    if record is None or record.attempt_ref != attempt_ref:
        raise ValueError("unconfirmed_attempt_required")
    if job.parent_ref is not None and snapshot.job(job.parent_ref).status is not JobStatus.RUNNING:
        raise ValueError("parent_closed")

    def check_deadline() -> None:
        """同时检查快照中保存的截止时间和本进程还能等待多久，任一到期都应停止。"""
        _remaining_operation(snapshot.deadline_unix - time())

    async def lookup() -> ToolResult | NotApplied | None:
        await require_authorized(authorization.check(job))
        check_deadline()
        evidence = await verify(record)
        check_deadline()
        await require_authorized(authorization.check(job))
        return evidence

    # 核实可有更短的期限。只有发起核实的回调也未按时结束，才停止其他分支。
    caller = current_scope()

    async def save(proposed: RuntimeSnapshot, event: RuntimeEvent) -> None:
        check_deadline()
        with journal_commit(caller):
            await journal.save(proposed, event, expected=snapshot)

    # 查询和提交共用原期限。单独运行保存任务，避免驱动内部处理过的任务组错误改变调用方的取消计数。
    with bind_execution_budget(ExecutionBudget.after(snapshot.deadline_unix - time())):
        evidence = await _timed(lookup)
        async with execution_window():
            check_deadline()
            if evidence is None:
                return snapshot
            proposed, event = _apply_evidence(snapshot, job, record, evidence)
            await asyncio.create_task(save(proposed, event))
            check_deadline()
            return proposed


def _apply_evidence(snapshot: RuntimeSnapshot, job: RuntimeJob, record: CallRecord,
                    evidence: ToolResult | NotApplied) -> tuple[RuntimeSnapshot, RuntimeEvent]:
    """按正常取得回执时的规则更新任务，让事后核实的结果也能在正确的位置结束任务。"""
    job_ref = job.job_ref
    if type(evidence) is NotApplied:
        updated = replace(record, absent_through=record.attempts)
        event = tool_event(ToolEventKind.NOT_APPLIED, job_ref, updated)
    elif type(evidence) is ToolResult and not evidence.rejected:
        # 应用为模型任务重建完整回执。单项操作只接受文本，由引擎补上任务的结束状态。
        if snapshot.host_operation:
            if evidence.outcome is not None or evidence.response_context_json is not None:
                raise ValueError("invalid_reconciliation_evidence")
            evidence = replace(evidence, outcome=JobStatus.COMPLETED, outcome_json="{}")
        updated = replace(record, result=evidence)
        event = tool_event(ToolEventKind.RECONCILED, job_ref, updated)
    else:
        raise ValueError("invalid_reconciliation_evidence")
    proposed = settle_call(snapshot, job_ref=job_ref, previous=record, updated=updated)
    return proposed, event
