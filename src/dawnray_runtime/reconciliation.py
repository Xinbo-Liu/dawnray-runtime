"""外部系统提供证据后，在原尝试上核实结果。此操作本身从不派发工具。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from time import time

from dawnray_runtime.errors import RuntimeExecutionInterrupted
from dawnray_runtime.execution_budget import execution_window, remaining_execution_seconds
from dawnray_runtime.execution_ports import RuntimeAuthorizationPort, RuntimeJournalPort
from dawnray_runtime.state import CallRecord, JobStatus, RuntimeEvent, RuntimeJob, RuntimeSnapshot, ToolResult
from dawnray_runtime.transitions import replace_call, update_job


@dataclass(frozen=True, slots=True)
class NotApplied:
    """服务确认所有已发出的尝试均未生效，也不会迟到生效。暂时查不到记录时不能使用。"""


async def reconcile_call(
    snapshot: RuntimeSnapshot, *, job_ref: str, attempt_ref: str,
    verify: Callable[[CallRecord], Awaitable[ToolResult | NotApplied | None]],
    journal: RuntimeJournalPort, authorization: RuntimeAuthorizationPort,
) -> RuntimeSnapshot:
    """持有独占执行权的宿主在重启引擎前调用。未知结果不改状态，旧尝试不能解锁新尝试。"""
    job = snapshot.job(job_ref)
    record = next((item for item in job.calls if item.unresolved), None)
    if (job.status is not JobStatus.BLOCKED or job.reason != "tool_result_unknown"
            or record is None or record.attempt_ref != attempt_ref):
        raise ValueError("unconfirmed_attempt_required")
    if job.parent_ref is not None and snapshot.job(job.parent_ref).status is not JobStatus.RUNNING:
        raise ValueError("parent_closed")

    def check_deadline() -> None:
        """同时核对持久化的墙钟截止和当前进程的剩余预算。"""
        remaining_execution_seconds(snapshot.deadline_unix - time())

    async with execution_window(snapshot.deadline_unix - time()):
        await authorization.check(job)
        check_deadline()
        evidence = await verify(record)
        await authorization.check(job)
        check_deadline()
        if evidence is None:
            return snapshot
        proposed, event = _apply_evidence(snapshot, job, record, evidence)
        check_deadline()
        # 等待超时后底层写入仍可能完成，接管时需重读日志。
        try:
            await journal.save(proposed, event, expected=snapshot)
        except RuntimeExecutionInterrupted:
            raise
        except Exception as error:
            raise RuntimeExecutionInterrupted("journal_commit_unknown") from error
        check_deadline()
        return proposed


def _apply_evidence(snapshot: RuntimeSnapshot, job: RuntimeJob, record: CallRecord,
                    evidence: ToolResult | NotApplied) -> tuple[RuntimeSnapshot, RuntimeEvent]:
    """从已核对的原尝试和证据推导一次日志提交，沿用正常回执的任务状态转换。"""
    job_ref = job.job_ref
    if type(evidence) is NotApplied:
        updated = replace(record, absent_through=record.attempts)
        event = RuntimeEvent("tool_not_applied", job_ref, record.call.call_ref)
    elif type(evidence) is ToolResult and not evidence.rejected:
        # 原生工具由受信任的宿主重建完整回执。单项执行器只接收文本，终态由引擎决定。
        if snapshot.host_operation:
            if evidence.outcome is not None or evidence.response_context_json is not None:
                raise ValueError("invalid_reconciliation_evidence")
            evidence = replace(evidence, outcome=JobStatus.COMPLETED, outcome_json="{}")
        updated = replace(record, result=evidence)
        event = RuntimeEvent("tool_reconciled", job_ref, record.call.call_ref, evidence.record_json)
    else:
        raise ValueError("invalid_reconciliation_evidence")
    # 只在内存中解除当前尝试的阻断，按正常回执路径同步处理终态、答复上下文和后代。
    resumed = replace(job, status=JobStatus.RUNNING, reason=None)
    ready = replace(snapshot, jobs=tuple(resumed if item is job else item for item in snapshot.jobs))
    proposed = update_job(ready, reference=job_ref,
                          operation=lambda current: replace_call(current, previous=record, updated=updated))
    return proposed, event
