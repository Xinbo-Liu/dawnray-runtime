"""从快照恢复多轮对话，确认工具结果仍能与原调用配对，模型私有状态也只交给对应的适配器。"""

import asyncio
import unittest
from contextvars import copy_context
from dataclasses import asdict

from dawnray_runtime.model_output import (
    bind_model_content,
    emit_model_content,
    emit_model_stream_event,
    observe_model_stream,
)
from dawnray_runtime.native_model import (
    MessageRole,
    ModelMessage,
    ModelRequest,
    ModelTurn,
    ModelUsage,
    ToolCall,
)
from dawnray_runtime.snapshot import dumps_snapshot, loads_snapshot
from dawnray_runtime.state import RuntimeJob, RuntimeLimits, RuntimeSnapshot, ToolResult


def restored_messages(messages: tuple[ModelMessage, ...]) -> tuple[ModelMessage, ...]:
    """从任务快照中恢复原始模型消息。"""
    job = RuntimeJob("root", "核对", messages)
    snapshot = RuntimeSnapshot(job.job_ref, 1000.0, RuntimeLimits(), (job,))
    return loads_snapshot(dumps_snapshot(snapshot)).jobs[0].messages


class ModelProtocolTests(unittest.TestCase):
    def test_two_tool_results_resume_the_same_assistant_batch_in_return_order(self) -> None:
        """并行工具可以按完成顺序返回。每条回执都应按调用编号对应到原来的助手消息。"""
        calls = (
            ToolCall(call_ref="call_a", tool_ref="knowledge.read", arguments_json='{"source_ref":"A"}'),
            ToolCall(call_ref="call_b", tool_ref="knowledge.read", arguments_json='{"source_ref":"B"}'),
        )
        messages = (
            ModelMessage(role=MessageRole.USER, content_text="比较两份资料"),
            ModelMessage(role=MessageRole.ASSISTANT, tool_calls=calls),
            ModelMessage(role=MessageRole.TOOL, tool_call_ref="call_b", tool_ref="knowledge.read", content_text="乙资料"),
            ModelMessage(role=MessageRole.TOOL, tool_call_ref="call_a", tool_ref="knowledge.read", content_text="甲资料"),
        )
        restored = restored_messages(messages)
        request = ModelRequest(trace_id="trace_fixture", messages=restored)
        self.assertEqual(request.messages, messages)
        self.assertEqual(tuple(message.tool_call_ref for message in request.messages[-2:]), ("call_b", "call_a"))

    def test_result_cannot_replace_another_call_or_tool(self) -> None:
        """即使结果内容有效，也不能把它配给其他工具或另一次调用。"""
        for result_ref, result_tool in (("call_missing", "knowledge.read"), ("call_a", "calculator.compute")):
            with (
                self.subTest(result_ref=result_ref, result_tool=result_tool),
                self.assertRaisesRegex(ValueError, "原调用身份或名称"),
            ):
                ModelRequest(trace_id="trace_fixture", messages=(
                    ModelMessage(role=MessageRole.ASSISTANT,
                                 tool_calls=(ToolCall(call_ref="call_a", tool_ref="knowledge.read"),)),
                    ModelMessage(role=MessageRole.TOOL, tool_call_ref=result_ref,
                                 tool_ref=result_tool, content_text="结果"),
                ))

    def test_partially_completed_batch_cannot_start_another_model_turn(self) -> None:
        """若退出前只保存了一个工具结果，恢复时必须先补齐同一批的其他回执，才能再次请求模型。"""
        with self.assertRaisesRegex(ValueError, "收齐"):
            ModelRequest(trace_id="trace_fixture", messages=(
                ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(
                    ToolCall(call_ref="call_a", tool_ref="knowledge.read"),
                    ToolCall(call_ref="call_b", tool_ref="knowledge.read"),
                )),
                ModelMessage(role=MessageRole.TOOL, tool_call_ref="call_a", tool_ref="knowledge.read",
                             content_text="甲资料"),
            ))

    def test_model_continuation_survives_private_storage_and_stays_out_of_representation(self) -> None:
        """恢复时要把接续对话所需的私有状态交回适配器，常规诊断中不能显示这些内容。"""
        turn = ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text="回答",
                                             continuation_state='{"private_token":"internal-fixture"}'),
                         usage=ModelUsage(input_tokens=120, output_tokens=8))
        restored, = restored_messages((turn.message,))
        self.assertEqual(restored, turn.message)
        self.assertEqual(restored.continuation_state, turn.message.continuation_state)
        self.assertNotIn("internal-fixture", repr(turn))
        self.assertEqual(asdict(turn)["usage"], {"input_tokens": 120, "output_tokens": 8})

    def test_tool_arguments_reject_ambiguous_input_before_dispatch(self) -> None:
        """参数不能在恢复时因重复键或非有限数改变含义。"""
        for arguments in ('{"query":"甲","query":"乙"}', '{"value":NaN}'):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                ToolCall(call_ref="call_a", tool_ref="knowledge.read", arguments_json=arguments)

    def test_message_and_tool_text_must_fit_utf8_snapshots(self) -> None:
        """无效正文在构造时即被拒绝，空工具回执仍然有效。"""
        for invalid in (None, 42, "\ud800"):
            with self.subTest(text=invalid), self.assertRaises(ValueError):
                ToolResult(invalid)
            with self.subTest(text=invalid), self.assertRaises(ValueError):
                ModelMessage(role=MessageRole.USER, content_text=invalid)
        self.assertEqual(ToolResult("").content_text, "")
        with self.assertRaises(ValueError):
            ModelMessage(role="user", content_text="test")
        with self.assertRaises(ValueError):
            ToolCall(call_ref="a", tool_ref="read", arguments_json="[]")


class ModelOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_copied_context_expires_with_its_model_turn(self) -> None:
        """后台任务继承的旧回调随本轮退出失效，外层回调仍可继续使用。"""
        received: list[str] = []
        observed: list[str] = []

        async def receive(text: str) -> None:
            received.append(text)

        with bind_model_content(receive), observe_model_stream(lambda event, _: observed.append(event)):
            with bind_model_content(receive):
                await emit_model_content("内层")
                old_receiver = copy_context()
            with observe_model_stream(lambda event, _: observed.append("过期")):
                old_observer = copy_context()
            await asyncio.create_task(emit_model_content("迟到"), context=old_receiver)
            old_observer.run(emit_model_stream_event, "generation")
            await emit_model_content("外层")
        self.assertEqual(received, ["内层", "外层"])
        self.assertEqual(observed, ["content", "content"])

    async def test_observer_failure_does_not_swallow_cancellation(self) -> None:
        """观测回调的普通异常可以忽略。若收到取消请求，就要在返回下一段正文前把取消传给调用方。"""
        received: list[str] = []

        async def receive(text: str) -> None:
            received.append(text)

        def unavailable(event, value):
            raise ConnectionError("metrics unavailable")

        def cancelled(event, value):
            raise asyncio.CancelledError

        with bind_model_content(receive):
            with observe_model_stream(unavailable):
                await emit_model_content("第一段")
            with observe_model_stream(cancelled), self.assertRaises(asyncio.CancelledError):
                await emit_model_content("第二段")
        self.assertEqual(received, ["第一段"])

    async def test_receiver_propagates_original_error_across_nested_calls(self) -> None:
        """多层转发时只包装一次异常，应用最终才能收到原来的异常对象。"""
        failure = ConnectionError("receiver unavailable")

        async def receive(text: str) -> None:
            if text == "outer":
                await emit_model_content("inner")
            else:
                raise failure

        with self.assertRaises(ConnectionError) as caught, bind_model_content(receive):
            await emit_model_content("outer")
        self.assertIs(caught.exception, failure)
