"""单次模型调用的正文接收与无内容观测。私有推理和工具参数不进入公共接收端。"""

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
    """子协程复制上下文时共享同一次绑定，退出后一起释放回调。"""

    callback: T | None


_receiver: ContextVar[_Binding[ModelContentReceiver] | None] = ContextVar("model_content_receiver", default=None)
_stream_observer: ContextVar[_Binding[ModelStreamObserver] | None] = ContextVar(
    "model_stream_observer", default=None)


@contextmanager
def _bind[T](slot: ContextVar[_Binding[T] | None], callback: T | None) -> Iterator[None]:
    """显式空接收端允许独立观测，已结束的轮次则同时停止转发其事件。"""
    binding = _Binding(callback) if callback is not None else None
    token = slot.set(binding)
    try:
        yield
    finally:
        if binding is not None:
            binding.callback = None
        slot.reset(token)


class ModelContentReceiverError(Exception):
    """携带正文接收失败穿过提供方边界，原异常只交回绑定接收端的调用者。"""

    def __init__(self, original: Exception) -> None:
        """保留原失败身份。传输和提供方不据此猜测网络或协议原因。"""
        self.original = original
        super().__init__("model_content_receiver_failed")


@contextmanager
def bind_model_content(receiver: ModelContentReceiver | None) -> Iterator[None]:
    """为一次正文生成绑定接收端，恢复上下文后将接收失败原样交回调用者。"""
    failure: Exception | None = None
    with _bind(_receiver, receiver):
        try:
            yield
        except ModelContentReceiverError as error:
            failure = error.original
    if failure is not None:
        # generator.throw 仍持有载体，保留原异常链以免形成相互引用。
        context = failure.__context__
        try:
            raise failure
        finally:
            failure.__context__ = context


def observe_model_stream(observer: ModelStreamObserver) -> AbstractContextManager[None]:
    """观察本次调用的固定阶段与提供方整数用量。不传递正文、推理或工具参数。"""
    return _bind(_stream_observer, observer)


def emit_model_stream_event(event: ModelStreamEvent, value: int | None = None) -> None:
    """同步观测旁路只接收固定事件和计数，观测失败不改变生成或正文接收语义。"""
    receiver = _receiver.get()
    if receiver is not None and receiver.callback is None:
        return
    binding = _stream_observer.get()
    if binding is not None and (observer := binding.callback) is not None:
        # 普通观测错误不影响正文。协程取消和进程退出仍按原路径传播。
        with suppress(Exception):
            observer(event, value)


async def emit_model_content(text: str) -> None:
    """按提供方到达顺序交付正文。接收失败必须中止原生成，不能吞掉权限或存储错误。"""
    if not text:
        return
    emit_model_stream_event("content")
    binding = _receiver.get()
    if binding is not None and (receiver := binding.callback) is not None:
        try:
            await receiver(text)
        except Exception as error:
            # 嵌套接收端共用一次封装，最外层绑定才能把原异常交还宿主。
            if isinstance(error, ModelContentReceiverError):
                raise
            raise ModelContentReceiverError(error) from None
