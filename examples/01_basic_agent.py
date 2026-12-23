"""从最小的单轮任务开始，观察模型的回答保存到了快照的什么位置。"""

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
    """直接从 PR 描述的首行提取标题，便于核对快照里保存的回答。"""
    answer = request.messages[-1].content_text.splitlines()[0].removeprefix("# ")
    return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text=answer))


async def main() -> None:
    """只演示一次运行，用脚本代替模型服务，把进度保存在内存里。"""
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
