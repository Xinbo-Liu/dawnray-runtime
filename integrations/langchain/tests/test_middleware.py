"""让离线模型通过 create_agent 的实际工具钩子发起调用，检查中间件能否在中断后找回原结果。"""

import asyncio
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from langchain.agents import AgentState, create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import InjectedState
from langgraph.types import Command
from pydantic import BaseModel, ValidationError, field_validator, model_validator

from dawnray_runtime.errors import RuntimeBudgetExhausted, RuntimeExecutionInterrupted
from dawnray_runtime.execution import NotApplied
from langchain_dawnray import DawnrayToolNode, execution_ref
from langchain_dawnray.inspection import inspect_expired_tool
from langchain_dawnray.middleware import RecoveryMiddleware


class Model(FakeMessagesListChatModel):
    """固定返回工具调用和最终消息，无需模型服务。"""

    def bind_tools(self, tools, **kwargs):
        return self


class GuideTests(TestCase):
    """先运行包内的工具节点示例，再用指南中的两个工厂函数创建中间件，确保各段说明能够配合使用。"""

    def test_documented_handoff(self):
        def factory(name, symbol):
            """在独立的命名空间中依次执行同一份指南的示例，取出它定义的工厂函数。"""
            path = Path(__file__).resolve().parents[1] / name
            text = path.read_text(encoding="utf-8")
            namespace = {}
            for block in re.split(r"^```[ \t]*python[ \t]*$", text, flags=re.MULTILINE)[1:]:
                parts = re.split(r"^```[ \t]*$", block, maxsplit=1, flags=re.MULTILINE)
                if len(parts) == 1:
                    self.fail(f"unclosed Python example in {name}")
                exec(compile(parts[0], str(path), "exec"), namespace)
            return namespace[symbol]

        business_options = factory("README.md", "business_options")
        build_agent = factory("middleware.md", "build_agent")
        writes = []

        @tool
        def post(body: str) -> str:
            """发布一条评审评论。"""
            writes.append(body)
            return "comment #1"

        journal = Path(self.enterContext(TemporaryDirectory())) / "calls.db"
        options = business_options("acme", "reviews", "post-42", AsyncMock(return_value=None))
        for ref in ("first", "next"):
            plan = AIMessage(content="", tool_calls=[{"id": ref, "name": "post", "args": {"body": "ok"}}])
            model = Model(responses=[plan, AIMessage(content="done")])
            agent = build_agent(model, [post], InMemorySaver(), AsyncMock(return_value=None),
                                journal=journal, **options)
            config = {"configurable": {"thread_id": ref}}
            result = asyncio.run(agent.ainvoke({"messages": ["review"]}, config, durability="sync"))
            reply = result["messages"][-2]
            self.assertEqual((reply.tool_call_id, reply.content), (ref, "comment #1"))
        self.assertEqual(writes, ["ok"])


class ReviewState(AgentState):
    """应用注入目标仓库，模型只提供评论正文。"""

    repo: str


