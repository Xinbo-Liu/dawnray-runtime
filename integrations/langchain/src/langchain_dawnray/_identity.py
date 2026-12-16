"""图执行和检查点查询共享的计划校验与操作身份，不依赖工具执行器。"""

import json
from collections.abc import Callable
from typing import Any, Literal

from langchain_core.messages import AIMessage

DEFAULT_SCOPE = "langchain"
IdentityMode = Literal["thread", "business"]


def saved_plan(state: dict[str, Any]) -> AIMessage:
    """检查末条助手消息和整批调用编号，避免不同调用共用回执。"""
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
    """两种持久化身份使用不同作用域，不能回退到其他模式。"""
    if mode not in ("thread", "business"):
        raise ValueError("identity_mode must be 'thread' or 'business'")


def check_scope(mode: str, namespace: str) -> None:
    """跨线程回执必须由宿主划定可共享的应用、租户和资源边界。"""
    if not isinstance(namespace, str) or not namespace.strip():
        raise ValueError("expected a nonempty application scope")
    if mode == "business" and namespace.strip() == DEFAULT_SCOPE:
        raise ValueError("business identity requires an explicit application scope")


def resolve_identity[T](
    source: T, *, mode: IdentityMode, thread: str, message: str, ref: str,
    scope: str | Callable[[T], str], key: Callable[[T], str] | None,
) -> tuple[str, str]:
    """在线执行和离线查询共用三种编码，不能改写既有操作的持久身份。"""
    namespace = scope(source) if callable(scope) else scope
    check_scope(mode, namespace)
    if key is None and mode == "thread":
        return json.dumps([namespace, thread, "message"]), json.dumps([message, ref])
    value = key(source) if key is not None else None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("operation_identity_required")
    parts = [namespace, "business"] if mode == "business" else [namespace, thread, "business"]
    return json.dumps(parts), value
