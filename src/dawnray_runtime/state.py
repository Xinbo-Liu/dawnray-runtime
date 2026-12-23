"""快照保存恢复整棵任务树所需的进度。各个任务分别保留目标、消息和调用记录，共享截止时间和调用次数。"""

from dataclasses import dataclass, field
from enum import StrEnum
from math import isfinite
from typing import Literal

from dawnray_runtime.native_model import (
    HostToolObservation,
    MessageRole,
    ModelMessage,
    ToolCall,
    model_message_groups,
    read_json_object,
    validate_message_text,
)

TOOL_RESULT_UNKNOWN = "tool_result_unknown"
TRUNCATED_OUTPUT = HostToolObservation("model_incomplete", "上一轮输出被截断，未作为完整回答交付。"
    "请按当前正文生成上下文，在单次输出预算内重新生成本次所需的完整输出，保留必要事实和限制；"
    "不要续写或引用刚才被截断的片段。")


class JobStatus(StrEnum):
    """引擎据此判断任务能否继续。应用决定如何向外部呈现根任务的状态。"""

    RUNNING = "running"
    COMPLETED = "completed"
    WAITING_INPUT = "waiting_input"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class RuntimeLimits:
    """整棵任务树共用模型、工具和委派次数，恢复时不重新分配。

    active_children 只统计正在运行的后代，delegation_depth 限制每条父子链的深度。
    input_bytes 单独限制每次模型请求的输入大小。
    """

    model_calls: int = 96
    tool_calls: int = 192
    delegations: int = 4
    delegation_depth: int = 2
    active_children: int = 2
    input_bytes: int = 262144

    def __post_init__(self) -> None:
        """次数和输入大小必须是正整数。委派次数或深度可以设为零，表示禁止继续委派。"""
        for value in (self.model_calls, self.tool_calls, self.active_children, self.input_bytes):
            if type(value) is not int or value <= 0:
                raise ValueError("runtime_limit_invalid")
        if type(self.delegations) is not int or self.delegations < 0:
            raise ValueError("runtime_delegation_limit_invalid")
        if type(self.delegation_depth) is not int or self.delegation_depth < 0:
            raise ValueError("runtime_delegation_depth_invalid")


@dataclass(frozen=True, slots=True)
class ToolResult:
    """分别保存给模型的反馈和业务回执。处理器也可能拒绝请求，不能仅凭拒绝就判断工具从未执行。"""

    content_text: str
    record_json: str = field(default="{}", repr=False)
    outcome: JobStatus | None = None
    outcome_json: str | None = field(default=None, repr=False)
    reason: str | None = None
    response_context_json: str | None = field(default=None, repr=False)
    rejected: bool = False

    def __post_init__(self) -> None:
        """检查 JSON 是否为对象、任务状态与结果是否配套、阻塞是否有原因。结果的业务含义由应用检查。"""
        validate_message_text(self.content_text, "tool_result_text_invalid")
        if type(self.rejected) is not bool or (self.reason is not None and not isinstance(self.reason, str)):
            raise ValueError("tool_result_metadata_invalid")
        read_json_object(self.record_json)
        if self.response_context_json is not None:
            read_json_object(self.response_context_json)
            if self.outcome is not None:
                raise ValueError("response_preparation_cannot_finish_job")
        if self.outcome is not None and (
            not isinstance(self.outcome, JobStatus)
            or self.outcome not in {JobStatus.COMPLETED, JobStatus.WAITING_INPUT, JobStatus.BLOCKED}
        ):
            raise ValueError("tool_result_outcome_invalid")
        if (self.outcome is JobStatus.BLOCKED) != (self.reason is not None):
            raise ValueError("tool_result_reason_invalid")
        if (self.outcome is None) != (self.outcome_json is None):
            raise ValueError("tool_result_outcome_missing")
        if self.outcome_json is not None:
            read_json_object(self.outcome_json)


def attempt_reference(execution_ref: str, attempts: int) -> str:
    """用同一规则生成尝试标识，确保登记、事后核实和读取历史时都能找到同一次尝试。"""
    return execution_ref + "_" + str(attempts)


