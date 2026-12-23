"""模型提出调用时记录当时允许的操作，实际执行前再比对目录和处理器，避免用旧计划调用已被替换的工具。"""

from collections.abc import Iterable

from dawnray_runtime.errors import ModelResponseInvalid
from dawnray_runtime.execution_ports import RuntimeToolsPort
from dawnray_runtime.native_model import (
    ModelRequest,
    StructuredModelRequest,
    ToolCall,
    read_json_object,
)
from dawnray_runtime.state import CallRecord, RuntimeJob, ToolResult
from dawnray_runtime.tool_catalog import (
    ToolArgumentIssue,
    ToolBinding,
    ToolCatalogError,
    ToolSpec,
    validate_tool_bindings,
)
from dawnray_runtime.tool_specs import _CONTEXT, _DELEGATE, _READ, _WAIT

type Binding = ToolBinding[RuntimeJob, ToolCall, ToolResult]
type Rejection = ToolCatalogError | tuple[ToolArgumentIssue, ...] | None

_ARGUMENT_ERRORS = {
    _DELEGATE.tool_ref: "委派参数或深度不符合允许范围。",
    _READ.tool_ref: "该子任务引用不属于当前任务。",
    _WAIT.tool_ref: "该子任务引用不属于当前任务。",
    _CONTEXT.tool_ref: "上下文索引或分页参数不符合当前范围。",
}


def plan_calls(job: RuntimeJob, request: ModelRequest, calls: tuple[ToolCall, ...],
               selected: tuple[ToolSpec, ...]) -> tuple[CallRecord, ...]:
    """记下本轮选中的操作和重试策略。检查调用编号时，也要计入临时观测和已折叠的历史消息。"""
    if not calls:
        return ()
    if job.response_context_json is not None or isinstance(request, StructuredModelRequest):
        raise ModelResponseInvalid(ModelResponseInvalid.reason)
    references = {call.call_ref for call in calls}
    for messages in (job.messages, request.provider_messages()):
        if any(call.call_ref in references for message in messages for call in message.tool_calls):
            raise ModelResponseInvalid(ModelResponseInvalid.reason)

    specs = {spec.tool_ref: spec for spec in selected}
    records = []
    for call in calls:
        spec = specs.get(call.tool_ref)
        operation = spec.selected_operation(read_json_object(call.arguments_json)) if spec is not None else None
        records.append(CallRecord(call, operation_id=operation.operation_id if operation else None,
                                  retry_safe=operation is not None and operation.retry_safe))
    return tuple(records)


class ToolDispatcher:
    """对照应用的工具目录检查调用，找出仍与原计划匹配的处理器，交给引擎执行。"""

    def __init__(self, tools: RuntimeToolsPort, builtins: Iterable[Binding]) -> None:
        """建立工具和处理器的一一对应关系，防止重名的处理器互相覆盖或调用未登记的实现。"""
        self.tools = tools
        specs = tools.catalog.specs
        self._host_bindings = tuple(tools.bindings)
        bound = (*builtins, *self._host_bindings)
        validate_tool_bindings((spec.tool_ref for spec in specs), (binding.tool_ref for binding in bound))
        self._bindings = {binding.tool_ref: binding for binding in bound}
        # 初始化时只读登记表。等到准备模型请求或执行工具时再查当前目录，禁止重发的调用可直接暂停。
        host_refs = {binding.tool_ref for binding in self._host_bindings}
        self._host_specs = {spec.tool_ref: spec for spec in specs if spec.tool_ref in host_refs}

    def host_definitions(self, job: RuntimeJob) -> list[ToolSpec]:
        """从应用当前提供的工具中选出已登记的操作，并排除本层任务无权使用的操作。"""
        selected = []
        for offered in self.tools.definitions(job):
            registered = self._host_specs.get(offered.tool_ref)
            if registered is None:
                continue
            scoped = registered.select(offered, child=job.parent_ref is not None)
            if scoped is not None:
                selected.append(scoped)
        return selected

    def reject(self, job: RuntimeJob, call: ToolCall, issue: Rejection) -> ToolResult:
        """把执行前的检查错误转换为当前任务可以读取的拒绝回执。"""
        if isinstance(issue, ToolCatalogError):
            if call.tool_ref in _ARGUMENT_ERRORS:
                return ToolResult("当前编排工具无法完成校验，请使用其他可用工具。", rejected=True)
            return self.tools.catalog_unavailable(job, call, issue)
        if issue:
            if call.tool_ref in _ARGUMENT_ERRORS:
                return ToolResult(_ARGUMENT_ERRORS[call.tool_ref], rejected=True)
            return self.tools.invalid_arguments(job, call, issue)
        return self.tools.unavailable_call(job, call)

    def current_binding(self, selected: ToolSpec) -> Binding | None:
        """模型选择工具和引擎执行工具时都要核对当前定义和处理器。查询失败交由各自的调用方处理。"""
        ref = selected.tool_ref
        binding = self._bindings.get(ref)
        if binding is None or not self.tools.catalog.get(ref).accepts(selected):
            return None
        # 应用可能只替换了其他工具的处理器。绑定表变化时，重新核对本次工具即可。
        if ref not in self._host_specs:
            return binding
        current = self.tools.bindings
        if current is self._host_bindings:
            return binding
        matches = [item for item in current if item.tool_ref == ref]
        return binding if matches == [binding] else None

    def resolve(self, record: CallRecord, selected: ToolSpec | None) -> Binding | ToolCatalogError | None:
        """登记前和执行前都要确认，当前参数选中的操作仍与原计划一致。"""
        call = record.call
        if selected is None or selected.tool_ref != call.tool_ref or record.operation_id is None:
            return None
        operation = selected.selected_operation(read_json_object(call.arguments_json))
        if operation is None or operation.operation_id != record.operation_id:
            return None
        try:
            return self.current_binding(selected)
        except ToolCatalogError as error:
            return error

    async def prepare(self, record: CallRecord, selected: ToolSpec | None) -> Binding | Rejection:
        """目录错误可以转换成拒绝回执。应用校验输入时抛出的异常交给引擎，由引擎检查本轮是否已到期。"""
        if selected is None:
            return None
        try:
            issues = await self.tools.catalog.argument_issues(record.call.tool_ref, record.call.arguments_json)
        except ToolCatalogError as error:
            return error
        if issues:
            return issues
        binding = self.resolve(record, selected)
        if not isinstance(binding, ToolBinding):
            return binding
        if binding.validate is not None:
            binding.validate()
        return binding
