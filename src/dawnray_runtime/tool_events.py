"""将尝试信息与业务回执分开保存。查询历史时只返回追查调用所需的标识和计数，避免暴露参数、模型正文、业务键或回执。"""

from dataclasses import asdict, dataclass
from enum import StrEnum

from dawnray_runtime.native_model import ToolCall
from dawnray_runtime.state import CallRecord, RuntimeEvent, attempt_reference
from dawnray_runtime.strict_json import dumps_canonical_json, loads_strict_json

_FORMAT = "dawnray.tool.v1"


class ToolEventKind(StrEnum):
    """写入日志和查询历史使用同一组事件名，以免误把其他任务事件当成工具调用。"""

    STARTED = "tool_started"
    REJECTED = "tool_rejected"
    NOT_DISPATCHED = "tool_not_dispatched"
    BLOCKED = "job_blocked"
    COMPLETED = "tool_completed"
    RECONCILED = "tool_reconciled"
    NOT_APPLIED = "tool_not_applied"


@dataclass(frozen=True, slots=True)
class ToolAttempt:
    """记录引擎登记了几次尝试。服务未必收到这些请求，登记前被拒绝的调用也没有新的尝试标识。"""

    tool_ref: str
    operation_id: str | None
    execution_ref: str | None
    attempt_ref: str | None
    attempts: int
    absent_through: int
    rejected: bool

    def __post_init__(self) -> None:
        """检查标识和计数能否相互印证。缺失的字段不能靠业务回执推测。"""
        for value in (self.tool_ref, self.operation_id, self.execution_ref, self.attempt_ref):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError("invalid_tool_event")
        if (not self.tool_ref or type(self.rejected) is not bool or type(self.attempts) is not int
                or type(self.absent_through) is not int or not 0 <= self.absent_through <= self.attempts
                or bool(self.attempts) != bool(self.execution_ref)
                or (self.attempts and not self.operation_id)):
            raise ValueError("invalid_tool_event")
        if self.attempt_ref is not None and (
                not self.execution_ref or self.attempt_ref != attempt_reference(self.execution_ref, self.attempts)):
            raise ValueError("invalid_tool_event")


def _attempt(kind: ToolEventKind, record: CallRecord) -> ToolAttempt:
    """从调用记录提取这次尝试的信息。登记前被拒绝时只沿用此前的计数和执行标识。"""
    before_start = kind is ToolEventKind.REJECTED and record.attempts == record.absent_through
    return ToolAttempt(record.call.tool_ref, record.operation_id, record.execution_ref,
                       None if before_start else record.attempt_ref, record.attempts,
                       record.absent_through, record.result is not None and record.result.rejected)


def tool_event(kind: ToolEventKind, job_ref: str, record: CallRecord) -> RuntimeEvent:
    """原样嵌入 ToolResult 已校验的 JSON 对象，避免二次编码改变回执中的数值。"""
    attempt = _attempt(kind, record)
    result = record.result
    original = result.record_json if result is not None else "{}"
    if kind is ToolEventKind.STARTED:
        original = dumps_canonical_json(asdict(record.call))
    payload = f'["{_FORMAT}",{dumps_canonical_json(asdict(attempt))},{original}]'
    return RuntimeEvent(kind.value, job_ref, record.call.call_ref, payload)


def _check_transition(kind: ToolEventKind, attempt: ToolAttempt) -> None:
    """区分执行前被拒绝、已确认没有执行，以及处理器执行后返回的业务拒绝。"""
    uncovered = attempt.attempts - attempt.absent_through
    if kind is ToolEventKind.REJECTED:
        # 登记前没有本次尝试编号。若更早的请求仍有可能生效，引擎只能阻塞，不能用本次拒绝替它作结。
        expected = 0 if attempt.attempt_ref is None else 1
        if not attempt.rejected or uncovered != expected:
            raise ValueError("invalid_tool_event")
        return
    if attempt.attempt_ref is None or (attempt.rejected and kind is not ToolEventKind.COMPLETED):
        raise ValueError("invalid_tool_event")
    if (uncovered == 0) != (kind in {ToolEventKind.NOT_APPLIED, ToolEventKind.NOT_DISPATCHED}):
        raise ValueError("invalid_tool_event")


def read_attempt(event: RuntimeEvent, operation: CallRecord | None = None) -> ToolAttempt | None:
    """将事件内容与所在行的标识核对。对于单项操作还要比对快照。旧记录缺少标识时不能根据业务字段推算。"""
    kind = ToolEventKind(event.kind)
    payload = loads_strict_json(event.payload_json)
    if kind is ToolEventKind.BLOCKED and event.call_ref is None and isinstance(payload, dict):
        return None  # 任务也可能因模型结果未知等原因阻塞。
    if not isinstance(event.call_ref, str) or not event.call_ref.strip():
        raise ValueError("invalid_tool_event")
    terminal = kind in {ToolEventKind.COMPLETED, ToolEventKind.RECONCILED, ToolEventKind.REJECTED}
    if operation is not None and (event.call_ref != operation.call.call_ref or (terminal and operation.result is None)):
        raise ValueError("invalid_tool_event")
    if isinstance(payload, dict):
        return None
    if (not isinstance(payload, list) or len(payload) != 3 or payload[0] != _FORMAT
            or not isinstance(payload[1], dict) or not isinstance(payload[2], dict)):
        raise ValueError("invalid_tool_event")
    attempt = ToolAttempt(**payload[1])
    _check_transition(kind, attempt)
    if operation is not None:
        # 单项操作的回执对应最后一次尝试。更早事件中的计数可能不同，但执行标识必须相同。
        if terminal:
            if attempt != _attempt(kind, operation):
                raise ValueError("invalid_tool_event")
        elif (attempt.tool_ref != operation.call.tool_ref or attempt.operation_id != operation.operation_id
              or attempt.attempts > operation.attempts or attempt.absent_through > operation.absent_through
              or attempt.execution_ref != operation.execution_ref):
            raise ValueError("invalid_tool_event")
    if kind is ToolEventKind.STARTED:
        call = ToolCall(**payload[2])
        # 登记时必须保存调用的全部原始字段。不能用构造函数的默认值补齐损坏的记录。
        if (asdict(call) != payload[2] or call.call_ref != event.call_ref or call.tool_ref != attempt.tool_ref
                or (operation is not None and call != operation.call)):
            raise ValueError("invalid_tool_event")
    return attempt
