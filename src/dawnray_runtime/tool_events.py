"""为工具事件保留执行身份。只读投影不包含工具实参、模型正文、业务键或领域回执。"""

from dataclasses import asdict, dataclass
from enum import StrEnum

from dawnray_runtime.native_model import ToolCall
from dawnray_runtime.state import CallRecord, RuntimeEvent, attempt_reference
from dawnray_runtime.strict_json import dumps_canonical_json, loads_strict_json

_FORMAT = "dawnray.tool.v1"


class ToolEventKind(StrEnum):
    """工具提交使用的事件名，兼作历史查询的精确筛选范围。"""

    STARTED = "tool_started"
    REJECTED = "tool_rejected"
    NOT_DISPATCHED = "tool_not_dispatched"
    BLOCKED = "job_blocked"
    COMPLETED = "tool_completed"
    RECONCILED = "tool_reconciled"
    NOT_APPLIED = "tool_not_applied"


@dataclass(frozen=True, slots=True)
class ToolAttempt:
    """登记次数不代表服务收到请求。登记前的拒绝没有本次尝试标识。"""

    tool_ref: str
    operation_id: str | None
    execution_ref: str | None
    attempt_ref: str | None
    attempts: int
    absent_through: int
    rejected: bool

    def __post_init__(self) -> None:
        """历史只接受自洽的身份和计数，不从回执正文猜测缺少的字段。"""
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
    """从调用记录投影本次尝试。登记前拒绝只保留此前尝试的计数和执行标识。"""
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
    """按事件区分准入拒绝、已确认未执行和处理器返回的业务拒绝。"""
    uncovered = attempt.attempts - attempt.absent_through
    if kind is ToolEventKind.REJECTED:
        # 登记前没有本次编号。登记后若还有更早的未决尝试，引擎只能阻塞。
        expected = 0 if attempt.attempt_ref is None else 1
        if not attempt.rejected or uncovered != expected:
            raise ValueError("invalid_tool_event")
        return
    if attempt.attempt_ref is None or (attempt.rejected and kind is not ToolEventKind.COMPLETED):
        raise ValueError("invalid_tool_event")
    if (uncovered == 0) != (kind in {ToolEventKind.NOT_APPLIED, ToolEventKind.NOT_DISPATCHED}):
        raise ValueError("invalid_tool_event")


def read_attempt(event: RuntimeEvent, operation: CallRecord | None = None) -> ToolAttempt | None:
    """核对行标识、事件内容和单操作快照。旧对象没有元数据，不能从业务字段推算身份。"""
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
        # 单操作的回执固定在最后一次尝试上。较早的事件可有不同计数，但执行身份不变。
        if terminal:
            if attempt != _attempt(kind, operation):
                raise ValueError("invalid_tool_event")
        elif (attempt.tool_ref != operation.call.tool_ref or attempt.operation_id != operation.operation_id
              or attempt.attempts > operation.attempts or attempt.absent_through > operation.absent_through
              or attempt.execution_ref != operation.execution_ref):
            raise ValueError("invalid_tool_event")
    if kind is ToolEventKind.STARTED:
        call = ToolCall(**payload[2])
        # 登记必须保存全部原始字段，不能用构造参数的默认值补齐残缺的调用。
        if (asdict(call) != payload[2] or call.call_ref != event.call_ref or call.tool_ref != attempt.tool_ref
                or (operation is not None and call != operation.call)):
            raise ValueError("invalid_tool_event")
    return attempt
