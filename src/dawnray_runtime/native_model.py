"""用统一的消息格式保存模型对话和工具调用，让引擎可以核对每条回复属于哪次请求。各模型的协议细节由适配器处理。"""

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

from dawnray_runtime.strict_json import StrictJsonError, loads_strict_json


def read_json_object(value: str) -> dict[str, object]:
    """将 JSON 对象解析为独立副本，拒绝重复键和非有限数值，避免修改已保存的消息。"""

    result = loads_strict_json(value)
    if not isinstance(result, dict):
        raise StrictJsonError("工具 JSON 必须是对象")
    json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return result


class MessageValidationError(ValueError):
    """消息或工具回执不符合协议。调用方也可以统一按 ValueError 处理。"""


def validate_message_text(text: str, reason: str) -> None:
    """检查正文能否原样保存为 UTF-8。是否允许空正文取决于消息角色。"""
    if not isinstance(text, str):
        raise MessageValidationError(reason)
    text.encode("utf-8")


class MessageRole(StrEnum):
    """用角色区分谁发起了工具调用、谁提供了结果。"""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolCall:
    """同一轮可以请求多个工具。每次调用都有独立的编号和参数，以便将回执配回原请求。"""

    call_ref: str
    tool_ref: str
    arguments_json: str = "{}"

    def __post_init__(self) -> None:
        """接受调用时就固定参数，并确认调用编号和工具名都有值。"""
        if any(not isinstance(value, str) or not value.strip() for value in (self.call_ref, self.tool_ref)):
            raise ValueError("工具调用缺少身份或名称")
        read_json_object(self.arguments_json)


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolDefinition:
    """向模型说明可选工具及参数要求。执行前仍须由应用检查权限。"""

    tool_ref: str
    description: str
    parameters_json: str

    def __post_init__(self) -> None:
        """保存参数 Schema 的固定副本，防止调用期间工具定义被改写。"""
        if any(not isinstance(value, str) or not value.strip() for value in (self.tool_ref, self.description)):
            raise ValueError("工具定义缺少名称或说明")
        read_json_object(self.parameters_json)


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelMessage:
    """保存一条对话消息。接续对话所需的状态只交回对应的模型适配器，不向外部展示。"""

    role: MessageRole
    content_text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_ref: str | None = None
    tool_ref: str | None = None
    continuation_state: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """核对消息内容是否符合角色，防止同一轮重复使用调用编号。助手可以只发起工具调用而不输出正文。"""
        if not isinstance(self.role, MessageRole):
            raise MessageValidationError("模型消息角色或正文类型错误")
        validate_message_text(self.content_text, "模型消息角色或正文类型错误")
        if type(self.tool_calls) is not tuple or any(type(call) is not ToolCall for call in self.tool_calls):
            raise MessageValidationError("模型消息工具调用必须为固定序列")
        if len({call.call_ref for call in self.tool_calls}) != len(self.tool_calls):
            raise MessageValidationError("同一轮工具调用身份重复")
        if self.role is MessageRole.ASSISTANT:
            if self.tool_call_ref is not None or self.tool_ref is not None:
                raise MessageValidationError("助手消息不能冒充工具返回")
            if not self.content_text.strip() and not self.tool_calls:
                raise MessageValidationError("助手消息缺少正文或工具调用")
            if self.continuation_state is not None:
                read_json_object(self.continuation_state)
        elif self.role is MessageRole.TOOL:
            if self.tool_calls or self.continuation_state is not None:
                raise MessageValidationError("工具返回不能发起新调用或持有模型续接状态")
            if any(not isinstance(value, str) or not value.strip()
                   for value in (self.tool_call_ref, self.tool_ref)):
                raise MessageValidationError("工具返回必须绑定原调用身份和名称")
        elif (self.tool_calls or self.tool_call_ref is not None or self.tool_ref is not None
              or self.continuation_state is not None or not self.content_text.strip()):
            raise MessageValidationError("系统或用户消息只能包含有效正文")


def model_message_groups(
    messages: tuple[ModelMessage, ...], *, pending_refs: frozenset[str] = frozenset(),
) -> tuple[tuple[int, ...], ...]:
    """按编号和工具名将调用与回执配对。只有最后一批中明确指定的待处理调用可以没有回执。"""
    pending: dict[str, str] = {}
    seen: set[str] = set()
    groups: list[tuple[int, ...]] = []
    start = 0
    for index, message in enumerate(messages):
        if pending and message.role is not MessageRole.TOOL:
            raise ValueError("新消息不能跨过尚未返回的工具批次")
        if message.role is MessageRole.TOOL:
            if message.tool_call_ref is None or message.tool_ref is None:
                raise ValueError("工具返回缺少原调用身份或名称")
            if pending.pop(message.tool_call_ref, None) != message.tool_ref:
                raise ValueError("工具返回与原调用身份或名称不匹配")
        for call in message.tool_calls:
            if call.call_ref in seen:
                raise ValueError("模型请求重复采用同一工具调用")
            pending[call.call_ref] = call.tool_ref
            seen.add(call.call_ref)
        if not pending:
            groups.append(tuple(range(start, index + 1)))
            start = index + 1
    if pending.keys() != pending_refs:
        raise ValueError("模型调用前必须收齐本轮工具返回")
    return tuple(groups)


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelUsage:
    """记录模型实际报告的输入和输出用量。未报告的字段留空，以免与零用量混淆。"""

    input_tokens: int | None = None
    output_tokens: int | None = None

    def __post_init__(self) -> None:
        """用量不得接受布尔值或负数。"""
        if any(value is not None and (type(value) is not int or value < 0)
               for value in (self.input_tokens, self.output_tokens)):
            raise ValueError("模型用量必须为非负整数或空值")


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelTurn:
    """将本轮完整的助手消息、工具调用和接续对话所需的状态一并交给引擎。"""

    message: ModelMessage
    finish_reason: Literal["stop", "length_limit"] = "stop"
    usage: ModelUsage = field(default_factory=ModelUsage)

    def __post_init__(self) -> None:
        """只有角色为助手且结束原因可识别的回复才能写入执行日志。"""
        if type(self.message) is not ModelMessage or self.message.role is not MessageRole.ASSISTANT:
            raise ValueError("模型轮次必须返回助手消息")
        if self.finish_reason not in {"stop", "length_limit"}:
            raise ValueError("模型轮次结束原因无效")
        if type(self.usage) is not ModelUsage:
            raise ValueError("模型轮次用量类型无效")


