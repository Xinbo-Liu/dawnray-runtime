"""从 LangGraph 保存的检查点恢复，对照服务端的实际记录，检查超时或中断后是否重复执行。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated
from unittest import IsolatedAsyncioTestCase

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import InjectedState, ToolRuntime
from langgraph.prebuilt.tool_node import ToolInvocationError
from langgraph.types import Command
from pydantic import BaseModel, ValidationError, field_validator, model_validator

from dawnray_runtime.errors import RuntimeExecutionInterrupted
from langchain_dawnray import DawnrayToolNode, execution_ref


def plan(*actions, turn="review"):
    """每个动作使用独立的模型调用编号。"""
    return {"messages": [AIMessage(id=turn, content="", tool_calls=[
        {"name": "review", "args": {"action": action}, "id": f"{turn}-{index}"}
        for index, action in enumerate(actions)
    ])]}


class NodeTests(IsolatedAsyncioTestCase):
    """更换图实例后，只保留检查点和文件日志，确保恢复不依赖原进程的内存。"""

    def setUp(self):
        self.journal = Path(self.enterContext(TemporaryDirectory())) / "calls.db"
        self.saver = InMemorySaver()
        self.config = {"configurable": {"thread_id": "thread"}}

    def graph(self, review, **options):
        builder = StateGraph(MessagesState)
        builder.add_node("tools", DawnrayToolNode([review], journal=self.journal, **options))
        builder.add_edge(START, "tools")
        builder.add_edge("tools", END)
        return builder.compile(checkpointer=self.saver)

    async def test_missing_reply_pauses_the_batch_until_verified(self):
        """核实评论后才允许通知。同批工具的回执要等节点返回后才会出现在图的消息中。"""
        steps = []
        receipts = {}
        available = False

        @tool
        async def review(action: str, runtime: ToolRuntime) -> str:
            """读取、发布或通知。"""
            steps.append((action, runtime.tool_call_id))
            if action == "post":
                receipts[execution_ref()] = "comment #7"
                raise TimeoutError("reply lost")
            if action == "notify":
                self.assertFalse(any(isinstance(m, ToolMessage) for m in runtime.state["messages"]))
            return action

        async def lookup(request, identity):
            self.assertEqual(request.tool_call["args"], {"action": "post"})
            return receipts[identity] if available else None

        node = self.graph(review, reconcile=lookup)
        with self.assertRaises(TimeoutError):
            await node.ainvoke(plan("read", "post", "notify"), self.config, durability="sync")
        restored = self.graph(review, reconcile=lookup)
        paused = await restored.ainvoke(None, self.config)
        self.assertEqual(paused["__interrupt__"][0].value["execution_ref"], next(iter(receipts)))
        paused = await restored.ainvoke(Command(resume="untrusted result"), self.config)
        self.assertEqual(paused["__interrupt__"][0].value["tool_call_id"], "review-1")
        self.assertEqual(steps, [("read", "review-0"), ("post", "review-1")])
        available = True
        result = await restored.ainvoke(Command(resume=True), self.config)
        self.assertEqual(steps, [("read", "review-0"), ("post", "review-1"), ("notify", "review-2")])
        self.assertEqual([(m.tool_call_id, m.content) for m in result["messages"][1:]],
                         [("review-0", "read"), ("review-1", "comment #7"), ("review-2", "notify")])

    async def test_replanned_call_reuses_receipt_only_when_authorized(self):
        attempts = []
        allowed = True

        @tool
        def review(action: str) -> ToolMessage:
            """带 JSON 附件的结果。"""
            attempts.append(execution_ref())
            return ToolMessage(content=action, artifact={"n": 2}, tool_call_id="review-0")

        async def authorize(request):
            if not allowed:
                raise PermissionError

        graph = self.graph(review, key=lambda request: "post:42", authorize=authorize)
        await graph.ainvoke(plan("post"), self.config)
        allowed = False
        with self.assertRaises(PermissionError):
            await graph.ainvoke(plan("post", turn="again"), self.config)
        allowed = True
        result = await graph.ainvoke(None, self.config)
        reply = result["messages"][-1]
        self.assertEqual((reply.tool_call_id, reply.artifact), ("again-0", {"n": 2}))
        self.assertEqual(len(attempts), 1)
        self.saver = InMemorySaver()
        separate = self.graph(review, key=lambda request: "post:42", scope="another tenant")
        await separate.ainvoke(plan("post"), self.config)
        self.assertEqual(len(set(attempts)), 2)

    async def test_thread_keys_still_find_unversioned_records_and_refuse_replay(self):
        """检查线程模式下两种键生成的根任务标识。哈希算法一旦改变，就可能找不到旧回执而重复写入。"""
        writes = []

        @tool
        def review(action: str) -> str:
            """外部服务不去重，逐次记录调用。"""
            writes.append(action)
            return "posted"

        for key, digest in (
            (None, "373052d8bb14930f18b57047132fd3e8f0e0abebe2d52f6cfa27ced0fdd209f6"),
            (lambda request: "post:42", "6abdd2474286e63fac3f00eb064fd44cf54f2fc63e9c90c9d788a7bd636a3733"),
        ):
            with self.subTest(digest=digest):
                self.saver = InMemorySaver()
                await self.graph(review, key=key).ainvoke(plan("post"), self.config)
                root = "operation_" + digest
                with closing(sqlite3.connect(self.journal)) as db, db:
                    row = db.execute("SELECT snapshot FROM dawnray_snapshots WHERE root_ref=?", (root,)).fetchone()
                    self.assertIsNotNone(row)
                    old = json.dumps(json.loads(row[0])["snapshot"])
                    db.execute("UPDATE dawnray_snapshots SET snapshot=? WHERE root_ref=?", (old, root))
                self.saver = InMemorySaver()
                with self.assertRaisesRegex(RuntimeExecutionInterrupted, "journal_snapshot_unsupported"):
                    await self.graph(review, key=key).ainvoke(plan("post"), self.config)
        self.assertEqual(writes, ["post", "post"])

    async def test_conflicting_receipt_stops_notification_until_corrected(self):
        """即使编号正确，另一工具的回执也不能证明本次写入成功，后续操作仍须等待。"""
        actions = []
        supplied_name = "archive"

        @tool
        async def review(action: str) -> str:
            """发布或通知。"""
            actions.append(action)
            if action == "post":
                raise TimeoutError
            return "notified"

        async def lookup(request, identity):
            return ToolMessage(content="comment #7", name=supplied_name,
                               tool_call_id=request.tool_call["id"])

        graph = self.graph(review, reconcile=lookup)
        with self.assertRaises(TimeoutError):
            await graph.ainvoke(plan("post", "notify"), self.config, durability="sync")
        with self.assertRaisesRegex(ValueError, "matching"):
            await graph.ainvoke(None, self.config, durability="sync")
        self.assertEqual(actions, ["post"])
        supplied_name = None
        resumed = await graph.ainvoke(None, self.config, durability="sync")
        self.assertEqual(resumed["messages"][-2].name, "review")
        self.assertEqual(actions, ["post", "notify"])

    async def test_missing_checkpointer_fails_before_first_tool(self):
        @tool
        def review(action: str) -> str:
            """缺少检查点时禁止派发。"""
            self.fail("unexpected dispatch")

        async def authorize(request):
            self.fail("unexpected authorization")

        self.saver = None
        business = dict(identity_mode="business", scope="tenant", key=lambda request: "post", authorize=authorize)
        for options in ({}, business):
            with self.assertRaisesRegex(ValueError, "checkpointer"):
                await self.graph(review, **options).ainvoke(plan("post"), self.config)
        self.saver = InMemorySaver()
        with self.assertRaisesRegex(ValueError, "thread_id"):
            await self.graph(review, **business).ainvoke(plan("post"), {"configurable": {"thread_id": "  "}})
        self.assertFalse(self.journal.exists())

    async def test_invalid_model_arguments_do_not_create_an_unknown_write(self):
        @tool
        def review(action: int) -> str:
            """仅接收整数编号。"""
            self.fail("unexpected dispatch")

        graph = self.graph(review)
        for state in (plan("bad"), None):
            with self.assertRaises(ValidationError):
                await graph.ainvoke(state, self.config, durability="sync")

    async def test_duplicate_call_ids_rejected_before_first_dispatch(self):
        @tool
        def review(action: str) -> str:
            """不允许派发。"""
            self.fail("duplicate IDs")

        state = plan("read", "post")
        state["messages"][0].tool_calls[1]["id"] = "review-0"
        with self.assertRaisesRegex(ValueError, "unique"):
            await self.graph(review).ainvoke(state, self.config)

    async def test_custom_validation_is_preserved_before_dispatch(self):
        class Args(BaseModel):
            action: str

            @field_validator("action")
            @classmethod
            def allowed(cls, action):
                if action not in {"read", "post"}:
                    raise ValueError("unknown action")
                return action

        @tool(args_schema=Args)
        def review(action: str) -> str:
            """只允许已登记的动作。"""
            self.fail("unexpected dispatch")

        graph = self.graph(review)
        for state in (plan("bad"), None):
            with self.assertRaisesRegex(ValidationError, "unknown action"):
                await graph.ainvoke(state, self.config, durability="sync")

    async def test_injected_fields_preserve_field_and_model_checks(self):
        """校验时使用实际的调用编号和图状态。计划有误时，外部服务不应收到请求。"""
        class Args(BaseModel):
            action: str
            ref: Annotated[str, InjectedToolCallId]
            history: Annotated[list, InjectedState("messages")]

            @field_validator("action")
            @classmethod
            def allowed(cls, value):
                if value == "bad":
                    raise ValueError("unknown action")
                return value

            @model_validator(mode="after")
            def matches_plan(self):
                if self.action != "read" or self.ref != self.history[-1].tool_calls[0]["id"]:
                    raise ValueError("action does not match the plan")
                return self

        calls = []

        @tool(args_schema=Args)
        def review(action: str, ref: Annotated[str, InjectedToolCallId],
                   history: Annotated[list, InjectedState("messages")]) -> str:
            """记录通过校验的调用。"""
            calls.append((action, ref, history[-1].id))
            return "ok"

        graph = self.graph(review)
        for action in ("bad", "post"):
            config = {"configurable": {"thread_id": action}}
            for state in (plan(action), None):
                with self.assertRaises(ValidationError) as caught:
                    await graph.ainvoke(state, config, durability="sync")
                self.assertNotIn("history", str(caught.exception.errors()))
        self.assertEqual(calls, [])
        await graph.ainvoke(plan("read"), self.config, durability="sync")
        await graph.ainvoke(None, self.config, durability="sync")
        self.assertEqual(calls, [("read", "review-0", "review")])

    async def test_validation_error_after_handler_entry_still_needs_confirmation(self):
        """工具可能已经写入成功，只是在校验响应时出错。若误判为输入校验失败，就可能重复写入。"""
        class Response(BaseModel):
            number: int

        calls = []

        @tool
        def review(action: str, state: Annotated[dict, InjectedState]) -> str:
            """执行动作后校验外部响应。"""
            calls.append(action)
            return str(Response.model_validate({"number": "invalid"}))

        graph = self.graph(review)
        with self.assertRaisesRegex(ToolInvocationError, "number"):
            await graph.ainvoke(plan("post", "notify"), self.config, durability="sync")
        result = await graph.ainvoke(None, self.config, durability="sync")
        self.assertEqual(result["__interrupt__"][0].value["reason"], "tool_result_unknown")
        self.assertEqual(calls, ["post"])
