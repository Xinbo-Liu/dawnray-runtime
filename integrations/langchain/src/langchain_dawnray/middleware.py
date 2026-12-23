"""接入 LangChain 的异步工具调用，在不改变框架调度方式的前提下分别恢复每项操作。"""

from langchain.agents.middleware import AgentMiddleware

from langchain_dawnray._recovery import _Recovery


class RecoveryMiddleware(_Recovery, AgentMiddleware):
    """create_agent 仍可并行执行其他工具。只有彼此独立的调用才适合用中间件分别核实和恢复。"""
