"""原生 create_agent、离线模型和真实工具钩子的交叉验证。"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated
from unittest import IsolatedAsyncioTestCase

from langchain.agents import AgentState, create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import InjectedState
from langgraph.types import Command
from pydantic import BaseModel, ValidationError, field_validator, model_validator

from dawnray_runtime.execution import NotApplied
from langchain_dawnray import DawnrayToolNode, execution_ref
from langchain_dawnray.middleware import RecoveryMiddleware


class Model(FakeMessagesListChatModel):
    """固定返回工具调用和最终消息，无需模型服务。"""

    def bind_tools(self, tools, **kwargs):
        return self


class MiddlewareTests(IsolatedAsyncioTestCase):
    async def test_redispatch_validates_current_injected_state_in_both_entry_points(self):
        """同一业务键已确认未执行时，新计划和检查点恢复都要校验当前图状态。"""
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
        """同一线程恢复时仍应返回可见参数错误，正确调用由框架注入隐藏参数。"""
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
        """并发进入两个工具，每项保有自己的执行身份和回执。"""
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
        model = Model(responses=[message, AIMessage(content="done")])
        journal = Path(self.enterContext(TemporaryDirectory())) / "calls.db"
        agent = create_agent(model, [review], middleware=[RecoveryMiddleware(journal=journal)],
                             checkpointer=InMemorySaver())
        async with asyncio.timeout(10):
            result = await agent.ainvoke({"messages": ["review"]}, {"configurable": {"thread_id": "pr-42"}})
        self.assertEqual(len(set(identities.values())), 2)
        self.assertEqual({m.tool_call_id: m.content for m in result["messages"][-3:-1]},
                         {"lint": "lint passed", "tests": "tests passed"})

    async def test_recovery_uses_the_policy_of_the_requested_operation(self):
        """同一工具的读允许再试，写必须核实，同一个线程的不同消息隔离。"""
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
