"""调用方需要根据失败发生的时点，判断是停止整棵任务树、重新准备请求，还是核实已发出的请求。"""

from dawnray_runtime.native_model import ModelInputCapacity


class RuntimeBudgetExhausted(RuntimeError):
    """可用次数已用完，或任务、限时操作已到期。具体原因见异常消息。"""

    # 只有实际到期的运行时等待才参与先后比较。配额耗尽没有截止时间。
    _deadline: float | None = None


class RuntimeJobClosed(RuntimeError):
    """当前任务或根任务已经结束，迟到的结果不能让它重新运行。"""


class RuntimeExecutionInterrupted(Exception):
    """应用要求整棵任务树停止。即使中断发生在子任务中，也必须通知根任务。"""


class ModelUnavailable(RuntimeError):
    """模型请求已经发出，但没有取得可供任务继续使用的结果。"""


class ModelResponseInvalid(ModelUnavailable):
    """模型回复不符合要求。这一轮的正文和工具调用都不能用于推进任务。"""

    reason = "model_response_invalid"


class ModelNotDispatched(RuntimeError):
    """配置、输入材料或资源未通过检查，模型请求尚未发出。"""


class ModelRequestChanged(ModelNotDispatched):
    """请求尚未发送，构建请求时的条件已经改变。可以按当前状态重新构建。"""


class ModelInputPrecheckFailed(ModelNotDispatched):
    """模型提供方确认输入未通过预检、生成尚未开始。引擎可以据此结束已登记的尝试。"""


class ModelInputTooLarge(ValueError):
    """输入超过所选模型服务的容量限制。调用方应显式处理，避免在截短输入时丢失工具结果。"""

    def __init__(self, reason: str, *, capacity: ModelInputCapacity | None = None) -> None:
        """提供方实测超限时才附上容量信息。仅在本地超过字节上限时没有这项数据。"""
        super().__init__(reason)
        self.capacity = capacity