@dataclass(frozen=True, slots=True)
class CallRecord:
    """将一次调用的多次尝试归到同一个执行标识下。已有回执可直接复用，结果仍未知时默认暂停。"""

    call: ToolCall
    operation_id: str | None = None
    retry_safe: bool = False
    result: ToolResult | None = None
    attempts: int = 0
    execution_ref: str | None = None
    absent_through: int = 0

    def __post_init__(self) -> None:
        """操作确定后才能登记尝试。absent_through 表示截至哪一次尝试已确认没有生效。"""
        if type(self.call) is not ToolCall or (self.result is not None and type(self.result) is not ToolResult):
            raise ValueError("runtime_call_invalid")
        if self.operation_id is not None and (not isinstance(self.operation_id, str) or not self.operation_id.strip()):
            raise ValueError("runtime_call_operation_invalid")
        if type(self.retry_safe) is not bool or (self.retry_safe and self.operation_id is None):
            raise ValueError("runtime_call_retry_invalid")
        if (type(self.attempts) is not int or type(self.absent_through) is not int
                or not 0 <= self.absent_through <= self.attempts
                or (self.attempts and self.operation_id is None)
                or (self.attempts > self.absent_through + 1 and not self.retry_safe)):
            raise ValueError("runtime_call_attempts_invalid")
        if self.attempts == self.absent_through and self.result is not None and not self.result.rejected:
            raise ValueError("runtime_call_not_started")
        if not self.attempts:
            if self.execution_ref is not None:
                raise ValueError("runtime_call_not_started")
        elif not isinstance(self.execution_ref, str) or not self.execution_ref.strip():
            raise ValueError("runtime_call_execution_ref_invalid")

    @property
    def charges(self) -> int:
        """每次登记都占用一次工具调用机会。若本次在登记前就被拒绝，仍需为这次拒绝单独计数。"""
        return self.attempts + int(self.result is not None and self.attempts == self.absent_through)

    @property
    def unresolved(self) -> bool:
        """尚无回执，且至少有一次尝试无法排除已生效的可能。登记本身不能证明服务已收到请求。"""
        return self.result is None and self.attempts > self.absent_through

    @property
    def state(self) -> Literal["pending", "running", "completed"]:
        """调用状态说明回执是否齐全，与任务能否继续运行是两回事。

        有回执就记为 completed，即使业务拒绝了请求。任务已阻塞时，结果未知的调用仍为 running。
        尚未登记，或已确认所有尝试均未生效时，调用为 pending。
        """
        if self.result is not None:
            return "completed"
        return "running" if self.unresolved else "pending"

    @property
    def reference(self) -> str:
        """重试和查询服务都沿用首次登记的执行标识，让服务能识别出同一项操作。"""
        if self.execution_ref is None:
            raise ValueError("runtime_call_execution_ref_invalid")
        return self.execution_ref

    @property
    def attempt_ref(self) -> str:
        """将核实结论限定在这一次尝试。再次登记会递增序号，避免把旧结论用于新请求。"""
        return attempt_reference(self.reference, self.attempts)


