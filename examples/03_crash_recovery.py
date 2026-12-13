"""读完第二项 CI 检查后模拟进程退出，再由新进程接手同一次 PR 审查。"""

import asyncio
import json
import os
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory

from _review import CHECKS, CheckReader, summary
from _support import call, snapshot, turn

from dawnray_runtime.engine import RuntimeEngine
from dawnray_runtime.local import AllowAllAccess, ScriptedModel
from dawnray_runtime.native_model import MessageRole, ModelRequest, ModelTurn, ToolCall
from dawnray_runtime.snapshot import dumps_snapshot, loads_snapshot
from dawnray_runtime.state import (
    JobStatus,
    RuntimeEvent,
    RuntimeJob,
    RuntimeSnapshot,
    ToolResult,
)
from dawnray_runtime.tool_catalog import ToolRecovery

CRASH = 42
INTERRUPTED_CHECK = "tests"


@dataclass
class FileJournal:
    """每次只有一个进程在写入，完整写入临时文件后再替换上一次快照。"""

    path: Path

    async def save(self, snapshot: RuntimeSnapshot, event: RuntimeEvent, *,
                   expected: RuntimeSnapshot | None = None) -> None:
        """在引擎继续执行前保存当前进度。"""
        if self.path.exists() and loads_snapshot(self.path.read_text(encoding="utf-8")) != expected:
            raise ValueError("journal_stale_writer")
        staged = self.path.with_suffix(".tmp")
        staged.write_text(dumps_snapshot(snapshot), encoding="utf-8")
        staged.replace(self.path)


def plan(request: ModelRequest) -> ModelTurn:
    """同一轮请求全部检查，下一轮汇总工具返回的结果。"""
    replies = [m.content_text for m in request.messages if m.role is MessageRole.TOOL]
    if replies:
        return turn(answer=" | ".join(replies))
    return turn(*(call(name, "pull_request", action="read_check", check=name) for name in CHECKS))


class InterruptingReader(CheckReader):
    """记录本进程实际读取的检查，首次运行时在返回测试结果前退出。"""

    def __init__(self, policy: ToolRecovery) -> None:
        """两种策略在相同位置中断，用来对比恢复后实际执行的调用。"""
        super().__init__(policy)
        self.reads: list[str] = []

    async def execute(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """检查已经读完时，引擎的快照中仍然只有这次调用的开始记录。"""
        check = json.loads(call.arguments_json)["check"]
        record = job.record_for(call)
        self.reads.append(check)
        result = await super().execute(job, call)
        print(f"  Read {check} (attempt {record.attempts})", flush=True)
        if check == INTERRUPTED_CHECK and record.attempts == 1:
            print("  Worker stopped before saving the result.", flush=True)
            os._exit(CRASH)
        return result


def worker(path: Path, policy: ToolRecovery) -> None:
    """恢复时先检查磁盘中的记录，再核对新进程实际执行的操作和最终结果。"""
    checks = list(CHECKS)
    index = checks.index(INTERRUPTED_CHECK)
    if path.exists():
        state = loads_snapshot(path.read_text(encoding="utf-8"))
        calls = state.job(state.root_ref).calls
        progress = [(r.call.call_ref, r.state) for r in calls]
        print("  Restored:", ", ".join(f"{name}={status}" for name, status in progress))
        states = ["completed"] * index + ["running"] + ["pending"] * (len(checks) - index - 1)
        if progress != list(zip(checks, states, strict=True)):
            raise RuntimeError(f"Unexpected progress after restart: {progress}")
    else:
        state = snapshot("Summarize the CI checks on this pull request.")

    reader = InterruptingReader(policy)
    engine = RuntimeEngine(
        state, model=ScriptedModel(plan), journal=FileJournal(path),
        tools=reader, authorization=AllowAllAccess(),
    )
    result = asyncio.run(engine.run())
    root = result.job(result.root_ref)
    expected: tuple[JobStatus, int, str | None, list[str]]
    if policy == "safe_retry":
        # 已保存的结果直接复用，重试中断的那一项后继续读取剩余检查。
        expected = (JobStatus.COMPLETED, len(checks) + 1, None, checks[index:])
        if root.messages[-1].content_text != " | ".join(map(summary, checks)):
            raise RuntimeError("The review is missing a saved or resumed check")
    else:
        expected = (JobStatus.BLOCKED, index + 1, "tool_result_unknown", [])
    actual = (root.status, result.tool_calls, root.reason, reader.reads)
    if actual != expected:
        raise RuntimeError(f"{policy} expected {expected}, got {actual}")
    print(f"  {root.status} after {result.tool_calls} attempts: {root.reason or root.messages[-1].content_text}")


def demo(policy: ToolRecovery) -> None:
    """第一个进程中断后启动第二个进程，两者使用同一份快照。"""
    print(f"\n[{policy}]", flush=True)
    with TemporaryDirectory() as directory:
        path = Path(directory) / "snapshot.json"
        for expected in (CRASH, 0):
            process = get_context("spawn").Process(target=worker, args=(path, policy))
            process.start()
            process.join(30)
            if process.is_alive():
                process.terminate()
                process.join()
                raise TimeoutError("The review worker did not finish in 30 seconds")
            if process.exitcode != expected:
                raise RuntimeError(f"unexpected worker exit code {process.exitcode}")


if __name__ == "__main__":
    demo("safe_retry")
    demo("block_unknown")
