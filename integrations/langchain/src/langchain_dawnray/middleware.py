"""通过 LangChain 的异步工具钩子保护单次调用。"""

from langchain.agents.middleware import AgentMiddleware

from langchain_dawnray._recovery import _Recovery


class RecoveryMiddleware(_Recovery, AgentMiddleware):
    """按单个调用核实和恢复，保留 create_agent 对同批其他工具的并发调度。"""