@dataclass(frozen=True, slots=True)
class RuntimeJob:
    """保存单个任务的目标、角色、对话和执行进度，通过父任务标识将它接入任务树。"""

    job_ref: str
    goal: str
    messages: tuple[ModelMessage, ...]
    parent_ref: str | None = None
    created_by_call_ref: str | None = None
    depth: int = 0
    role: str = "coordinator"
    status: JobStatus = JobStatus.RUNNING
    calls: tuple[CallRecord, ...] = ()
    model_inflight: bool = False
    incomplete_output: bool = False
    outcome_json: str | None = field(default=None, repr=False)
    reason: str | None = None
    response_context_json: str | None = field(default=None, repr=False)
    initial_message_count: int = 0
    required_message_indices: tuple[int, ...] = ()
    folded_message_indices: tuple[int, ...] = ()
    omitted_message_indices: tuple[int, ...] = ()
    correcting_response: bool = False

    def __post_init__(self) -> None:
        """确认任务身份、消息、调用记录和结果彼此一致，再允许引擎从这里继续。"""
        if (any(not isinstance(value, str) or not value.strip() for value in (self.job_ref, self.goal, self.role))
                or type(self.depth) is not int or self.depth < 0 or not isinstance(self.status, JobStatus)):
            raise ValueError("runtime_job_invalid")
        if (type(self.messages) is not tuple or not self.messages or type(self.calls) is not tuple
                or any(type(message) is not ModelMessage for message in self.messages)
                or any(type(record) is not CallRecord for record in self.calls)):
            raise ValueError("runtime_job_history_invalid")
        if (any(type(flag) is not bool for flag in (self.model_inflight, self.incomplete_output, self.correcting_response))
                or (self.reason is not None and not isinstance(self.reason, str))):
            raise ValueError("runtime_job_metadata_invalid")
        if type(self.initial_message_count) is not int:
            raise ValueError("runtime_initial_messages_invalid")
        if self.initial_message_count == 0:
            object.__setattr__(self, "initial_message_count", len(self.messages))
        if not 0 < self.initial_message_count <= len(self.messages):
            raise ValueError("runtime_initial_messages_invalid")
        # 应用可以指定必须保留原文的初始消息。独立任务默认保留最后一条初始消息。
        if type(self.required_message_indices) is not tuple or any(
                type(index) is not int for index in self.required_message_indices):
            raise ValueError("runtime_required_messages_invalid")
        if not self.required_message_indices:
            object.__setattr__(self, "required_message_indices", (self.initial_message_count - 1,))
        if (self.required_message_indices != tuple(sorted(set(self.required_message_indices)))
                or any(not 0 <= index < self.initial_message_count for index in self.required_message_indices)):
            raise ValueError("runtime_required_messages_invalid")
        for indices in (self.folded_message_indices, self.omitted_message_indices):
            if (type(indices) is not tuple or any(type(index) is not int for index in indices)
                    or indices != tuple(sorted(set(indices)))
                    or any(not 0 <= index < len(self.messages) or index in self.required_message_indices
                           or self.messages[index].role is MessageRole.SYSTEM for index in indices)):
                raise ValueError("runtime_projected_messages_invalid")
        if set(self.folded_message_indices) & set(self.omitted_message_indices):
            raise ValueError("runtime_projected_messages_overlap")
        if (self.parent_ref is None) != (self.depth == 0):
            raise ValueError("runtime_parent_invalid")
        if self.parent_ref is not None:
            if any(not isinstance(ref, str) or not ref.strip() for ref in (self.parent_ref, self.created_by_call_ref)):
                raise ValueError("runtime_child_origin_missing")
        elif self.created_by_call_ref is not None:
            raise ValueError("runtime_root_origin_invalid")
        if self.calls:
            if self.model_inflight:
                raise ValueError("runtime_call_plan_invalid")
            self._validate_batch()
        # 核实或读取回执时未必再调用模型。因此在任务创建或更新时检查完整历史，其他任务提交时无需重复扫描。
        pending = frozenset(item.call.call_ref for item in self.calls if item.result is None)
        model_message_groups(self.messages, pending_refs=pending)
        if self.response_context_json is not None:
            read_json_object(self.response_context_json)
        if self.outcome_json is not None:
            read_json_object(self.outcome_json)
        if self.status in {JobStatus.COMPLETED, JobStatus.WAITING_INPUT} and self.outcome_json is None:
            raise ValueError("runtime_outcome_missing")

    def _validate_batch(self) -> None:
        """按顺序核对助手计划和调用记录，确保每项已完成的调用恰好有一条匹配的回执。"""
        replies = {}
        stopped = False
        for record in self.calls:
            if stopped and record.charges:
                raise ValueError("runtime_call_out_of_order")
            if (result := record.result) is None:
                stopped = True
                continue
            replies[record.call.call_ref] = (record.call.tool_ref, result.content_text)
            if result.outcome is not None:
                stopped = True
                if (self.status, self.outcome_json, self.reason) != (result.outcome, result.outcome_json, result.reason):
                    raise ValueError("runtime_call_outcome_invalid")
        start = len(self.messages) - len(replies) - 1
        if (start < self.initial_message_count
                or self.messages[start].tool_calls != tuple(record.call for record in self.calls)):
            raise ValueError("runtime_call_plan_invalid")
        for message in self.messages[start + 1:]:
            if (message.tool_call_ref is None
                    or replies.pop(message.tool_call_ref, None) != (message.tool_ref, message.content_text)):
                raise ValueError("runtime_call_reply_invalid")

    @property
    def pending_call(self) -> CallRecord | None:
        """返回计划中第一项缺少回执的调用，防止后续操作越过仍未确认的步骤。"""
        return next((record for record in self.calls if record.result is None), None)

    @property
    def blocked_call(self) -> CallRecord | None:
        """返回因结果未知而阻塞的那次尝试。

        进程可能在登记后立即退出，来不及把任务标为阻塞。此时这里返回 None，
        核实过期写入时还要用 unconfirmed_call 检查仍显示为运行中的任务。
        """
        if self.status is not JobStatus.BLOCKED or self.reason != TOOL_RESULT_UNKNOWN:
            return None
        record = self.pending_call
        return record if record is not None and record.unresolved else None

    def record_for(self, call: ToolCall) -> CallRecord:
        """用本轮计划中的原调用查找记录，取得执行标识、重试策略和尝试序号。"""
        for record in self.calls:
            if record.call == call:
                return record
        raise ValueError("runtime_call_not_found")


