"""根据模型轮次登记工具调用，复核当前操作权限并校验参数后派发。"""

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
    """冻结原轮允许的操作与重试资格。临时观测和折叠历史的编号均不可重复使用。"""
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
                                  retry_safe=operation is not None and operation.recovery == "safe_retry"))
    return tuple(records)


class ToolDispatcher:
    """使用宿主提供的编译目录和任务绑定，校验调用后派发。"""

    def __init__(self, tools: RuntimeToolsPort, builtins: Iterable[Binding]) -> None:
        """目录与处理器必须完全对应，避免自动覆盖或隐式回退到未登记实现。"""
        self.tools, self.catalog = tools, tools.catalog
        bindings = tools.bindings
        bound = (*builtins, *bindings)
        validate_tool_bindings((spec.tool_ref for spec in self.catalog.specs), (binding.tool_ref for binding in bound))
        self._bindings = {binding.tool_ref: binding for binding in bound}
        self._host_specs = {binding.tool_ref: self.catalog.get(binding.tool_ref) for binding in bindings}

    def host_definitions(self, job: RuntimeJob) -> list[ToolSpec]:
        """只开放宿主当前授予、原目录已登记且可在本层执行的操作。"""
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
        """将准入失败翻译为当前任务可读的拒绝回执。"""
        if isinstance(issue, ToolCatalogError):
            if call.tool_ref in _ARGUMENT_ERRORS:
                return ToolResult("当前编排工具无法完成校验，请使用其他可用工具。", rejected=True)
            return self.tools.catalog_unavailable(job, call, issue)
        if issue:
            if call.tool_ref in _ARGUMENT_ERRORS:
                return ToolResult(_ARGUMENT_ERRORS[call.tool_ref], rejected=True)
            return self.tools.invalid_arguments(job, call, issue)
        return self.tools.unavailable_call(job, call)

    def resolve(self, record: CallRecord, selected: ToolSpec | None) -> Binding | ToolCatalogError | None:
        """登记前和派发前都只接受原计划绑定的操作。"""
        call = record.call
        binding = self._bindings.get(call.tool_ref)
        if binding is None or selected is None or record.operation_id is None:
            return None
        try:
            spec = self.catalog.get(call.tool_ref)
        except ToolCatalogError as error:
            return error
        operation = spec.selected_operation(read_json_object(call.arguments_json))
        if operation is None or operation.operation_id != record.operation_id or operation not in selected.operations:
            return None
        return binding

    async def prepare(self, record: CallRecord, selected: ToolSpec | None) -> Binding | Rejection:
        """每次准备派发都校验当前输入。宿主校验异常直接返回给调用方，保留原计划。"""
        if selected is None:
            return None
        try:
            issues = await self.catalog.argument_issues(record.call.tool_ref, record.call.arguments_json)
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
