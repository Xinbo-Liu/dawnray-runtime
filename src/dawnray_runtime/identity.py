"""单操作执行与读取共用的业务身份。持久化键和工具意图分别校验。"""

from dataclasses import dataclass, field
from hashlib import sha256

from dawnray_runtime.native_model import ToolCall
from dawnray_runtime.state import RuntimeJob, RuntimeSnapshot
from dawnray_runtime.strict_json import dumps_canonical_json, loads_strict_json


@dataclass(frozen=True, slots=True, kw_only=True)
class OperationTarget:
    """宿主为同一业务动作提供稳定作用域、键及原始参数。"""

    scope: str = field(repr=False)
    key: str = field(repr=False)
    tool: str
    arguments: dict[str, object] = field(repr=False)

    def bind(self) -> tuple[str, ToolCall]:
        """沿用单操作根标识的编码，将当前参数固定为规范 JSON。"""
        if not all(isinstance(value, str) and value.strip() for value in (self.scope, self.key)):
            raise ValueError("operation_identity_required")
        encoded = dumps_canonical_json(self.arguments)
        if type(self.arguments) is not dict or loads_strict_json(encoded) != self.arguments:
            raise ValueError("json_object_required")
        root = "operation_" + sha256(dumps_canonical_json([self.scope, self.key]).encode()).hexdigest()
        return root, ToolCall(call_ref=self.key, tool_ref=self.tool, arguments_json=encoded)

    def check_arguments(self, call: ToolCall) -> None:
        """宿主回调可能持有可变实参，核权后须复核原始意图。"""
        if dumps_canonical_json(self.arguments) != call.arguments_json:
            raise ValueError("operation_arguments_changed")


def operation_job(snapshot: RuntimeSnapshot, call: ToolCall) -> RuntimeJob:
    """只返回与预期工具、调用编号和参数完全相符的单操作任务。"""
    job = snapshot.job(snapshot.root_ref)
    if not snapshot.host_operation or job.calls[0].call != call:
        raise ValueError("operation_identity_conflict")
    return job