@dataclass(frozen=True, slots=True)
class RuntimeSnapshot:
    """一次提交保存整棵任务树及其共享计数，避免恢复子任务时重复分配调用次数。"""

    root_ref: str
    deadline_unix: float
    limits: RuntimeLimits
    jobs: tuple[RuntimeJob, ...]
    model_calls: int = 0
    tool_calls: int = 0
    delegations: int = 0
    host_operation: bool = False

    def __post_init__(self) -> None:
        """确保所有子任务都能追溯到同一个根任务，并且计入同一份执行预算。"""
        if (not isinstance(self.root_ref, str) or type(self.limits) is not RuntimeLimits
                or type(self.jobs) is not tuple or any(type(job) is not RuntimeJob for job in self.jobs)):
            raise ValueError("runtime_snapshot_invalid")
        by_ref = {job.job_ref: job for job in self.jobs}
        if (isinstance(self.deadline_unix, bool) or not isinstance(self.deadline_unix, int | float)
                or not isfinite(self.deadline_unix) or self.deadline_unix <= 0):
            raise ValueError("runtime_deadline_invalid")
        if len(by_ref) != len(self.jobs) or self.root_ref not in by_ref:
            raise ValueError("runtime_jobs_invalid")
        root = by_ref[self.root_ref]
        if root.parent_ref is not None:
            raise ValueError("runtime_root_invalid")
        if type(self.host_operation) is not bool:
            raise ValueError("runtime_snapshot_invalid")
        if self.host_operation:
            self._validate_host_operation(root)
        if sum(job.parent_ref is not None and job.status is JobStatus.RUNNING for job in self.jobs
               ) > self.limits.active_children:
            raise ValueError("runtime_active_children_exceeded")
        origins = set()
        for job in self.jobs:
            if job.job_ref == self.root_ref:
                continue
            origin = job.parent_ref, job.created_by_call_ref
            if origin in origins:
                raise ValueError("runtime_child_origin_duplicate")
            origins.add(origin)
            parent = by_ref.get(job.parent_ref or "")
            if parent is None or job.depth != parent.depth + 1 or job.depth > self.limits.delegation_depth:
                raise ValueError("runtime_job_parent_invalid")
            if job.status is JobStatus.RUNNING and parent.status is not JobStatus.RUNNING:
                raise ValueError("runtime_active_job_parent_closed")
        for used, maximum in ((self.model_calls, self.limits.model_calls),
                              (self.tool_calls, self.limits.tool_calls), (self.delegations, self.limits.delegations)):
            if type(used) is not int or not 0 <= used <= maximum:
                raise ValueError("runtime_budget_invalid")
        # 模型任务只保留当前批次的调用记录。单项操作始终只有一批，因此可以精确核对全部调用次数。
        charges = sum(r.charges for job in self.jobs for r in job.calls)
        if (self.delegations != len(origins) or sum(job.model_inflight for job in self.jobs) > self.model_calls
                or charges > self.tool_calls or (self.host_operation and charges != self.tool_calls)):
            raise ValueError("runtime_budget_inconsistent")

    def _validate_host_operation(self, root: RuntimeJob) -> None:
        """单项操作没有后续模型轮次，工具回执与任务结束状态必须在同一次提交中保存。"""
        if (len(self.jobs) != 1 or self.model_calls or root.model_inflight or root.incomplete_output
                or root.correcting_response or root.response_context_json is not None or len(root.calls) != 1):
            raise ValueError("single_host_operation_required")
        record, = root.calls
        result = record.result
        if len(root.messages) != root.initial_message_count + 1 + int(result is not None):
            raise ValueError("single_host_operation_required")
        if root.status is JobStatus.COMPLETED:
            if result is None or result.rejected or result.outcome is not JobStatus.COMPLETED:
                raise ValueError("host_receipt_invalid")
        elif root.outcome_json is not None or (result is not None and not result.rejected):
            raise ValueError("host_receipt_invalid")
        if root.status is JobStatus.RUNNING and root.reason is not None:
            raise ValueError("host_operation_state_invalid")
        needs_verification = record.unresolved and root.status is not JobStatus.RUNNING
        if (root.reason == TOOL_RESULT_UNKNOWN or needs_verification) and root.blocked_call is None:
            raise ValueError("host_operation_state_invalid")

    def job(self, reference: str) -> RuntimeJob:
        """按持久化的任务标识查找根任务或子任务，查找范围限于当前任务树。"""
        return next(job for job in self.jobs if job.job_ref == reference)


@dataclass(frozen=True, slots=True)
class RuntimeEvent:
    """随快照写入日志的内部事件。对外报告进度时只应提取标识、状态和必要说明。"""

    kind: str
    job_ref: str
    call_ref: str | None = None
    payload_json: str = field(default="{}", repr=False)
