"""将正文接收和进度观测分开。前者的错误会中止生成，后者只接收阶段和计数，不能读取正文、私有推理或工具参数。"""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

type ModelContentReceiver = Callable[[str], Awaitable[None]]
type ModelStreamEvent = Literal[
    "request_started", "generation", "content", "input_token_count", "output_token_count", "reasoning_token_count",
]
type ModelStreamObserver = Callable[[ModelStreamEvent, int | None], None]


@dataclass(slots=True)
class _Binding[T]:
    """子协程复制上下文后仍引用同一个绑定。本轮结束时清空一次回调，所有副本就同时失效。"""

    callback: T | None


_receiver: ContextVar[_Binding[ModelContentReceiver] | None] = ContextVar("model_content_receiver", default=None)
_stream_observer: ContextVar[_Binding[ModelStreamObserver] | None] = ContextVar(
    "model_stream_observer", default=None)


@contextmanager
def _bind[T](slot: ContextVar[_Binding[T] | None], callback: T | None) -> Iterator[None]:
    """未配置正文接收端时仍可独立观察进度。本轮已经结束时，继承旧绑定的协程须停止转发事件。"""
    binding = _Binding(callback) if callback is not None else None
    token = slot.set(binding)
    try:
        yield
    finally:
        if binding is not None:
            binding.callback = None
        slot.reset(token)


class ModelContentReceiverError(Exception):
    """标明错误来自应用的正文接收端，避免模型适配器把它当成服务故障处理。"""

    def __init__(self, original: Exception) -> None:
        """保留原异常对象，供绑定接收端的调用方处理。"""
        self.original = original
        super().__init__("model_content_receiver_failed")


@contextmanager
def bind_model_content(receiver: ModelContentReceiver | None) -> Iterator[None]:
    """只在本轮生成期间接收正文。恢复原上下文后，把接收过程中发生的异常原样抛给调用方。"""
    failure: Exception | None = None
    with _bind(_receiver, receiver):
        try:
            yield
        except ModelContentReceiverError as error:
            failure = error.original
    if failure is not None:
        # generator.throw 仍持有包装异常。恢复原异常链，避免两者相互引用。
        context = failure.__context__
        try:
            raise failure
        finally:
            failure.__context__ = context


def observe_model_stream(observer: ModelStreamObserver) -> AbstractContextManager[None]:
    """只观察本次调用所处的阶段和提供方报告的用量。正文、推理内容和工具参数都不会传给回调。"""
    return _bind(_stream_observer, observer)


def emit_model_stream_event(event: ModelStreamEvent, value: int | None = None) -> None:
    """同步报告阶段和计数。观测回调发生普通错误时，模型仍应继续生成，应用仍可接收正文。"""
    receiver = _receiver.get()
    if receiver is not None and receiver.callback is None:
        return
    binding = _stream_observer.get()
    if binding is not None and (observer := binding.callback) is not None:
        # 普通观测错误不影响正文。协程取消和进程退出仍按原路径传播。
        with suppress(Exception):
            observer(event, value)


async def emit_model_content(text: str) -> None:
    """按到达顺序传递正文。接收失败时立即中止生成，让调用方能处理权限或存储错误。"""
    if not text:
        return
    emit_model_stream_event("content")
    binding = _receiver.get()
    if binding is not None and (receiver := binding.callback) is not None:
        try:
            await receiver(text)
        except Exception as error:
            # 接收端可能嵌套。只包装一次，最外层才能取回原异常并交给应用。
            if isinstance(error, ModelContentReceiverError):
                raise
            raise ModelContentReceiverError(error) from None
