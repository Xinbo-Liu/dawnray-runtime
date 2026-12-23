"""先在快照上推算一次变更的完整结果，再由引擎将新快照和对应事件一起提交。"""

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
    """查找仍在运行但尚未取得回执的调用。任务已经阻塞时，请从 blocked_call 读取待核实的尝试。"""
    if job.status is not JobStatus.RUNNING:
        return None
    record = job.pending_call
    return record if record is not None and record.unresolved else None


def block_unknown(job: RuntimeJob) -> RuntimeJob:
    """保存需要核实的执行标识和尝试次数，同时保留同批尚未执行的步骤，供恢复后继续。"""
    return replace(job, status=JobStatus.BLOCKED, reason=TOOL_RESULT_UNKNOWN)


def closing_jobs(snapshot: RuntimeSnapshot, roots: set[str]) -> list[RuntimeJob]:
    """按父先子后的顺序找出要关闭的任务和仍在运行的后代。快照中的排列顺序可以不同。"""
    closing = set(roots)
    jobs = []
    active = (job for job in snapshot.jobs if job.status is JobStatus.RUNNING)
    for job in sorted(active, key=lambda item: item.depth):
        if job.job_ref in closing or job.parent_ref in closing:
            closing.add(job.job_ref)
            jobs.append(job)
    return jobs


def update_job(
    snapshot: RuntimeSnapshot, *, reference: str, operation: Callable[[RuntimeJob], RuntimeJob],
    counter: CallCounter | None = None,
) -> RuntimeSnapshot:
    """在最新的任务树上更新进度，同时计入本次调用并关闭需要停止的后代。"""
    current = snapshot.job(reference)
    if current.status is not JobStatus.RUNNING:
        raise RuntimeJobClosed("runtime_job_closed")
    if counter is not None and getattr(snapshot, counter) >= getattr(snapshot.limits, counter):
        raise RuntimeBudgetExhausted(counter + "_exhausted")

    return _adopt_job(snapshot, current, operation(current), counter)


def settle_call(snapshot: RuntimeSnapshot, *, job_ref: str, previous: CallRecord,
                updated: CallRecord) -> RuntimeSnapshot:
    """只核实仍在阻塞的原尝试。子任务若就此结束，无需占用新的并发名额。"""
    job = snapshot.job(job_ref)
    if job.blocked_call != previous:
        raise ValueError("unconfirmed_attempt_required")
    return _adopt_job(snapshot, job, replace_call(job, previous=previous, updated=updated))


def _adopt_job(snapshot: RuntimeSnapshot, current: RuntimeJob, updated: RuntimeJob,
               counter: CallCounter | None = None) -> RuntimeSnapshot:
    """无论回执来自工具还是事后查询，都按同一规则更新任务树，避免重复扣减次数或关闭后代。"""
    reference = current.job_ref
    jobs = {job.job_ref: job for job in snapshot.jobs}
    jobs[reference] = updated
    prepared = current.response_context_json is None and updated.response_context_json is not None
    if updated.status is not JobStatus.RUNNING or prepared:
        reason = "answer_prepared" if prepared else "parent_finished"
        for child in closing_jobs(snapshot, {reference}):
            if child.job_ref == reference:
                continue
            # 关闭后代只能阻止后续调用。已发出的请求仍可能生效，必须保留待核实的记录。
            jobs[child.job_ref] = (block_unknown(child) if unconfirmed_call(child) is not None
                                   else replace(child, status=JobStatus.CANCELLED, reason=reason))
    return replace(snapshot, jobs=tuple(jobs.values()),
                   model_calls=snapshot.model_calls + (counter == "model_calls"),
                   tool_calls=snapshot.tool_calls + (counter == "tool_calls"))


def add_child(snapshot: RuntimeSnapshot, *, child: RuntimeJob) -> RuntimeSnapshot:
    """确认父任务仍在运行且还有可用名额后，才将子任务加入任务树。"""
    if child.parent_ref is None or snapshot.job(child.parent_ref).status is not JobStatus.RUNNING:
        raise RuntimeJobClosed("runtime_job_closed")
    if snapshot.delegations >= snapshot.limits.delegations:
        raise RuntimeBudgetExhausted("delegations_exhausted")
    active = sum(job.parent_ref is not None and job.status is JobStatus.RUNNING for job in snapshot.jobs)
    if active >= snapshot.limits.active_children:
        raise RuntimeBudgetExhausted("active_children_exhausted")
    return replace(snapshot, jobs=(*snapshot.jobs, child), delegations=snapshot.delegations + 1)


def adopt_turn(job: RuntimeJob, *, turn: ModelTurn, calls: tuple[CallRecord, ...]) -> RuntimeJob:
    """把模型回复和已检查过操作范围的调用计划一起保存，恢复时无需让模型重新规划。"""
    incomplete = turn.finish_reason != "stop"
    return replace(job, model_inflight=False, incomplete_output=incomplete,
                   correcting_response=job.correcting_response and incomplete,
                   messages=(*job.messages, turn.message), calls=calls)


def replace_call(job: RuntimeJob, *, previous: CallRecord, updated: CallRecord) -> RuntimeJob:
    """只推进当前调用。回执、相应的工具消息和可能的任务结束状态必须同时生效。"""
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
    """只提交完整回答供校验。若正文来自工具，须由同一轮中唯一的工具确认，且内容不能为空。"""
    if len(job.messages) <= job.initial_message_count:
        return None
    latest = job.messages[-1]
    if latest.role is MessageRole.ASSISTANT and not latest.tool_calls:
        return latest
    if job.response_context_json is None or len(job.calls) != 1:
        return None
    # RuntimeJob 已经逐项核对最后一批计划和回执，这里可以直接按对应关系取值。
    result = job.calls[0].result
    if (result is not None and not result.rejected and result.response_context_json == job.response_context_json
            and job.messages[-2].content_text.strip()):
        return job.messages[-2]
    return None


def record_truncation(job: RuntimeJob) -> RuntimeJob:
    """保留回答所需的原始上下文，让模型在下一轮重新生成完整正文。"""
    exchange = TRUNCATED_OUTPUT.exchange(job.messages, prefix="runtime_feedback")
    return replace(job, incomplete_output=False, messages=(*job.messages, *exchange))


def apply_answer(job: RuntimeJob, *, result: ToolResult) -> RuntimeJob:
    """有明确的结束状态时直接返回结果。只有模型仍需修订，才把反馈追加到对话中。"""
    if result.outcome is not None:
        return replace(job, status=result.outcome, outcome_json=result.outcome_json, reason=result.reason)
    feedback = HostToolObservation("answer_feedback", result.content_text)
    exchange = feedback.exchange(job.messages, prefix="runtime_feedback")
    return replace(job, calls=(), messages=(*job.messages, *exchange), response_context_json=result.response_context_json)
