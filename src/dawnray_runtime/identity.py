"""先按业务键找到原操作，再核对工具和参数。执行与查询使用同一规则，避免把误用旧键当成新请求。"""

from dataclasses import dataclass, field
from hashlib import sha256

from dawnray_runtime.native_model import ToolCall
from dawnray_runtime.state import RuntimeJob, RuntimeSnapshot
from dawnray_runtime.strict_json import dumps_canonical_json, loads_strict_json


@dataclass(frozen=True, slots=True, kw_only=True)
class OperationTarget:
    """应用用作用域和键标识一次业务操作，并提供原来的工具名和参数以供核对。"""

    scope: str = field(repr=False)
    key: str = field(repr=False)
    tool: str
    arguments: dict[str, object] = field(repr=False)

    def bind(self) -> tuple[str, ToolCall]:
        """只用 scope 和 key 定位根任务，另行比对工具名和按统一格式编码的 JSON 参数。

        若把参数也用于定位，同一个键换了参数就会创建新操作，原本应当报告的冲突也会被掩盖。
        """
        if not all(isinstance(value, str) and value.strip() for value in (self.scope, self.key)):
            raise ValueError("operation_identity_required")
        encoded = dumps_canonical_json(self.arguments)
        if type(self.arguments) is not dict or loads_strict_json(encoded) != self.arguments:
            raise ValueError("json_object_required")
        root = "operation_" + sha256(dumps_canonical_json([self.scope, self.key]).encode()).hexdigest()
        return root, ToolCall(call_ref=self.key, tool_ref=self.tool, arguments_json=encoded)

    def check_arguments(self, call: ToolCall) -> None:
        """应用回调可能改动传入的参数对象。权限检查结束后，再与原调用比对一次。"""
        if dumps_canonical_json(self.arguments) != call.arguments_json:
            raise ValueError("operation_arguments_changed")


def operation_job(snapshot: RuntimeSnapshot, call: ToolCall) -> RuntimeJob:
    """只返回与预期工具、调用编号和参数完全相符的单操作任务。"""
    job = snapshot.job(snapshot.root_ref)
    if not snapshot.host_operation or job.calls[0].call != call:
        raise ValueError("operation_identity_conflict")
    return job
