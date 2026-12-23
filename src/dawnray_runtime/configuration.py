"""新任务在受理时确定截止时间和可用次数。恢复时沿用快照中的进度，防止重启重置这些限制。"""

from dataclasses import dataclass, field
from time import time

from dawnray_runtime.native_model import MessageRole, ModelMessage
from dawnray_runtime.state import RuntimeJob, RuntimeLimits, RuntimeSnapshot


@dataclass(frozen=True, slots=True)
class RuntimeConfiguration:
    """限制整棵任务树能运行多久、可以调用多少次模型和工具，以及如何委派子任务。"""

    timeout_seconds: int = 3600
    limits: RuntimeLimits = field(default_factory=RuntimeLimits)

    def __post_init__(self) -> None:
        """时限必须是正整数秒。显式排除布尔值，避免将 True 解释成一秒。"""
        if type(self.timeout_seconds) is not int or self.timeout_seconds < 1:
            raise ValueError("runtime_timeout_invalid")
        if not isinstance(self.limits, RuntimeLimits):
            raise TypeError("runtime_limits_invalid")

    def start(self, job_ref: str, goal: str) -> RuntimeSnapshot:
        """受理时把时长换算成截止时间。独立任务各用新的 job_ref，恢复旧任务时直接读取原快照。"""
        message = ModelMessage(role=MessageRole.USER, content_text=goal)
        root = RuntimeJob(job_ref, goal, (message,))
        return RuntimeSnapshot(job_ref, time() + self.timeout_seconds, self.limits, (root,))
