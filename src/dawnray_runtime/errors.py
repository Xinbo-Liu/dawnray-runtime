"""区分任务中断、模型请求派发前的拒绝和派发后的响应错误。"""

from dawnray_runtime.native_model import ModelInputCapacity


class RuntimeBudgetExhausted(RuntimeError):
    """只由原受理资源额度或绝对截止触发。"""


class RuntimeJobClosed(RuntimeError):
    """当前任务或其根任务已经终止。迟到结果不能重新取得执行权。"""


class RuntimeExecutionInterrupted(Exception):
    """注入端口判定整个根执行必须停止。子任务不能将它降为局部失败。"""


class ModelUnavailable(RuntimeError):
    """真实模型已派发，但未取得可采用的结果。"""


class ModelResponseInvalid(ModelUnavailable):
    """提供方已经明确拒绝本次响应，未采用正文或工具调用。"""

    reason = "model_response_invalid"


class ModelNotDispatched(RuntimeError):
    """调用在派发前被配置、材料或资源准入阻断。"""


class ModelRequestChanged(ModelNotDispatched):
    """已组装的请求不再适用且未发出，可按当前事实重新投影。"""


class ModelInputPrecheckFailed(ModelNotDispatched):
    """提供方明确确认输入预检失败且尚未派发生成，允许闭合已登记的调用。"""


class ModelInputTooLarge(ValueError):
    """实际模型输入超过受理路由容量，不能隐式丢失工具结果。"""

    def __init__(self, reason: str, *, capacity: ModelInputCapacity | None = None) -> None:
        """只有生成前实测超限携带容量，协议字节超限仍保持原拒绝语义。"""
        super().__init__(reason)
        self.capacity = capacity
