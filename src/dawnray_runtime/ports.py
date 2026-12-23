"""模型适配器先检查提供方能否接收请求，再负责生成回复。这样，预检失败不会用掉一次模型调用。"""

from typing import Protocol

from dawnray_runtime.native_model import ModelRequest, ModelTurn


class ModelPort(Protocol):
    """每次返回完整的助手消息。引擎据此安排工具调用，适配器无需自行执行工具。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """生成一轮回复。确认请求未发出时抛出 ModelNotDispatched，已发出却无法确认结果时
        抛出 ModelUnavailable。引擎据此判断能否重试，并负责执行工具。

        生成的结构化正文不符合请求指定的 Schema 时，抛出 ModelResponseInvalid。
        """

    def validate_request(self, request: ModelRequest) -> None:
        """预检不计入调用次数。若实测输入超限，可通过 ModelInputTooLarge 提供容量数据，帮助引擎压缩请求。"""
