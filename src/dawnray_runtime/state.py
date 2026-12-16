"""原生执行的私有耐久快照。每个子任务拥有目标、消息、调用和生命周期。"""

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
    """核心生命周期。应用负责将根任务状态投影到公开合同。"""

    RUNNING = "running"
    COMPLETED = "completed"
    WAITING_INPUT = "waiting_input"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class RuntimeLimits:
    """父子任务共享调用和并发额度，深度与并发可由宿主按需设置。"""

    model_calls: int = 96
    tool_calls: int = 192
    delegations: int = 4
    delegation_depth: int = 2
    active_children: int = 2
    input_bytes: int = 262144

    def __post_init__(self) -> None:
        """配置只接受有限正整数，委派额度允许关闭。"""
        for value in (self.model_calls, self.tool_calls, self.active_children, self.input_bytes):
            if type(value) is not int or value <= 0:
                raise ValueError("runtime_limit_invalid")
        if type(self.delegations) is not int or self.delegations < 0:
            raise ValueError("runtime_delegation_limit_invalid")
        if type(self.delegation_depth) is not int or self.delegation_depth < 0:
            raise ValueError("runtime_delegation_depth_invalid")


@dataclass(frozen=True, slots=True)
class ToolResult:
    """分开保存模型反馈和领域回执。拒绝可能来自准入检查或处理器，不能据此断定请求未派发。"""

    content_text: str
    record_json: str = field(default="{}", repr=False)
    outcome: JobStatus | None = None
    outcome_json: str | None = field(default=None, repr=False)
    reason: str | None = None
    response_context_json: str | None = field(default=None, repr=False)
    rejected: bool = False

    def __post_init__(self) -> None:
        """校验 JSON 对象形状、状态与结果的配对及阻断原因。内容语义由业务端口负责。"""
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
    """同一规则用于登记、核实与校验历史中的尝试标识。"""
    return execution_ref + "_" + str(attempts)


@dataclass(frozen=True, slots=True)
class CallRecord:
    """记录工具调用的操作、执行标识和尝试次数。已确认的回执可以复用，未决调用默认暂停。"""

    call: ToolCall
    operation_id: str | None = None
    retry_safe: bool = False
    result: ToolResult | None = None
    attempts: int = 0
    execution_ref: str | None = None
    absent_through: int = 0

    def __post_init__(self) -> None:
        """只有绑定操作后才能登记尝试。absent_through 表示已确认未执行的最后一次尝试序号。"""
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
        """每次登记消耗一份工具额度。登记前直接拒绝的请求也消耗一份。"""
        return self.attempts + int(self.result is not None and self.attempts == self.absent_through)

    @property
    def unresolved(self) -> bool:
        """已登记但尚无回执，且缺少覆盖全部尝试的未执行证明。登记本身不能证明服务已收到请求。"""
        return self.result is None and self.attempts > self.absent_through

    @property
    def state(self) -> Literal["pending", "running", "completed"]:
        """按已登记的尝试和回执推导状态。恢复时 running 表示结果尚未确认。"""
        if self.result is not None:
            return "completed"
        return "running" if self.unresolved else "pending"

    @property
    def reference(self) -> str:
        """同一调用的重试和外部回查共用首次登记的执行标识。"""
        if self.execution_ref is None:
            raise ValueError("runtime_call_execution_ref_invalid")
        return self.execution_ref

    @property
    def attempt_ref(self) -> str:
        """为本次尝试绑定核实证据。每次重新登记都会递增序号，不能沿用上次的结论。"""
        return attempt_reference(self.reference, self.attempts)


@dataclass(frozen=True, slots=True)
class RuntimeJob:
    """运行任务的目标、角色、父子关系、消息与执行状态。"""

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
        """核对任务身份、消息投影、调用记录与终态，校验生成上下文和结果。"""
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
        # 注入端口明确指定不可折叠的初始正文。普通独立目标默认保留最后一条初始消息。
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
        # 核实和交付回执都可能绕过模型请求。按任务验证完整历史，其他任务提交时无需再扫描。
        pending = frozenset(item.call.call_ref for item in self.calls if item.result is None)
        model_message_groups(self.messages, pending_refs=pending)
        if self.response_context_json is not None:
            read_json_object(self.response_context_json)
        if self.outcome_json is not None:
            read_json_object(self.outcome_json)
        if self.status in {JobStatus.COMPLETED, JobStatus.WAITING_INPUT} and self.outcome_json is None:
            raise ValueError("runtime_outcome_missing")

    def _validate_batch(self) -> None:
        """派发记录须逐项匹配当前助手计划，已完成项按调用身份对应一条回执。"""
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
        """按计划顺序取首项没有回执的调用，后续调用不得越过它。"""
        return next((record for record in self.calls if record.result is None), None)

    @property
    def blocked_call(self) -> CallRecord | None:
        """仅返回因结果未知而阻塞的未决调用，供宿主按本次尝试核实。"""
        if self.status is not JobStatus.BLOCKED or self.reason != TOOL_RESULT_UNKNOWN:
            return None
        record = self.pending_call
        return record if record is not None and record.unresolved else None

    def record_for(self, call: ToolCall) -> CallRecord:
        """按本批次的原调用读取执行标识、重试资格与尝试序号。"""
        for record in self.calls:
            if record.call == call:
                return record
        raise ValueError("runtime_call_not_found")


@dataclass(frozen=True, slots=True)
class RuntimeSnapshot:
    """同一个根租约下原子采用的任务集合与共享账本，重启不重新发放额度。"""

    root_ref: str
    deadline_unix: float
    limits: RuntimeLimits
    jobs: tuple[RuntimeJob, ...]
    model_calls: int = 0
    tool_calls: int = 0
    delegations: int = 0
    host_operation: bool = False

    def __post_init__(self) -> None:
        """核对父子闭包、共享预算和唯一根任务，不接受脱离根账本的子任务。"""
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
        # 原生任务只保留当前批次的调用记录。单项宿主操作没有其他批次，额度必须逐次相符。
        charges = sum(r.charges for job in self.jobs for r in job.calls)
        if (self.delegations != len(origins) or sum(job.model_inflight for job in self.jobs) > self.model_calls
                or charges > self.tool_calls or (self.host_operation and charges != self.tool_calls)):
            raise ValueError("runtime_budget_inconsistent")

    def _validate_host_operation(self, root: RuntimeJob) -> None:
        """单项工具没有模型收尾，任务终态与工具回执必须来自同一次提交。"""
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
        """按持久引用读取同一执行树中的根任务或子任务，不能读取其他执行树。"""
        return next(job for job in self.jobs if job.job_ref == reference)


@dataclass(frozen=True, slots=True)
class RuntimeEvent:
    """事务附带的私有日志事件。公开进度只能投影身份、状态和有限描述。"""

    kind: str
    job_ref: str
    call_ref: str | None = None
    payload_json: str = field(default="{}", repr=False)
