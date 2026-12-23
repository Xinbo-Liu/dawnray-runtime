"""执行工具和从检查点查询结果时，必须用同一套规则识别原操作。将规则放在这里，查询时就无需启动工具执行器。"""

import json
from collections.abc import Callable
from typing import Any, Literal

from langchain_core.messages import AIMessage

DEFAULT_SCOPE = "langchain"
IdentityMode = Literal["thread", "business"]


def saved_plan(state: dict[str, Any]) -> AIMessage:
    """从末条助手消息取回计划，核对整批调用编号，防止两项操作误用同一份回执。"""
    if not isinstance(state, dict) or not state.get("messages"):
        raise ValueError("expected a checkpointed AIMessage with valid tool calls")
    message = state["messages"][-1]
    if (not isinstance(message, AIMessage) or not isinstance(message.id, str)
            or not message.id.strip() or message.invalid_tool_calls):
        raise ValueError("expected a checkpointed AIMessage with valid tool calls")
    ids = [call["id"] for call in message.tool_calls]
    if not all(isinstance(ref, str) and ref.strip() for ref in ids) or len(ids) != len(set(ids)):
        raise ValueError("tool call IDs must be nonempty and unique")
    return message


def check_mode(mode: str) -> None:
    """两种模式在日志中查找记录的方式不同。不能将无法识别的配置自动换成另一种模式。"""
    if mode not in ("thread", "business"):
        raise ValueError("identity_mode must be 'thread' or 'business'")


def check_scope(mode: str, namespace: str) -> None:
    """跨线程共享回执时，应用须明确指定作用域，以便区分不同应用、租户和资源。"""
    if not isinstance(namespace, str) or not namespace.strip():
        raise ValueError("expected a nonempty application scope")
    if mode == "business" and namespace.strip() == DEFAULT_SCOPE:
        raise ValueError("business identity requires an explicit application scope")


def resolve_identity[T](
    source: T, *, mode: IdentityMode, thread: str, message: str, ref: str,
    scope: str | Callable[[T], str], key: Callable[[T], str] | None,
) -> tuple[str, str]:
    """将计划中的调用对应到工具日志里的作用域和键。

    默认用消息编号和调用编号定位。提供业务键后，同一线程的新计划也能找到原操作。
    只有业务模式从作用域中移除线程号，允许另一个线程复用回执。查询时必须沿用原编码。
    """
    namespace = scope(source) if callable(scope) else scope
    check_scope(mode, namespace)
    if key is None and mode == "thread":
        return json.dumps([namespace, thread, "message"]), json.dumps([message, ref])
    value = key(source) if key is not None else None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("operation_identity_required")
    parts = [namespace, "business"] if mode == "business" else [namespace, thread, "business"]
    return json.dumps(parts), value
