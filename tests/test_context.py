"""检查缩短模型输入后能否读回原文和原数值，同时确保模型接续对话所需的私有状态不会进入工具结果。"""

import json
import unittest
from dataclasses import asdict, replace

from dawnray_runtime.context import (
    ModelRequestContext,
    project_model_request,
    read_context_page,
)
from dawnray_runtime.errors import ModelInputTooLarge
from dawnray_runtime.native_model import (
    HostToolObservation,
    MessageRole,
    ModelInputCapacity,
    ModelMessage,
    StructuredModelRequest,
    ToolCall,
    native_request_fields,
)
from dawnray_runtime.snapshot import dumps_snapshot, loads_snapshot
from dawnray_runtime.state import RuntimeJob, RuntimeLimits, RuntimeSnapshot
from dawnray_runtime.tool_specs import _CONTEXT, _READ

_READBACK = (_CONTEXT.model_definition(),)


def restored_job(job: RuntimeJob) -> RuntimeJob:
    """把快照编码后重新读入，确认新进程仍能用保存的索引找到原文。"""
    snapshot = RuntimeSnapshot(job.job_ref, 1000.0, RuntimeLimits(), (job,))
    return loads_snapshot(dumps_snapshot(snapshot)).job(job.job_ref)


class ContextTests(unittest.TestCase):
    def test_plain_request_counts_tools_and_expanded_observation_at_byte_boundary(self) -> None:
        """计算普通请求的大小时，要计入工具定义、展开成消息的应用观测、转义符和多字节字符。"""
        user = ModelMessage(role=MessageRole.USER, content_text="核查")
        job = RuntimeJob("root", user.content_text, (user,))
        context = ModelRequestContext(host_observation=HostToolObservation("fact", '🌊"\n' * 160))
        tools = (_READ.model_definition(),)
        request = project_model_request(job, tools, 8192, context=context).request
        fields = asdict(request, dict_factory=native_request_fields)
        fields.pop("host_observation")
        fields["messages"] = [asdict(m) for m in request.provider_messages()]
        exact = len(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode())
        accepted = project_model_request(job, tools, exact, context=context).request
        self.assertEqual(accepted, replace(request, max_input_bytes=exact))
        with self.assertRaises(ModelInputTooLarge):
            project_model_request(job, tools, exact - 1, context=context)

    def test_structured_request_counts_schema_bytes_at_the_exact_boundary(self) -> None:
        """中文、转义和四字节字符都计入实际的 JSON 字节数。超出一字节也不能改发普通请求。"""
        goal = ModelMessage(role=MessageRole.USER, content_text="给出一项整数。")
        job = RuntimeJob("root", goal.content_text, (goal,))
        context = ModelRequestContext(response_schema_json=json.dumps(
            {"type": "object", "description": "查验🌊\n" * 112}, ensure_ascii=False,
        ))
        request = project_model_request(job, _READBACK, 8192, context=context).request
        fields = asdict(request, dict_factory=native_request_fields)
        fields.pop("host_observation", None)
        exact = len(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode())
        accepted = project_model_request(job, _READBACK, exact, context=context)
        self.assertIsInstance(accepted.request, StructuredModelRequest)
        self.assertEqual(accepted.request.tools, ())
        capacity = ModelInputCapacity(1500, 700, 1700)
        self.assertIs(accepted.compact(job, _READBACK, context, capacity), accepted)
        with self.assertRaises(ModelInputTooLarge):
            project_model_request(job, _READBACK, exact - 1, context=context)

    def test_tool_turn_body_is_not_presented_as_a_delivered_answer_in_later_requests(self) -> None:
        """当前轮未交付的文字只留在原日志里。下一轮沿用工具调用标识和提供方的私有状态。"""
        goal = ModelMessage(role=MessageRole.USER, content_text="说明这份资料。")
        job = RuntimeJob("root", goal.content_text, (goal,))
        call = ToolCall(call_ref="read", tool_ref="reader")
        candidate = ModelMessage(role=MessageRole.ASSISTANT, content_text="尚未交付的完整概述。",
                                 tool_calls=(call,), continuation_state='{"thinking":"private-state"}')
        receipt = ModelMessage(role=MessageRole.TOOL, tool_call_ref=call.call_ref, tool_ref=call.tool_ref,
                               content_text="原文事实。")
        job = replace(job, messages=(goal, candidate, receipt))
        request = project_model_request(job, _READBACK, 32000).request
        self.assertEqual(request.messages, (goal, replace(candidate, content_text=""), receipt))
        self.assertEqual(request.messages[1].continuation_state, candidate.continuation_state)
        self.assertEqual(job.messages[1], candidate)
        reread = json.loads(read_context_page(job, 1, 0, 2000))
        self.assertIs(reread["delivered"], False)
        self.assertEqual(json.loads(reread["text"])["content_text"], candidate.content_text)
        self.assertNotIn("private-state", reread["text"])

    def test_fresh_request_context_preserves_static_prefix_and_tool_exchange(self) -> None:
        """调整时钟只能改变动态内容。系统约束、用户消息及工具调用和结果的原顺序都应保持不变。"""
        for with_system_prefix in [False, True]:
            with self.subTest(with_system_prefix=with_system_prefix):
                system = ModelMessage(role=MessageRole.SYSTEM, content_text="固定系统约束" * 100)
                user = ModelMessage(role=MessageRole.USER, content_text="读取资料")
                call = ToolCall(call_ref="read", tool_ref="reader")
                exchange = (ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
                            ModelMessage(role=MessageRole.TOOL, tool_call_ref="read",
                                         tool_ref="reader", content_text="原资料"))
                messages = ((system,) if with_system_prefix else ()) + (user, *exchange)
                job = RuntimeJob("root", user.content_text, messages)
                contexts = tuple(ModelMessage(role=MessageRole.SYSTEM, content_text=f"可信时间：{instant}")
                                 for instant in ("2026-11-16T23:59:59+08:00", "2026-11-17T00:00:01+08:00"))
                first, second = (
                    project_model_request(job, _READBACK, 32000, context=ModelRequestContext((context,))).request
                    for context in contexts
                )
                self.assertEqual(first.tools, second.tools)
                self.assertEqual(second.tools, ())
                dynamic_index = 1 if with_system_prefix else 0
                self.assertEqual(first.messages[:dynamic_index], second.messages[:dynamic_index])
                if with_system_prefix:
                    self.assertEqual(first.messages[0], system)
                self.assertEqual(first.messages[dynamic_index], contexts[0])
                self.assertEqual(second.messages[dynamic_index], contexts[1])
                self.assertEqual(first.messages[dynamic_index + 1:], second.messages[dynamic_index + 1:])
                self.assertEqual(second.messages[dynamic_index + 1:], (user, *exchange))
                self.assertEqual(job.messages, messages)

    def test_superseded_fold_does_not_displace_visible_evidence(self) -> None:
        goal = ModelMessage(role=MessageRole.USER, content_text="核对读到的原文。")
        job = RuntimeJob("root", goal.content_text, (goal,))
        draft = ModelMessage(role=MessageRole.ASSISTANT, content_text="已撤回的草稿" * 1000)
        call = ToolCall(call_ref="read", tool_ref="reader")
        result = ModelMessage(role=MessageRole.TOOL, tool_ref=call.tool_ref, tool_call_ref=call.call_ref,
                              content_text="e" * 1900)
        job = replace(job, messages=(goal, draft, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)), result))
        context = ModelRequestContext(superseded_exchanges=frozenset({1}))
        visible = project_model_request(job, _READBACK, 3100, context=context)
        restored = project_model_request(replace(job, folded_message_indices=(1,)), _READBACK, 3100, context=context)
        self.assertEqual(visible.request, restored.request)
        self.assertIn(result, restored.request.messages)
        self.assertEqual(restored.folded_message_indices, (1,))
        self.assertFalse(restored.request.tools)
        self.assertEqual(json.loads(read_context_page(job, 1, 0, 20))["text"], draft.content_text[:20])

    def test_token_capacity_compacts_to_the_reported_input_budget(self) -> None:
        """根据实测超出的令牌数决定压缩幅度。保留原文，生成最终回答时沿用已缩短的输入。"""
        goal = ModelMessage(role=MessageRole.USER, content_text="比较两个结果")
        job = RuntimeJob("root", goal.content_text, (goal,))
        for index in range(2):
            call = ToolCall(call_ref=f"read_{index}", tool_ref="reader")
            job = replace(job, messages=(*job.messages,
                ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
                ModelMessage(role=MessageRole.TOOL, tool_call_ref=call.call_ref, tool_ref=call.tool_ref,
                             content_text=f"原文{index}" * 1000)))
        original = job.messages
        before = project_model_request(job, _READBACK, 262144)
        self.assertEqual(before.folded_message_indices, ())
        modest = project_model_request(job, _READBACK, 262144, capacity=ModelInputCapacity(1200, 1000, 2000))
        self.assertEqual(modest.folded_message_indices, (2,))
        self.assertFalse(modest.omitted_message_indices)
        after = project_model_request(job, _READBACK, 262144, capacity=ModelInputCapacity(16000, 1500, 2000))
        self.assertEqual(after.folded_message_indices, (4,))
        self.assertEqual(after.omitted_message_indices, (1, 2))
        self.assertEqual(after.request.tools, _READBACK)
        self.assertIn(goal, after.request.messages)
        self.assertEqual(job.messages, original)
        job = replace(job, folded_message_indices=after.folded_message_indices,
                      omitted_message_indices=after.omitted_message_indices)
        job = restored_job(job)
        before = project_model_request(job, _READBACK, 262144)
        self.assertEqual(before, after)
        self.assertEqual(json.loads(read_context_page(job, 2, 0, 1000))["text"], original[2].content_text[:1000])
        final = project_model_request(replace(job, response_context_json="{}"), (), 262144)
        self.assertEqual(final.request.tools, ())
        self.assertEqual(final.folded_message_indices, before.folded_message_indices)
        self.assertEqual(final.omitted_message_indices, before.omitted_message_indices)
        receipts = [json.loads(message.content_text) for message in final.request.messages
                    if message.content_text.startswith("{")]
        stored = set()
        for receipt in receipts:
            self.assertNotIn("read_with", receipt)
            if "stored_messages" in receipt:
                stored.update(receipt["stored_messages"])
            else:
                stored.add(receipt["stored_message"])
        self.assertEqual(stored, {1, 2, 4})

    def test_followup_keeps_its_subject_and_sends_a_reread_page_once(self) -> None:
        previous = (ModelMessage(role=MessageRole.USER, content_text="安排北京周末两日游。"),
                    ModelMessage(role=MessageRole.ASSISTANT, content_text="周六故宫与景山，周日颐和园。" * 100))
        goal = ModelMessage(role=MessageRole.USER, content_text="还不太够细致")
        job = RuntimeJob("root", goal.content_text, (*previous, goal))
        draft = ModelMessage(role=MessageRole.ASSISTANT, content_text="整稿需修正。" * 100,
                             continuation_state=json.dumps({"private": "x" * 16000}))
        job = replace(job, messages=(*job.messages, draft, *HostToolObservation(
            "answer_feedback", "需补充依据").exchange(job.messages)))
        candidate = project_model_request(job, _READBACK, 48000, capacity=ModelInputCapacity(33000, 32768, 65536))
        self.assertTrue(all(m in candidate.request.messages for m in (*previous, goal)))
        self.assertEqual(candidate.folded_message_indices, (3,))
        self.assertTrue(all(m.continuation_state is None for m in candidate.request.messages))
        tight = project_model_request(job, _READBACK, 48000, capacity=ModelInputCapacity(30000, 10000, 11000))
        restored = replace(job, folded_message_indices=tight.folded_message_indices,
                           omitted_message_indices=tight.omitted_message_indices)
        self.assertEqual(project_model_request(restored, _READBACK, 48000), tight)
        page = read_context_page(job, 3, 0, 150)
        job = replace(job, folded_message_indices=candidate.folded_message_indices)
        for tool in ("agent.read_context", "task.observe"):
            for _ in range(2):
                job = replace(job, messages=(*job.messages, *HostToolObservation(tool, page).exchange(job.messages)))
        context = ModelRequestContext(page_readers=frozenset({"task.observe"}))
        messages = project_model_request(job, _READBACK, 48000, context=context).request.messages
        for tool, latest in (("agent.read_context", len(job.messages) - 5), ("task.observe", len(job.messages) - 1)):
            pages = [m.content_text for m in messages if m.tool_ref == tool]
            self.assertEqual(pages[-1], page)
            self.assertEqual(json.loads(pages[0]), {"same_page_as_message": latest})
        self.assertEqual(job.messages[3], draft)
        self.assertNotIn("private", page)

    def test_repeated_page_stays_compact_after_snapshot_restore(self) -> None:
        """同一批内最新页已折叠时，恢复后仍沿原索引引用它，避免再次展开旧副本。"""
        goal = ModelMessage(role=MessageRole.USER, content_text="检查记录" * 500)
        job = RuntimeJob("root", goal.content_text, (goal,))
        page = read_context_page(job, 0, 0, 2000)
        calls = tuple(ToolCall(call_ref=ref, tool_ref="agent.read_context", arguments_json='{"message_index":0}')
                      for ref in ("first", "second"))
        replies = tuple(ModelMessage(role=MessageRole.TOOL, tool_ref=c.tool_ref, tool_call_ref=c.call_ref,
                                     content_text=page) for c in calls)
        job = replace(job, messages=(goal, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=calls), *replies))
        projection = project_model_request(job, _READBACK, 262144, capacity=ModelInputCapacity(16000, 1000, 8000))
        self.assertEqual(projection.folded_message_indices, (3,))
        restored = restored_job(replace(job, folded_message_indices=projection.folded_message_indices))
        self.assertEqual(project_model_request(restored, _READBACK, 262144), projection)

    def test_complete_parallel_tool_exchange_accepts_result_order_independent_of_call_order(self) -> None:
        """并行调用可以按不同的顺序返回。折叠时要按编号配对，不能因为顺序不同就判定回执缺失。"""
        goal = ModelMessage(role=MessageRole.USER, content_text="核对两份资料。")
        calls = (ToolCall(call_ref="first", tool_ref="reader"), ToolCall(call_ref="second", tool_ref="reader"))
        job = RuntimeJob("root", goal.content_text, (goal,))
        job = replace(job, messages=(goal, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=calls),
            *(ModelMessage(role=MessageRole.TOOL, tool_call_ref=call.call_ref, tool_ref=call.tool_ref,
                           content_text=call.call_ref) for call in reversed(calls))))
        request = project_model_request(job, (), 32000).request
        self.assertEqual(request.messages, job.messages)

    def test_compaction_cannot_hide_invalid_tool_exchanges(self) -> None:
        """即使整批旧消息最终都会被省略，也要先检查工具是否匹配、调用编号是否跨批次重复。"""
        for corruption in ["wrong_tool", "reused_call"]:
            with self.subTest(corruption=corruption):
                goal = ModelMessage(role=MessageRole.USER, content_text="核对资料。")
                old = ToolCall(call_ref="old", tool_ref="reader", arguments_json=json.dumps({"text": "原参数" * 10000}))
                recent = ToolCall(call_ref="old" if corruption == "reused_call" else "recent", tool_ref="reader")
                job = RuntimeJob("root", goal.content_text, (goal,))
                history = (goal, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(old,)),
                    ModelMessage(role=MessageRole.TOOL, tool_call_ref=old.call_ref,
                                 tool_ref="different" if corruption == "wrong_tool" else old.tool_ref,
                                 content_text="旧结果"),
                    ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(recent,)),
                    ModelMessage(role=MessageRole.TOOL, tool_call_ref=recent.call_ref, tool_ref=recent.tool_ref,
                                 content_text="新结果"))
                reason = "工具返回与原调用身份或名称不匹配" if corruption == "wrong_tool" else "模型请求重复采用同一工具调用"
                with self.assertRaisesRegex(ValueError, reason):
                    replace(job, messages=history, omitted_message_indices=(1, 2))

    def test_compaction_survives_snapshot_and_keeps_prefix_when_messages_are_appended(self) -> None:
        """首次折叠要为后续消息留出空间，恢复后追加少量调用时无需重新改写此前已发送的消息。"""
        goal = ModelMessage(role=MessageRole.USER, content_text="核对各份资料。")
        job = RuntimeJob("root", goal.content_text, (goal,))
        for index in range(3):
            call = ToolCall(call_ref=f"read_{index}", tool_ref="reader")
            job = replace(job, messages=(*job.messages,
                ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
                ModelMessage(role=MessageRole.TOOL, tool_call_ref=call.call_ref, tool_ref=call.tool_ref,
                             content_text=f"资料{index}:" + "文" * 6000)))
        projection = project_model_request(job, _READBACK, 40000)
        self.assertTrue(projection.folded_message_indices)
        self.assertEqual(projection.request.messages[-1], job.messages[-1])
        job = replace(job, folded_message_indices=projection.folded_message_indices,
                      omitted_message_indices=projection.omitted_message_indices)
        job = restored_job(job)
        previous = projection.request.messages
        for index in range(3, 7):
            call = ToolCall(call_ref=f"read_{index}", tool_ref="reader")
            job = replace(job, messages=(*job.messages,
                ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
                ModelMessage(role=MessageRole.TOOL, tool_call_ref=call.call_ref, tool_ref=call.tool_ref,
                             content_text="新增资料" * 50)))
            appended = project_model_request(job, _READBACK, 40000)
            self.assertEqual(appended.request.messages[:len(previous)], previous)
            self.assertEqual(appended.folded_message_indices, projection.folded_message_indices)
            self.assertEqual(appended.omitted_message_indices, projection.omitted_message_indices)
            previous = appended.request.messages

    def test_large_tool_results_keep_paired_calls_and_exact_original_data(self) -> None:
        """模型请求按 UTF-8 编码及转义后的实际大小计数，原消息中的文字、数值和引用仍应完整保留。"""
        first = ModelMessage(role=MessageRole.USER, content_text="对比两次构建的耗时。")
        job = RuntimeJob("root", first.content_text, (first,))
        calls = tuple(ToolCall(call_ref=f"call_{index}", tool_ref="knowledge.read") for index in range(2))
        source = "构建日志\"\\\n" * 12000 + "本次构建耗时6200毫秒，上次5000毫秒，增加1200毫秒、增幅24%。引用A.log、B.log。"
        original = (first, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=calls),
            *(ModelMessage(role=MessageRole.TOOL, content_text=source, tool_ref=call.tool_ref,
                           tool_call_ref=call.call_ref) for call in calls))
        job = replace(job, messages=original)
        request = project_model_request(job, _READBACK, 32000).request
        self.assertEqual(request.tools, _READBACK)
        self.assertLess(len(json.dumps(asdict(request), ensure_ascii=False, separators=(",", ":")).encode()), 32000)
        self.assertEqual(job.messages, original)
        self.assertEqual(job.initial_message_count, 1)
        assistant = next(message for message in request.messages if message.tool_calls)
        self.assertEqual(assistant.tool_calls, calls)
        replies = [message for message in request.messages if message.role is MessageRole.TOOL]
        self.assertEqual({message.tool_call_ref for message in replies}, {call.call_ref for call in calls})
        index = json.loads(replies[0].content_text)["stored_message"]
        start, pieces = 0, []
        while True:
            page = json.loads(read_context_page(job, index, start, 2000))
            pieces.append(page["text"])
            if page["next_start"] is None:
                break
            start = page["next_start"]
        self.assertEqual("".join(pieces), source)

    def test_oversize_old_batch_is_removed_as_a_whole_and_private_state_is_never_readable(self) -> None:
        """用索引替换整批旧消息后，仍可按原消息分页读取。工具结果不能带出模型的私有状态。"""
        goal = ModelMessage(role=MessageRole.USER, content_text="完成当前目标。")
        job = RuntimeJob("root", goal.content_text, (goal,))
        old_call = ToolCall(call_ref="old", tool_ref="reader", arguments_json=json.dumps({"text": "原参数" * 30000}))
        recent_call = ToolCall(call_ref="recent", tool_ref="reader")
        job = replace(job, messages=(goal,
            ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(old_call,),
                         continuation_state='{"private":"adapter-only"}'),
            ModelMessage(role=MessageRole.TOOL, tool_call_ref="old", tool_ref="reader", content_text="旧完整结果"),
            ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(recent_call,)),
            ModelMessage(role=MessageRole.TOOL, tool_call_ref="recent", tool_ref="reader", content_text="当前结果")))
        request = project_model_request(job, _READBACK, 32000).request
        self.assertLess(len(json.dumps(asdict(request), ensure_ascii=False, separators=(",", ":")).encode()), 32000)
        self.assertFalse(any(call.call_ref == "old" for message in request.messages for call in message.tool_calls))
        self.assertFalse(any(message.tool_call_ref == "old" for message in request.messages))
        self.assertTrue(any(message.tool_call_ref == "recent" for message in request.messages))
        old = json.loads(read_context_page(job, 1, 0, 1000))
        self.assertNotIn("private", old["text"])
        self.assertNotIn("adapter-only", old["text"])
        self.assertIn("tool_calls", old["text"])
        self.assertIsNotNone(job.messages[1].continuation_state)

    def test_required_initial_messages_survive_history_and_tool_result_folding(self) -> None:
        """按显式指定的索引保留多轮问答，无需匹配正文。其他旧消息和工具结果仍可折叠。"""
        history = ModelMessage(role=MessageRole.USER, content_text="早期构建日志" * 4000)
        required = (
            ModelMessage(role=MessageRole.USER, content_text="核对构建耗时与运行环境。" * 100),
            ModelMessage(role=MessageRole.ASSISTANT, content_text="检查哪个模块？" * 100),
            ModelMessage(role=MessageRole.USER, content_text="解析器模块。" * 100),
            ModelMessage(role=MessageRole.ASSISTANT, content_text="采用哪次构建？" * 100),
            ModelMessage(role=MessageRole.USER, content_text="用上次构建。" * 100),
        )
        job = RuntimeJob("root", required[0].content_text, (history, *required),
                         required_message_indices=(1, 2, 3, 4, 5))
        calls = tuple(ToolCall(call_ref=f"host_observation_{index}", tool_ref="knowledge.read") for index in range(2))
        originals = (*job.messages, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=calls),
            *(ModelMessage(role=MessageRole.TOOL, content_text="完整证据\"\\\n" * 10000,
                           tool_call_ref=call.call_ref, tool_ref=call.tool_ref) for call in calls))
        job = replace(job, messages=originals)

        observation = HostToolObservation("time_calibration", "23:59:59")
        request = project_model_request(job, _READBACK, 32000,
                                        context=ModelRequestContext(host_observation=observation)).request
        provider = tuple(request.provider_messages())
        self.assertEqual(provider[:-2], request.messages)
        observed = provider[-2].tool_calls[0]
        self.assertNotIn(observed.call_ref, {call.call_ref for call in calls})
        self.assertEqual(provider[-1], ModelMessage(
            role=MessageRole.TOOL, tool_ref=observation.tool_ref,
            tool_call_ref=observed.call_ref, content_text=observation.content_text,
        ))
        self.assertTrue(all(message in request.messages for message in required))
        self.assertNotIn(history, request.messages)
        self.assertEqual(job.messages, originals)
        history_receipt = next(message for message in request.messages if message.role is MessageRole.USER)
        self.assertEqual(json.loads(history_receipt.content_text)["stored_message"], 0)
        self.assertEqual(json.loads(read_context_page(job, 0, 0, 1000))["text"], history.content_text[:1000])
        assistant = next(message for message in request.messages if message.tool_calls)
        self.assertEqual(assistant.tool_calls, calls)
        replies = [message for message in request.messages if message.role is MessageRole.TOOL]
        self.assertEqual({message.tool_call_ref for message in replies}, {call.call_ref for call in calls})
        self.assertLess(len(json.dumps(asdict(request), ensure_ascii=False, separators=(",", ":")).encode()), 32000)

    def test_capacity_recovery_keeps_the_current_correction_and_can_fold_an_older_one(self) -> None:
        goal = ModelMessage(role=MessageRole.USER, content_text="解释我粘贴的核验回执。")
        job = RuntimeJob("root", goal.content_text, (goal,))
        old = HostToolObservation("answer_feedback", "较早的字段问题。" * 600)
        current = HostToolObservation("answer_feedback", "本次需修正的字段。" * 600)
        history = (goal, *old.exchange((goal,)))
        job = replace(job, messages=(*history, *current.exchange(history)))
        projection = project_model_request(job, _READBACK, 24000, capacity=ModelInputCapacity(16000, 10000, 20000))
        self.assertEqual(projection.folded_message_indices, (2,))
        self.assertEqual(projection.request.messages[-1].content_text, current.content_text)
        self.assertIn(goal, projection.request.messages)

    def test_required_indices_reject_invalid_initial_message_references(self) -> None:
        """必须保留的索引要按顺序排列，不能重复、使用布尔值或指向执行期间新增的消息。"""
        for indices in ((-1,), (2,), (0, 0), (1, 0), (True,), (1.0,)):
            with self.subTest(indices=indices):
                messages = (ModelMessage(role=MessageRole.USER, content_text="原目标。"),
                            ModelMessage(role=MessageRole.USER, content_text="本轮补答。"),
                            ModelMessage(role=MessageRole.ASSISTANT, content_text="后续模型轮次。"))
                with self.assertRaisesRegex(ValueError, "runtime_required_messages_invalid"):
                    RuntimeJob("root", "原目标。", messages, initial_message_count=2, required_message_indices=indices)
