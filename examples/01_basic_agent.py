"""只运行一个模型轮次，查看任务状态和保存在快照中的回答。"""

import asyncio
import json

from dawnray_runtime import RuntimeConfiguration, RuntimeEngine
from dawnray_runtime.local import (
    AllowAllAccess,
    LocalTools,
    MemoryJournal,
    ScriptedModel,
)
from dawnray_runtime.native_model import (
    MessageRole,
    ModelMessage,
    ModelRequest,
    ModelTurn,
)


def respond(request: ModelRequest) -> ModelTurn:
    """脚本模型提取 PR 描述中的首行标题。"""
    answer = request.messages[-1].content_text.splitlines()[0].removeprefix("# ")
    return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text=answer))


async def main() -> None:
    """为单次运行注入脚本模型、内存存储和本地工具。"""
    description = "# Preserve line breaks in code blocks\n\nFix Markdown rendering in the preview."
    engine = RuntimeEngine(
        RuntimeConfiguration().start("root", description),
        model=ScriptedModel(respond),
        tools=LocalTools(),
        journal=MemoryJournal(),
        authorization=AllowAllAccess(),
    )
    result = await engine.run()
    root = result.job(result.root_ref)
    if root.outcome_json is None:
        raise RuntimeError(root.reason or root.status)
    print(json.loads(root.outcome_json)["answer"])
    print(f"Status: {root.status} | Model calls: {result.model_calls} | Tool calls: {result.tool_calls}")


if __name__ == "__main__":
    asyncio.run(main())
