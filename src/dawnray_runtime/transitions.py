"""将单次任务状态变更应用到快照，供引擎连同执行事件一起提交。"""

from collections.abc import Callable
from dataclasses import replace
from typing import Literal

from dawnray_runtime.errors import (
    RuntimeBudgetExhausted,
    RuntimeExecutionInterrupted,
    RuntimeJobClosed,
)
from dawnray_runtime.native_model import (
    HostToolObservation,
    MessageRole,
    ModelMessage,
    ModelTurn,
)
from dawnray_runtime.state import (
    TOOL_RESULT_UNKNOWN,
    TRUNCATED_OUTPUT,
    CallRecord,
    JobStatus,
    RuntimeJob,
    RuntimeSnapshot,
    ToolResult,
)

type CallCounter = Literal["model_calls", "tool_calls"]


def unconfirmed_call(job: RuntimeJob) -> CallRecord | None:
    """查找运行中任务的未决调用。已阻塞的任务通过 blocked_call 取得待核实的尝试。"""
    if job.status is not JobStatus.RUNNING:
        return None
    record = job.pending_call
    return record if record is not None and record.unresolved else None


def block_unknown(job: RuntimeJob) -> RuntimeJob:
    """保留待核实的执行标识、尝试次数和同批未派发的后续步骤。"""
    return replace(job, status=JobStatus.BLOCKED, reason=TOOL_RESULT_UNKNOWN)


def update_job(
    snapshot: RuntimeSnapshot, *, reference: str, operation: Callable[[RuntimeJob], RuntimeJob],
    counter: CallCounter | None = None,
) -> RuntimeSnapshot:
    """在最新任务树上应用一次变化，调用预算与后代关闭状态同时生效。"""
    current = snapshot.job(reference)
    if current.status is not JobStatus.RUNNING:
        raise RuntimeJobClosed("runtime_job_closed")
    if counter is not None and getattr(snapshot, counter) >= getattr(snapshot.limits, counter):
        raise RuntimeBudgetExhausted(counter + "_exhausted")

    return _adopt_job(snapshot, current, operation(current), counter)


def settle_call(snapshot: RuntimeSnapshot, *, job_ref: str, previous: CallRecord,
                updated: CallRecord) -> RuntimeSnapshot:
    """核实仍在阻塞的原尝试。按采信证据后的任务状态检查并发额度，终态无需占用执行名额。"""
    job = snapshot.job(job_ref)
    if job.blocked_call != previous:
        raise ValueError("unconfirmed_attempt_required")
    return _adopt_job(snapshot, job, replace_call(job, previous=previous, updated=updated))


def _adopt_job(snapshot: RuntimeSnapshot, current: RuntimeJob, updated: RuntimeJob,
               counter: CallCounter | None = None) -> RuntimeSnapshot:
    """正常执行和外部核实共用任务树变更，关闭后代和扣减额度都只处理一次。"""
    reference = current.job_ref
    jobs = {job.job_ref: job for job in snapshot.jobs}
    jobs[reference] = updated
    prepared = current.response_context_json is None and updated.response_context_json is not None
    if updated.status is not JobStatus.RUNNING or prepared:
        reason = "answer_prepared" if prepared else "parent_finished"
        # 快照中的任务顺序不限，直接按父子关系查找活动后代。
        children: dict[str, list[RuntimeJob]] = {}
        for job in snapshot.jobs:
            if job.parent_ref is not None and job.status is JobStatus.RUNNING:
                children.setdefault(job.parent_ref, []).append(job)
        pending = [reference]
        while pending:
            for child in children.get(pending.pop(), ()):
                # 关闭后代可以停止调度，但不能撤回已发出的请求。
                jobs[child.job_ref] = (block_unknown(child) if unconfirmed_call(child) is not None
                                       else replace(child, status=JobStatus.CANCELLED, reason=reason))
                pending.append(child.job_ref)
    return replace(snapshot, jobs=tuple(jobs.values()),
                   model_calls=snapshot.model_calls + (counter == "model_calls"),
                   tool_calls=snapshot.tool_calls + (counter == "tool_calls"))


