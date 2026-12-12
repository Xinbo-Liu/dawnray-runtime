"""父任务委派两个测试套件的统计工作，再汇总各分片通过的测试数。"""

import asyncio
import json

from _review import TEST_SUITES, summary
from _support import call, run_demo, turn

from dawnray_runtime.local import LocalTools
from dawnray_runtime.native_model import ModelRequest, ModelTurn
from dawnray_runtime.state import RuntimeLimits


def respond(request: ModelRequest) -> ModelTurn:
    """子任务读取各自的测试分片，父任务按委派返回的任务编号等待所有结果。"""
    if request.trace_id != "root":
        report = json.loads(request.messages[0].content_text)
        passed = sum(report["shards"])
        print(f"{report['suite']}: {passed} passed")
        return turn(answer=str(passed))

    children = [json.loads(m.content_text)["job_ref"] for m in request.messages if m.tool_ref == "agent.delegate"]
    if not children:
        return turn(*(call(f"count-{suite}", "agent.delegate", role="reader",
                           goal=json.dumps({"suite": suite, "shards": shards}))
                      for suite, shards in TEST_SUITES.items()))

    receipts = [json.loads(m.content_text) for m in request.messages if m.tool_ref == "agent.wait"]
    if not receipts:
        return turn(*(call(f"wait-{i}", "agent.wait", job_ref=ref) for i, ref in enumerate(children)))
    for receipt in receipts:
        if receipt["status"] != "completed":
            raise RuntimeError(receipt["reason"] or receipt["status"])
    passed = sum(int(receipt["result"]["answer"]) for receipt in receipts)
    answer = f"tests: {passed} passed"
    if len(receipts) != len(TEST_SUITES) or answer != summary("tests"):
        raise RuntimeError("Expected one result per suite and the full test count")
    return turn(answer=answer)


if __name__ == "__main__":
    # 父任务请求委派、等待、作答共三轮，每个子任务作答一轮。
    count = len(TEST_SUITES)
    budget = RuntimeLimits(model_calls=3 + count, tool_calls=2 * count, delegations=count, delegation_depth=1)
    asyncio.run(run_demo("Summarize the test suites for this pull request.", respond, LocalTools(), budget))
