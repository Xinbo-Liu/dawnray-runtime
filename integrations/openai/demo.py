"""离线运行 SDK 工具。仅显式指定模型时才请求外部服务。"""

import argparse
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from agents import Agent, Model, ModelResponse, ModelSettings, RunConfig, Runner, Usage
from openai.types.responses import ResponseFunctionToolCall
from pydantic import BaseModel

from dawnray_agents import recovery_tool
from dawnray_runtime.execution import ToolExecutor


class Review(BaseModel):
    """示例只允许读取本地 PR 的测试结果。"""

    number: int


class LocalModel(Model):
    """生成一条固定的本地回复，让 SDK 的 Runner 仍按正常流程调度工具。"""

    def __init__(self, call_id: str) -> None:
        self.call_id = call_id

    async def get_response(self, *args, **kwargs) -> ModelResponse:
        """为同一项操作分配不同的模型调用编号，模拟重新规划。"""
        call = ResponseFunctionToolCall(
            type="function_call", name="read_tests", arguments='{"number":42}', call_id=self.call_id,
        )
        return ModelResponse(output=[call], usage=Usage(), response_id=None)

    def stream_response(self, *args, **kwargs):
        """示例仅使用非流式调用。"""
        raise NotImplementedError


async def demo(path: Path, model: str | None) -> None:
    """即使模型两次规划时给出的调用编号不同，应用也只应向服务读取一次结果。"""
    reads = []

    async def read(reference: str, review: Review) -> str:
        """以本地固定数据代替外部 CI 服务。"""
        reads.append(reference)
        return {42: "128 passed"}[review.number]

    tool = recovery_tool(
        ToolExecutor(path), name="read_tests", description="Read PR test results.",
        schema=Review, scope="demo/ci", key="pr-42/tests/revision-1", handler=read,
        recovery="safe_retry",
    )
    for source in (model or LocalModel("call_a"), LocalModel("call_b")):
        agent = Agent(name="Reviewer", model=source, tools=[tool], tool_use_behavior="stop_on_first_tool",
                      model_settings=ModelSettings(tool_choice="required", parallel_tool_calls=False))
        run = await Runner.run(agent, "Read the tests for PR number 42.", max_turns=1,
                               run_config=RunConfig(tracing_disabled=True))
        assert run.final_output == "128 passed"
    assert len(reads) == 1
    print("OpenAI Agents SDK: 1 CI read across distinct tool call IDs")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", help="Make a billable request using the SDK's configured provider.")
    with TemporaryDirectory() as tmp:
        asyncio.run(demo(Path(tmp) / "reviews.db", parser.parse_args().model))
