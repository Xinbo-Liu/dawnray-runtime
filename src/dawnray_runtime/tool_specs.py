"""定义内置工具的参数和操作策略，供任务委派、进度查询和上下文回读使用。"""

from dawnray_runtime.delegation import DELEGATION_ROLES, MAX_GOAL_LENGTH
from dawnray_runtime.tool_catalog import ToolOperation, define_tool

# 委派按持久调用标识复用已创建的子任务，三个读取操作可直接重试。
_CONTROL = (ToolOperation("execute", recovery="safe_retry"),)

_DELEGATE = define_tool(
    operations=_CONTROL,
    tool_ref="agent.delegate",
    description="创建独立子任务，立即返回引用。",
    parameters={
        "type": "object",
        "properties": {
            "goal": {"type": "string", "minLength": 1, "maxLength": MAX_GOAL_LENGTH},
            "role": {"type": "string", "enum": DELEGATION_ROLES},
        },
        "required": ["goal", "role"],
        "additionalProperties": False,
    },
)
_READ = define_tool(
    operations=_CONTROL,
    tool_ref="agent.read",
    description="读取本任务子任务的进度或已完成结果。",
    parameters={
        "type": "object",
        "properties": {"job_ref": {"type": "string"}},
        "required": ["job_ref"],
        "additionalProperties": False,
    },
)
_WAIT = define_tool(
    operations=_CONTROL,
    tool_ref="agent.wait",
    description="在共享截止时间内等待子任务并读取结果。即时查看进度请使用 agent.read。",
    parameters=_READ.parameters,
)
_CONTEXT = define_tool(
    operations=_CONTROL,
    tool_ref="agent.read_context",
    description="按原消息索引回读本任务历史或工具结果的文本页。",
    parameters={
        "type": "object",
        "properties": {
            "message_index": {"type": "integer", "minimum": 0},
            "start": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1},
        },
        "required": ["message_index"],
        "additionalProperties": False,
    },
)


AGENT_TOOL_SPECS = (_DELEGATE, _READ, _WAIT, _CONTEXT)
