"""离线代码审查使用的检查结果和工具定义。每个任务只开放需要的操作。"""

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
    """读取检查和发布摘要分别配置重试策略。只有支持去重的评论服务才启用写入重试。"""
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
    """读取结果和评论正文使用同一份检查摘要。"""
    return f"{check}: {CHECKS[check]}"


class CheckReader(LocalTools):
    """只开放读取操作，引擎根据目录校验检查名称。"""

    def __init__(self, policy: ToolRecovery = "safe_retry") -> None:
        """恢复演示可切换读取策略，工具参数和结果保持一致。"""
        super().__init__(review_tool(read_policy=policy).for_operations("read_check"))

    async def execute(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """用通过校验的检查名称读取本地结果。"""
        return ToolResult(summary(json.loads(call.arguments_json)["check"]))
