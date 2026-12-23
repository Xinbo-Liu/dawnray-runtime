"""让各个离线示例共用相同的检查数据和工具定义。任务之间只改变需要开放的操作和相应的恢复策略。"""

import json

from dawnray_runtime.local import LocalTools
from dawnray_runtime.native_model import ToolCall
from dawnray_runtime.state import RuntimeJob, ToolResult
from dawnray_runtime.tool_catalog import (
    ToolOperation,
    ToolRecovery,
    ToolSpec,
    define_tool,
)

# 每组数据对应一个测试套件，各项为分片通过的测试数。
TEST_SUITES = {"unit": (64, 32), "integration": (24, 8)}
FILE_COUNT = 5_000
CHECKS = {
    "lint": f"{FILE_COUNT:,} files checked",
    "tests": f"{sum(sum(shards) for shards in TEST_SUITES.values())} passed",
    "build": "wheel built",
}


def review_tool(*, read_policy: ToolRecovery = "safe_retry", post_policy: ToolRecovery = "block_unknown") -> ToolSpec:
    """读取和发布共用一个工具，但重复执行的影响不同。只有评论服务能识别重复请求时才允许重试写入。"""
    operations = (
        ToolOperation("read_check", recovery=read_policy),
        ToolOperation("post_summary", recovery=post_policy),
    )
    return define_tool(
        tool_ref="pull_request",
        description="Read a CI check or post its summary as a pull request comment.",
        selector="action",
        operations=operations,
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": [op.operation_id for op in operations]},
                "check": {"type": "string", "enum": list(CHECKS)},
            },
            "required": ["action", "check"],
            "additionalProperties": False,
        },
    )


def summary(check: str) -> str:
    """读取结果和评论正文使用同一份检查摘要，便于核对发布的内容是否来自这次读取。"""
    return f"{check}: {CHECKS[check]}"


class CheckReader(LocalTools):
    """当前任务只开放读取操作。检查名称是否有效，由引擎根据工具目录判断。"""

    def __init__(self, policy: ToolRecovery = "safe_retry") -> None:
        """恢复示例只切换读取策略，保持工具参数和返回结果相同，便于比较两种策略的行为。"""
        super().__init__(review_tool(read_policy=policy).for_operations("read_check"))

    async def execute(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """用通过校验的检查名称读取本地结果。"""
        return ToolResult(summary(json.loads(call.arguments_json)["check"]))