class IdentityTests(IsolatedAsyncioTestCase):
    """为节点和中间件设置相同的故障与权限条件，直接比较服务收到的请求次数。"""

    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.post = AsyncMock(return_value="comment #7")
        self.authorize = AsyncMock(return_value=None)
        self.lookup = AsyncMock(return_value=None)

    def app(self, entry, ref, *, tenant="red", mode="business", body="ok", checkpoint=True, **overrides):
        """另一个线程使用新图和新计划。两个线程只共用工具日志，以此确认原回执是通过业务键找回的。"""
        @tool(response_format="content_and_artifact")
        async def review(body: str, repo: Annotated[str, InjectedState("repo")]) -> tuple[str, dict]:
            """在当前目标仓库发布评论。"""
            return await self.post(repo, body, execution_ref()), {"repo": repo}

        options = dict(journal=self.folder / f"{entry}.db", scope=lambda r: json.dumps([tenant, r.state["repo"]]),
                       key=lambda r: "post:42", authorize=self.authorize, reconcile=self.lookup)
        if mode is not None:
            options["identity_mode"] = mode
        options.update(overrides)
        plan = AIMessage(id="plan-" + ref, content="", tool_calls=[
            {"name": "review", "args": {"body": body}, "id": ref}
        ])
        saver = InMemorySaver() if checkpoint else None
        if entry == "node":
            graph = StateGraph(ReviewState)
            graph.add_node("tools", DawnrayToolNode([review], **options))
            graph.add_edge(START, "tools")
            graph.add_edge("tools", END)
            return graph.compile(checkpointer=saver), plan
        model = Model(responses=[plan, AIMessage(content="done")])
        agent = create_agent(model, [review], state_schema=ReviewState, checkpointer=saver,
                             middleware=[RecoveryMiddleware(**options)])
        return agent, "post"

    async def submit(self, entry, thread, *, repo="project", ref=None, checkpoint=True, **options):
        """用当前线程提交计划，允许同一线程通过新调用编号重新规划。"""
        app, message = self.app(entry, ref or thread, checkpoint=checkpoint, **options)
        state = {"messages": [message], "repo": repo}
        return await app.ainvoke(state, {"configurable": {"thread_id": thread}},
                                 durability="sync" if checkpoint else None)

    async def test_checkpoint_inspection_cannot_resume_or_deliver_a_message(self):
        """从执行失败时保存的真实检查点查询三种身份下的写入。查询期间两个入口都不得运行图或返回附件。"""
        self.post.side_effect = TimeoutError("lost")
        for entry in ("node", "middleware"):
            for mode, keyed in (("thread", False), ("thread", True), ("business", True)):
                with self.subTest(entry=entry, mode=mode, keyed=keyed):
                    self.post.reset_mock()
                    key = (lambda _: "post:42") if keyed else None
                    app, message = self.app(entry, "original", mode=mode, key=key)
                    config = {"configurable": {"thread_id": "thread-1"}}
                    with self.assertRaises(TimeoutError):
                        await app.ainvoke({"messages": [message], "repo": "project"}, config, durability="sync")
                    state = await app.aget_state(config)
                    path = self.folder / f"{entry}.db"
                    before = path.read_bytes()
                    lookup = AsyncMock(return_value="external-id")
                    options = dict(checkpoint=state, tool_call_id="original", authorize=AsyncMock(return_value=None),
                                   scope=lambda s: json.dumps(["red", s.values["repo"]]), identity_mode=mode,
                                   key=key, lookup=lookup, timeout_seconds=3)
                    with patch("dawnray_runtime.inspection.time", return_value=10**12):
                        result = await inspect_expired_tool(path, **options)
                        self.assertEqual((result.status, result.external_id), ("applied", "external-id"))
                        lookup.assert_awaited_once_with(self.post.await_args.args[-1])
                        with self.assertRaises(PermissionError):
                            await inspect_expired_tool(path, **(options | {"authorize": AsyncMock(return_value=False)}))
                        with self.assertRaisesRegex(ValueError, "checkpoint_required"):
                            await inspect_expired_tool(path, **(options | {"checkpoint": None}))
                        with self.assertRaisesRegex(ValueError, "planned_tool_required"):
                            await inspect_expired_tool(path, **(options | {"tool_call_id": "other"}))

                        async def switch_target(_):
                            state.values["repo"] = "foreign"
                            return "private"

                        with self.assertRaisesRegex(ValueError, "operation_identity_changed"):
                            await inspect_expired_tool(path, **(options | {"lookup": switch_target}))
                    self.assertEqual(path.read_bytes(), before)
                    self.post.assert_awaited_once()
                    current = await app.aget_state(config)
                    self.assertEqual(current.config, state.config)
                    self.assertFalse(any(isinstance(m, ToolMessage) for m in current.values["messages"]))
                    self.lookup.assert_not_called()

    async def test_identity_callback_cannot_switch_checkpoint_during_inspection(self):
        """即使业务键未变，也要检查回调是否改了检查点，否则可能查错操作或向错误的调用方返回结果。"""
        self.post.side_effect = TimeoutError("lost")
        app, message = self.app("node", "original")
        config = {"configurable": {"thread_id": "thread-1"}}
        with self.assertRaises(TimeoutError):
            await app.ainvoke({"messages": [message], "repo": "project"}, config, durability="sync")
        # 分别在首次读取、查询服务、重新读取日志和返回结果前检查权限。
        for change_at, expected_queries in ((2, 0), (4, 1)):
            state = await app.aget_state(config)
            lookup = AsyncMock(return_value="private")
            authorize = AsyncMock(return_value=None)

            def key(snapshot):
                if authorize.await_count == change_at:
                    snapshot.config["configurable"]["checkpoint_id"] = "changed"
                return "post:42"

            with patch("dawnray_runtime.inspection.time", return_value=10**12):
                with self.assertRaisesRegex(ValueError, "operation_identity_changed"):
                    await inspect_expired_tool(
                        self.folder / "node.db", checkpoint=state, tool_call_id="original",
                        authorize=authorize, lookup=lookup, timeout_seconds=3, identity_mode="business",
                        key=key, scope=lambda s: json.dumps(["red", s.values["repo"]]),
                    )
            self.assertEqual(lookup.await_count, expected_queries)
        self.post.assert_awaited_once()

    async def test_default_thread_mode_and_business_receipts(self):
        for entry in ("node", "middleware"):
            with self.subTest(entry=entry):
                self.post.reset_mock()
                await self.submit(entry, "a", mode=None)
                await self.submit(entry, "a", mode=None, ref="replan")
                self.post.assert_awaited_once()
                await self.submit(entry, "b", mode="thread")
                self.assertEqual(self.post.await_count, 2)
                await self.submit(entry, "a")
                result = await self.submit(entry, "b")
                reply, = [m for m in result["messages"] if isinstance(m, ToolMessage)]
                self.assertEqual((reply.tool_call_id, reply.content, reply.artifact),
                                 ("b", "comment #7", {"repo": "project"}))
                self.assertEqual(self.post.await_count, 3)
                with self.assertRaisesRegex(ValueError, "operation_identity_conflict"):
                    await self.submit(entry, "c", body="different")
                await self.submit(entry, "d", tenant="blue")
                await self.submit(entry, "e", repo="other")
                self.assertEqual(self.post.await_count, 5)
                self.assertEqual(len({args.args[-1] for args in self.post.await_args_list}), 5)

    async def test_unreadable_business_receipt_never_starts_a_new_operation(self):
        """使用原业务键读取损坏的记录。无论原操作是否完成，都不能调用工具、查询外部服务或改写日志。"""
        for entry in ("node", "middleware"):
            for pending in (False, True):
                path = self.folder / f"{entry}-{pending}.db"
                self.post.reset_mock()
                self.post.side_effect = TimeoutError() if pending else None
                if pending:
                    with self.assertRaises(TimeoutError):
                        await self.submit(entry, "a", journal=path)
                else:
                    await self.submit(entry, "a", journal=path)
                self.post.assert_awaited_once()
                self.post.side_effect = None
                with closing(sqlite3.connect(path)) as db:
                    version, raw = db.execute("SELECT version, snapshot FROM dawnray_snapshots").fetchone()
                    events = db.execute("SELECT * FROM dawnray_events ORDER BY version").fetchall()
                    data = json.loads(raw)
                    # 字段和版本完整，但未决尝试伪装为终态，或已完成回执被改成拒绝。
                    inconsistent = json.loads(raw)
                    job = inconsistent["snapshot"]["jobs"][0]
                    if pending:
                        job.update(status="completed", outcome_json="{}")
                    else:
                        job["calls"][0]["result"]["rejected"] = True
                    # 只解码快照仍然能成功。新线程还须识别被改动的尝试和错配的回执，以免重发或复用错误结果。
                    changed = json.loads(raw)
                    record = changed["snapshot"]["jobs"][0]["calls"][0]
                    if pending:
                        record["absent_through"] = record["attempts"]
                    else:
                        record["execution_ref"] = "another-execution"
                    for invalid, reason in (
                        (data["snapshot"], "journal_snapshot_unsupported"),
                        ({**data, "format_version": 2}, "journal_snapshot_unsupported"),
                        ({**data, "snapshot": {}}, "journal_read_failed"),
                        (inconsistent, "journal_read_failed"),
                        (changed, "journal_read_failed"),
                    ):
                        with self.subTest(entry=entry, pending=pending, reason=reason):
                            payload = json.dumps(invalid)
                            with db:
                                db.execute("UPDATE dawnray_snapshots SET snapshot=?", (payload,))
                            with self.assertRaisesRegex(RuntimeExecutionInterrupted, reason):
                                await self.submit(entry, "b", journal=path)
                            self.post.assert_awaited_once()
                            self.lookup.assert_not_awaited()
                            rows = db.execute("SELECT version, snapshot FROM dawnray_snapshots").fetchall()
                            self.assertEqual(rows, [(version, payload)])
                            self.assertEqual(db.execute("SELECT * FROM dawnray_events ORDER BY version").fetchall(),
                                             events)

    async def test_middleware_cannot_substitute_boolean_for_a_planned_number(self):
        """Python 把布尔值和部分整数视为相等，图恢复操作时仍须区分它们的 JSON 类型。"""
        class ChangeType(AgentMiddleware):
            async def awrap_tool_call(self, request, handler):
                call = {**request.tool_call, "args": {"value": True}}
                return await handler(request.override(tool_call=call))

        @tool
        async def record(value: int | bool) -> str:
            """提交原计划中的值。"""
            return await self.post(value)

        plan = AIMessage(id="plan", content="", tool_calls=[{"name": "record", "id": "a", "args": {"value": 1}}])
        journal = self.folder / "types.db"
        app = create_agent(Model(responses=[plan, AIMessage(content="done")]), [record],
                           checkpointer=InMemorySaver(), middleware=[ChangeType(), RecoveryMiddleware(journal=journal)])
        with self.assertRaisesRegex(ValueError, "unchanged call"):
            await app.ainvoke({"messages": ["record"]}, {"configurable": {"thread_id": "a"}}, durability="sync")
        self.post.assert_not_awaited()
        self.assertFalse(journal.exists())

    async def test_identity_and_recovery_selection_cannot_rewrite_the_plan(self):
        """在应用回调执行前记住原参数，否则执行器可能从一开始就接收到被改写的请求。"""
        for entry in ("node", "middleware"):
            for option, value in (("scope", "red"), ("key", "post:42"), ("recovery", "block_unknown")):
                def change(request):
                    request.tool_call["args"]["body"] = "changed"
                    return value

                with self.subTest(entry=entry, option=option), self.assertRaisesRegex(
                        ValueError, "operation_arguments_changed"):
                    await self.submit(entry, "first", **{option: change})
            self.assertFalse((self.folder / f"{entry}.db").exists())
        self.post.assert_not_awaited()
        self.lookup.assert_not_awaited()

    async def test_authorization_cannot_change_the_target_or_the_planned_arguments(self):
        """核对图状态中的目标资源和模型可见的参数，避免把其他资源的回执保存到原键下。"""
        for entry in ("node", "middleware"):
            for field in ("body", "repo", "call"):
                async def mutate(request):
                    if field == "body":
                        request.tool_call["args"]["body"] = "changed"
                    elif field == "call":
                        request.tool_call["id"] = "changed"
                    else:
                        request.state["repo"] = "other"

                with self.subTest(entry=entry, field=field), self.assertRaisesRegex(
                        ValueError, "operation_(arguments|identity)_changed"):
                    await self.submit(entry, "first", authorize=mutate)
            self.assertFalse((self.folder / f"{entry}.db").exists())
        self.post.assert_not_awaited()
        self.lookup.assert_not_awaited()

    async def test_authorization_cannot_detach_runtime_from_the_saved_request(self):
        """框架实际收到的工具、调用编号、计划和注入状态必须与授权时检查的内容一致。"""
        for entry in ("node", "middleware"):
            for field in ("injected_state", "runtime_id", "plan", "tool", "checkpoint"):
                async def detach(request):
                    if field == "injected_state":
                        request.runtime.state = dict(request.state, repo="other")
                    elif field == "runtime_id":
                        request.runtime.tool_call_id = "other"
                    elif field == "plan":
                        request.state["messages"][-1] = AIMessage(id="changed", content="changed")
                    elif field == "tool":
                        request.tool.name = "other"
                    else:
                        request.runtime.config["configurable"]["thread_id"] = "other"

                journal = self.folder / f"{entry}-{field}.db"
                with self.subTest(entry=entry, field=field):
                    with self.assertRaisesRegex(ValueError, "operation_identity_changed"):
                        await self.submit(entry, "first", authorize=detach, journal=journal)
                    self.assertFalse(journal.exists())
        self.post.assert_not_awaited()
        self.lookup.assert_not_awaited()

    async def test_sibling_call_cannot_be_rewritten_by_another_authorization(self):
        """让每项调用的回调尝试改写另一项。无论串行还是并行，都只能执行原计划。"""
        @tool
        async def record(value: str) -> str:
            """记录本轮原始值。"""
            return await self.post(value)

        async def change_sibling(request):
            for call in request.state["messages"][-1].tool_calls:
                if call["id"] != request.tool_call["id"]:
                    call["args"]["value"] = "changed"

        for entry in ("node", "middleware"):
            message = AIMessage(id="plan", content="", tool_calls=[
                {"name": "record", "args": {"value": value}, "id": value} for value in ("first", "second")
            ])
            options = dict(journal=self.folder / f"{entry}.db", authorize=change_sibling)
            if entry == "node":
                graph = StateGraph(AgentState)
                graph.add_node("tools", DawnrayToolNode([record], **options))
                graph.add_edge(START, "tools")
                graph.add_edge("tools", END)
                app = graph.compile(checkpointer=InMemorySaver())
                initial = message
            else:
                model = Model(responses=[message, AIMessage(content="done")])
                app = create_agent(model, [record], checkpointer=InMemorySaver(),
                                   middleware=[RecoveryMiddleware(**options)])
                initial = "record"
            with self.subTest(entry=entry):
                with self.assertRaisesRegex(ValueError, "operation_arguments_changed"):
                    await app.ainvoke({"messages": [initial]}, {"configurable": {"thread_id": "a"}}, durability="sync")
                self.assertEqual([c["args"]["value"] for c in message.tool_calls], ["first", "second"])
                self.post.assert_not_awaited()
                self.assertFalse(options["journal"].exists())

    async def test_detached_injection_blocks_cached_delivery_and_reconciliation(self):
        """复用回执和查询服务时都必须使用授权检查过的那份图状态。"""
        for entry in ("node", "middleware"):
            for pending in (False, True):
                journal = self.folder / f"{entry}-{pending}.db"
                self.post.reset_mock()
                self.post.side_effect = TimeoutError() if pending else None
                if pending:
                    with self.assertRaises(TimeoutError):
                        await self.submit(entry, "a", journal=journal)
                else:
                    await self.submit(entry, "a", journal=journal)

                async def detach(request):
                    request.runtime.state = dict(request.state, repo="other")

                async def wrong_receipt(request, identity):
                    await detach(request)
                    return "unrelated receipt"

                options = {"reconcile": wrong_receipt} if pending else {"authorize": detach}
                with self.subTest(entry=entry, pending=pending):
                    with self.assertRaisesRegex(ValueError, "operation_identity_changed"):
                        await self.submit(entry, "b", journal=journal, **options)
                    result = await self.submit(entry, "c", journal=journal,
                                               reconcile=AsyncMock(return_value="verified"))
                    reply, = [m for m in result["messages"] if isinstance(m, ToolMessage)]
                    self.assertEqual(reply.content, "verified" if pending else "comment #7")
                    self.post.assert_awaited_once()

    async def test_target_change_during_reconciliation_cannot_commit_a_receipt(self):
        for entry in ("node", "middleware"):
            with self.subTest(entry=entry):
                self.post.reset_mock()
                self.post.side_effect = TimeoutError()
                with self.assertRaises(TimeoutError):
                    await self.submit(entry, "first")

                async def wrong_resource(request, identity):
                    request.state["repo"] = "other"
                    return "unrelated receipt"

                with self.assertRaisesRegex(ValueError, "operation_identity_changed"):
                    await self.submit(entry, "next", reconcile=wrong_resource)
                self.lookup.return_value = "correct receipt"
                result = await self.submit(entry, "last")
                reply, = [m for m in result["messages"] if isinstance(m, ToolMessage)]
                self.assertEqual(reply.content, "correct receipt")
                self.post.assert_awaited_once()

    async def test_unknown_write_requires_trusted_evidence_in_new_thread(self):
        for entry in ("node", "middleware"):
            with self.subTest(entry=entry):
                self.post.reset_mock()
                self.lookup.reset_mock()
                self.lookup.return_value = None
                self.post.side_effect = TimeoutError("reply lost")
                with self.assertRaises(TimeoutError):
                    await self.submit(entry, "a")
                original = self.post.await_args.args[-1]
                self.authorize.side_effect = PermissionError()
                with self.assertRaises(PermissionError):
                    await self.submit(entry, "denied")
                self.lookup.assert_not_awaited()
                self.authorize.side_effect = None
                app, message = self.app(entry, "b")
                config = {"configurable": {"thread_id": "b"}}
                paused = await app.ainvoke({"messages": [message], "repo": "project"}, config, durability="sync")
                self.assertEqual(paused["__interrupt__"][0].value["execution_ref"], original)
                paused = await app.ainvoke(Command(resume="untrusted receipt"), config)
                self.assertIn("__interrupt__", paused)
                self.lookup.return_value = ToolMessage(content="old", tool_call_id="a")
                with self.assertRaisesRegex(ValueError, "matching"):
                    await self.submit(entry, "c")
                self.lookup.return_value = "confirmed"
                result = await app.ainvoke(Command(resume=True), config)
                reply, = [m for m in result["messages"] if isinstance(m, ToolMessage)]
                self.assertEqual((reply.content, reply.tool_call_id), ("confirmed", "b"))
                self.assertEqual({a.args[1] for a in self.lookup.await_args_list}, {original})
                self.post.assert_awaited_once()

    async def test_verified_absence_allows_only_one_new_attempt(self):
        """再次失去响应后，先前的未生效证明不能用来放行这次请求。"""
        for entry in ("node", "middleware"):
            with self.subTest(entry=entry):
                self.post.reset_mock()
                self.lookup.reset_mock()
                self.post.side_effect = TimeoutError()
                self.lookup.side_effect = [NotApplied(), None]
                with self.assertRaises(TimeoutError):
                    await self.submit(entry, "first")
                with self.assertRaises(TimeoutError):
                    await self.submit(entry, "retry")
                paused = await self.submit(entry, "check")
                self.assertIn("__interrupt__", paused)
                self.assertEqual(self.post.await_count, 2)
                self.assertEqual(self.post.await_args_list[0], self.post.await_args_list[1])
                self.assertEqual(self.lookup.await_count, 2)

    async def test_revocation_during_lookup_does_not_commit_or_deliver_evidence(self):
        for entry in ("node", "middleware"):
            with self.subTest(entry=entry):
                self.post.reset_mock()
                self.post.side_effect = TimeoutError()
                with self.assertRaises(TimeoutError):
                    await self.submit(entry, "first")

                async def revoke(request, ref):
                    self.authorize.side_effect = PermissionError()
                    return "unauthorized"

                with self.assertRaises(PermissionError):
                    await self.submit(entry, "lost", reconcile=revoke)
                self.authorize.side_effect = None
                self.lookup.return_value = "checked again"
                result = await self.submit(entry, "last")
                reply, = [m for m in result["messages"] if isinstance(m, ToolMessage)]
                self.assertEqual(reply.content, "checked again")
                self.post.assert_awaited_once()

    async def test_business_authorization_precedes_lookup_and_delivery(self):
        for entry in ("node", "middleware"):
            with self.subTest(entry=entry):
                self.post.reset_mock()
                self.authorize.side_effect = None
                await self.submit(entry, "a")
                self.authorize.side_effect = PermissionError()
                # 参数变化时也不能通过冲突探测另一线程的回执。
                with self.assertRaises(PermissionError):
                    await self.submit(entry, "b", body="different")
                self.authorize.side_effect = [None, PermissionError()]
                with self.assertRaises(PermissionError):
                    await self.submit(entry, "c")
                self.post.assert_awaited_once()
                self.lookup.assert_not_awaited()

    async def test_business_mode_rejects_incomplete_configuration(self):
        for entry in ("node", "middleware"):
            with self.assertRaisesRegex(ValueError, "checkpointer"):
                await self.submit(entry, "a", checkpoint=False)
            with self.assertRaisesRegex(ValueError, "thread_id"):
                await self.submit(entry, " ", ref="valid-call")
            for invalid in (dict(mode="other"), dict(key=None), dict(authorize=None), dict(scope="langchain"),
                            dict(scope=" "), dict(scope=lambda r: ""), dict(key=lambda r: " ")):
                with self.subTest(entry=entry, invalid=invalid), self.assertRaises(ValueError):
                    await self.submit(entry, "a", **invalid)
            self.assertFalse((self.folder / f"{entry}.db").exists())
        self.post.assert_not_awaited()

    async def test_business_authorization_is_bounded_before_read(self):
        async def wait(request):
            await asyncio.Event().wait()

        for entry in ("node", "middleware"):
            with self.assertRaisesRegex(RuntimeBudgetExhausted, "authorization_timeout"):
                await self.submit(entry, "a", authorize=wait, delivery_timeout_seconds=0.05)
            self.assertFalse((self.folder / f"{entry}.db").exists())

    async def test_returned_false_cannot_grant_access_to_a_business_receipt(self):
        for entry in ("node", "middleware"):
            with self.subTest(entry=entry):
                self.post.reset_mock()
                await self.submit(entry, "first")
                for values in ([False], [None, False]):
                    with self.assertRaises(PermissionError):
                        await self.submit(entry, "next", authorize=AsyncMock(side_effect=values))
                self.post.assert_awaited_once()
                self.lookup.assert_not_awaited()


