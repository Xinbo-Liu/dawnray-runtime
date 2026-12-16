"""模型适配器接口，涵盖请求容量预检与模型轮次生成。"""

from typing import Protocol

from dawnray_runtime.native_model import ModelRequest, ModelTurn


class ModelPort(Protocol):
    """每次调用返回完整的模型轮次，引擎根据其中的工具请求安排派发。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """生成一次模型响应。确认未派发时抛出 ModelNotDispatched，已派发但结果未知时抛出 ModelUnavailable。

        结构化正文不符合请求的 Schema 时抛出 ModelResponseInvalid。引擎负责重试和工具派发。
        """

    def validate_request(self, request: ModelRequest) -> None:
        """检查提供方的容量限制，不消耗调用额度。实测超限时可通过 ModelInputTooLarge 返回容量信息。"""