@dataclass(frozen=True, slots=True)
class HostToolObservation:
    """把应用提供的观测信息表示为一对工具调用和结果。应用可随任务保存，也可只提供给本轮模型。"""

    tool_ref: str
    content_text: str

    def __post_init__(self) -> None:
        """观测需要工具名和能够编码的正文，才能组成有效的工具结果。"""
        if not isinstance(self.tool_ref, str) or not self.tool_ref.strip():
            raise ValueError("宿主观测缺少工具名称")
        validate_message_text(self.content_text, "宿主观测缺少内容")
        if not self.content_text.strip():
            raise MessageValidationError("宿主观测缺少内容")

    def exchange(self, messages: tuple[ModelMessage, ...], *,
                 prefix: str = "host_observation") -> tuple[ModelMessage, ModelMessage]:
        """为应用观测和引擎反馈分别编号，确保用相同输入重建请求时编号不变。"""
        used = {call.call_ref for message in messages for call in message.tool_calls}
        index = 0
        while (reference := f"{prefix}_{index}") in used:
            index += 1
        call = ToolCall(call_ref=reference, tool_ref=self.tool_ref)
        return (
            ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
            ModelMessage(role=MessageRole.TOOL, content_text=self.content_text,
                         tool_call_ref=reference, tool_ref=self.tool_ref),
        )


def native_request_fields(fields: list[tuple[str, object]]) -> dict[str, object]:
    """计算输入大小和保存请求时使用相同的字段。应用没有提供观测信息时省略该字段。"""
    return {name: value for name, value in fields if name != "host_observation" or value is not None}


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelRequest:
    """引擎按统一 JSON 格式检查完整请求的字节数。适配器再按实际模型协议检查大小和令牌数。"""

    trace_id: str
    messages: tuple[ModelMessage, ...]
    tools: tuple[ToolDefinition, ...] = ()
    max_input_bytes: int = 262144
    host_observation: HostToolObservation | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """确认每个工具结果都有对应的请求，避免恢复时把不同批次的消息拼在一起。"""
        if not self.trace_id or not self.messages or type(self.max_input_bytes) is not int or self.max_input_bytes <= 0:
            raise ValueError("模型请求缺少身份、消息或有效容量")
        if type(self.messages) is not tuple or any(type(message) is not ModelMessage for message in self.messages):
            raise ValueError("模型请求消息必须为固定序列")
        if type(self.tools) is not tuple or any(type(tool) is not ToolDefinition for tool in self.tools):
            raise ValueError("模型请求工具定义必须为固定序列")
        if self.host_observation is not None and type(self.host_observation) is not HostToolObservation:
            raise ValueError("宿主观测类型无效")
        model_message_groups(self.messages)
        if len({tool.tool_ref for tool in self.tools}) != len(self.tools):
            raise ValueError("模型请求工具名称重复")

    def provider_messages(self) -> Iterator[ModelMessage]:
        """保留历史消息的原始顺序，在末尾附上应用仅为本次推理提供的观测信息。"""
        yield from self.messages
        if self.host_observation is not None:
            yield from self.host_observation.exchange(self.messages)


@dataclass(frozen=True, slots=True, kw_only=True)
class StructuredModelRequest(ModelRequest):
    """保留已有消息和工具结果，让模型按本轮指定的对象 Schema 生成最终正文。"""

    response_schema_json: str

    def __post_init__(self) -> None:
        """生成结构化正文时不能同时请求新工具。普通请求仍使用原来的字段。"""
        ModelRequest.__post_init__(self)
        if self.tools or read_json_object(self.response_schema_json).get("type") != "object":
            raise ValueError("结构化正文须单独生成并使用对象 Schema")


@dataclass(frozen=True, slots=True)
class ModelInputCapacity:
    """记录提供方用同一生成模板实测的令牌数。容量信息不包含输入正文或模型私有状态。"""

    input_tokens: int
    output_tokens: int
    context_tokens: int

    def __post_init__(self) -> None:
        """容量必须用实际测得的正整数表示，不能用估算值或布尔值代替。"""
        if any(type(value) is not int or value < 1 for value in (
            self.input_tokens, self.output_tokens, self.context_tokens,
        )):
            raise ValueError("model_input_capacity_invalid")