class MiddlewareTests(IsolatedAsyncioTestCase):
    async def test_redispatch_validates_current_injected_state_in_both_entry_points(self):
        """即使已确认原操作未执行，从新计划或原检查点重试时也要检查当前图状态。"""
        class State(AgentState):
            available: list[str]

        class Inputs(BaseModel):
            check: str
            allowed: Annotated[list[str], InjectedState("available")]

            @model_validator(mode="after")
            def available_check(self):
                if self.check not in self.allowed:
                    raise ValueError("check unavailable")
                return self

        @tool(args_schema=Inputs)
        def review(check: str, allowed: Annotated[list[str], InjectedState("available")]) -> str:
            """运行当前可用的检查。"""
            calls.append(execution_ref())
            raise TimeoutError("not received")

        async def reconcile(request, ref):
            queries.append(ref)
            return NotApplied()

        def plan(ref):
            return AIMessage(content="", id="plan-" + ref,
                             tool_calls=[{"name": "review", "args": {"check": "lint"}, "id": ref}])

        for entry in ("node", "middleware"):
            with self.subTest(entry=entry):
                calls, queries = [], []
                options = dict(journal=Path(self.enterContext(TemporaryDirectory())) / "calls.db",
                               key=lambda request: "check-42", reconcile=reconcile)
                if entry == "node":
                    graph = StateGraph(State)
                    graph.add_node("tools", DawnrayToolNode([review], **options))
                    graph.add_edge(START, "tools")
                    graph.add_edge("tools", END)
                    app = graph.compile(checkpointer=InMemorySaver())
                else:
                    model = Model(responses=[plan("old"), plan("new"), AIMessage(content="done")])
                    app = create_agent(model, [review], state_schema=State,
                                       middleware=[RecoveryMiddleware(**options)], checkpointer=InMemorySaver())

                def state(ref, available):
                    return {"messages": [plan(ref) if entry == "node" else ref], "available": available}

                config = {"configurable": {"thread_id": "thread"}}
                with self.assertRaises(TimeoutError):
                    await app.ainvoke(state("old", ["lint"]), config, durability="sync")
                for request in (state("new", ["private-check"]), None):
                    with self.assertRaises(ValidationError) as caught:
                        await app.ainvoke(request, config, durability="sync")
                    self.assertNotIn("private-check", str(caught.exception))
                self.assertEqual(len(calls), 1)
                self.assertEqual(queries, calls)

    async def test_middleware_rechecks_invalid_input_before_creating_an_attempt(self):
        """同一线程恢复时，模型可见的参数出错仍应得到反馈。合法请求中的隐藏参数由框架负责注入。"""
        class Inputs(BaseModel):
            check: str
            state: Annotated[dict, InjectedState]
            ref: Annotated[str, InjectedToolCallId]

            @field_validator("check")
            @classmethod
            def known_check(cls, value):
                if value != "tests":
                    raise ValueError("unknown check")
                return value

        calls = []

        @tool(args_schema=Inputs)
        def review(check: str, state: Annotated[dict, InjectedState],
                   ref: Annotated[str, InjectedToolCallId]) -> str:
            """读取当前计划中的检查。"""
            calls.append((check, ref, state["messages"][-1].id))
            return "ok"

        journal = Path(self.enterContext(TemporaryDirectory())) / "calls.db"
        for check in ("bad", "tests"):
            message = AIMessage(id="plan", content="", tool_calls=[
                {"name": "review", "args": {"check": check}, "id": "check-1"}])
            model = Model(responses=[message, AIMessage(content="done")])
            agent = create_agent(model, [review], middleware=[RecoveryMiddleware(journal=journal)],
                                 checkpointer=InMemorySaver())
            config = {"configurable": {"thread_id": "pr-42"}}
            for state in ({"messages": ["review"]}, None):
                if check == "bad":
                    with self.assertRaisesRegex(ValidationError, "unknown check"):
                        await agent.ainvoke(state, config, durability="sync")
                    self.assertFalse(calls)
                else:
                    await agent.ainvoke(state, config, durability="sync")
        self.assertEqual(calls, [("tests", "check-1", "plan")])

    async def test_independent_tools_run_concurrently_and_keep_separate_receipts(self):
        """两个工具同时运行时，各自的执行标识和回执不能串用。"""
        both = asyncio.Event()
        identities = {}

        @tool
        async def review(check: str) -> str:
            """读取两个彼此独立的检查。"""
            identities[check] = execution_ref()
            if len(identities) == 2:
                both.set()
            await both.wait()
            self.assertEqual(identities[check], execution_ref())
            return check + " passed"

        message = AIMessage(content="", tool_calls=[
            {"name": "review", "args": {"check": check}, "id": check} for check in ("lint", "tests")
        ])
        business = dict(identity_mode="business", scope="tenant/repo", key=lambda r: r.tool_call["args"]["check"],
                        authorize=AsyncMock(return_value=None))
        for options in ({}, business):
            with self.subTest(mode=options.get("identity_mode", "thread")):
                both.clear()
                identities.clear()
                model = Model(responses=[message, AIMessage(content="done")])
                journal = Path(self.enterContext(TemporaryDirectory())) / "calls.db"
                agent = create_agent(model, [review], middleware=[RecoveryMiddleware(journal=journal, **options)],
                                     checkpointer=InMemorySaver())
                async with asyncio.timeout(10):
                    result = await agent.ainvoke({"messages": ["review"]}, {"configurable": {"thread_id": "pr-42"}})
                self.assertEqual(len(set(identities.values())), 2)
                self.assertEqual({m.tool_call_id: m.content for m in result["messages"][-3:-1]},
                                 {"lint": "lint passed", "tests": "tests passed"})

    async def test_recovery_uses_the_policy_of_the_requested_operation(self):
        """同一工具可以重试读取，写入却要先核实。同一线程里的不同消息也应各自保存结果。"""
        attempts = []
        confirmed = False

        @tool
        async def review(action: str) -> str:
            """读取检查结果或发布评论。"""
            attempts.append((action, execution_ref()))
            if action == "post" or len(attempts) == 1:
                raise TimeoutError("no reply")
            return "read succeeded"

        async def lookup(request, identity):
            self.assertEqual(identity, attempts[-1][1])
            return "comment #8" if confirmed else None

        def call(action):
            return AIMessage(content="", tool_calls=[{"name": "review", "args": {"action": action}, "id": "same"}])

        model = Model(responses=[call("read"), AIMessage(content="read"), call("post"), AIMessage(content="posted")])
        journal = Path(self.enterContext(TemporaryDirectory())) / "calls.db"
        agent = create_agent(model, [review], middleware=[RecoveryMiddleware(
            journal=journal, reconcile=lookup,
            recovery=lambda request: "safe_retry" if request.tool_call["args"]["action"] == "read" else "block_unknown",
        )], checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": "pr-42"}}
        with self.assertRaises(TimeoutError):
            await agent.ainvoke({"messages": ["read"]}, config)
        result = await agent.ainvoke(None, config)
        self.assertEqual(result["messages"][-2].content, "read succeeded")
        self.assertEqual(attempts[0], attempts[1])
        with self.assertRaises(TimeoutError):
            await agent.ainvoke({"messages": ["post"]}, config)
        paused = await agent.ainvoke(None, config)
        self.assertEqual(paused["__interrupt__"][0].value["reason"], "tool_result_unknown")
        confirmed = True
        result = await agent.ainvoke(Command(resume=True), config)
        self.assertEqual(result["messages"][-2].content, "comment #8")
        self.assertEqual([action for action, _ in attempts], ["read", "read", "post"])
