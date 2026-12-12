"""模型适配器接口，涵盖请求容量预检与模型轮次生成。"""

from typing import Protocol

from dawnray_runtime.native_model import ModelRequest, ModelTurn


class ModelPort(Protocol):
    """每次调用返回完整的模型轮次，引擎根据其中的工具请求安排派发。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """发起一次模型请求，重试与工具执行由引擎调度。结构化正文与请求的 Schema 不符时抛出 ModelResponseInvalid。"""

    def validate_request(self, request: ModelRequest) -> None:
        """检查提供方的容量限制，不消耗调用额度。实测超限时可通过 ModelInputTooLarge 返回容量信息。"""
