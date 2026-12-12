"""新任务在受理时确定截止时间和共享额度，恢复时使用已保存的快照。"""

from dataclasses import dataclass, field
from time import time

from dawnray_runtime.native_model import MessageRole, ModelMessage
from dawnray_runtime.state import RuntimeJob, RuntimeLimits, RuntimeSnapshot


@dataclass(frozen=True, slots=True)
class RuntimeConfiguration:
    """一次执行可使用的总时长、模型轮次、工具次数及委派额度。"""

    timeout_seconds: int = 3600
    limits: RuntimeLimits = field(default_factory=RuntimeLimits)

    def __post_init__(self) -> None:
        if type(self.timeout_seconds) is not int or self.timeout_seconds < 1:
            raise ValueError("runtime_timeout_invalid")
        if not isinstance(self.limits, RuntimeLimits):
            raise TypeError("runtime_limits_invalid")

    def start(self, job_ref: str, goal: str) -> RuntimeSnapshot:
        """从单条用户消息创建新任务。调用方为每个独立任务选择唯一标识。"""
        message = ModelMessage(role=MessageRole.USER, content_text=goal)
        root = RuntimeJob(job_ref, goal, (message,))
        return RuntimeSnapshot(job_ref, time() + self.timeout_seconds, self.limits, (root,))