def add_child(snapshot: RuntimeSnapshot, *, child: RuntimeJob) -> RuntimeSnapshot:
    """父任务仍在运行且共享额度可用时登记一个子任务。"""
    if child.parent_ref is None or snapshot.job(child.parent_ref).status is not JobStatus.RUNNING:
        raise RuntimeJobClosed("runtime_job_closed")
    if snapshot.delegations >= snapshot.limits.delegations:
        raise RuntimeBudgetExhausted("delegations_exhausted")
    active = sum(job.parent_ref is not None and job.status is JobStatus.RUNNING for job in snapshot.jobs)
    if active >= snapshot.limits.active_children:
        raise RuntimeBudgetExhausted("active_children_exhausted")
    return replace(snapshot, jobs=(*snapshot.jobs, child), delegations=snapshot.delegations + 1)


def adopt_turn(job: RuntimeJob, *, turn: ModelTurn, calls: tuple[CallRecord, ...]) -> RuntimeJob:
    """模型回复和已核对操作范围的调用计划一并进入历史。"""
    incomplete = turn.finish_reason != "stop"
    return replace(job, model_inflight=False, incomplete_output=incomplete,
                   correcting_response=job.correcting_response and incomplete,
                   messages=(*job.messages, turn.message), calls=calls)


def replace_call(job: RuntimeJob, *, previous: CallRecord, updated: CallRecord) -> RuntimeJob:
    """仅推进当前记录。回执、工具消息与可能的任务终态一并提交。"""
    if previous != job.pending_call or previous.call != updated.call:
        raise RuntimeExecutionInterrupted("runtime_call_changed")
    calls = tuple(updated if item == previous else item for item in job.calls)
    result = updated.result
    if result is None:
        return replace(job, calls=calls, status=JobStatus.RUNNING, reason=None)
    reply = ModelMessage(role=MessageRole.TOOL, content_text=result.content_text,
                         tool_call_ref=updated.call.call_ref, tool_ref=updated.call.tool_ref)
    return replace(job, calls=calls, messages=(*job.messages, reply),
                   status=result.outcome or JobStatus.RUNNING, outcome_json=result.outcome_json, reason=result.reason,
                   response_context_json=result.response_context_json or job.response_context_json)


def answer_candidate(job: RuntimeJob) -> ModelMessage | None:
    """只校验完整回答或同一轮中经唯一工具确认的非空正文。"""
    if len(job.messages) <= job.initial_message_count:
        return None
    latest = job.messages[-1]
    if latest.role is MessageRole.ASSISTANT and not latest.tool_calls:
        return latest
    if job.response_context_json is None or len(job.calls) != 1:
        return None
    # RuntimeJob 已核对末批计划和每一条回执的身份。
    result = job.calls[0].result
    if (result is not None and not result.rejected and result.response_context_json == job.response_context_json
            and job.messages[-2].content_text.strip()):
        return job.messages[-2]
    return None


def record_truncation(job: RuntimeJob) -> RuntimeJob:
    """保留原回答上下文，明确要求下一轮重新生成完整正文。"""
    exchange = TRUNCATED_OUTPUT.exchange(job.messages, prefix="runtime_feedback")
    return replace(job, incomplete_output=False, messages=(*job.messages, *exchange))


def apply_answer(job: RuntimeJob, *, result: ToolResult) -> RuntimeJob:
    """终态直接交付，只有需要修订的反馈才追加到模型历史。"""
    if result.outcome is not None:
        return replace(job, status=result.outcome, outcome_json=result.outcome_json, reason=result.reason)
    feedback = HostToolObservation("answer_feedback", result.content_text)
    exchange = feedback.exchange(job.messages, prefix="runtime_feedback")
    return replace(job, calls=(), messages=(*job.messages, *exchange), response_context_json=result.response_context_json)
