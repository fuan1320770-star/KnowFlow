"""
常驻事件循环运行时 —— 为 Flask 同步视图（gthread 多线程）提供一个进程内共享的
asyncio 事件循环，避免每个 HTTP 请求 `asyncio.run()` 新建/销毁 loop。

用法：
    from utils.async_runtime import run_coroutine_sync
    result = run_coroutine_sync(coro)              # 在同步上下文里跑协程
    result = run_coroutine_sync(coro, timeout=5)   # 带超时

- 若当前线程已有运行中的事件循环（例如在 async 函数里），抛 RuntimeError 提示改用 await；
- 进程退出/测试结束时调用 `shutdown_runtime()` 关闭守护线程；
- 支持 `set_event_loop_for_tests(loop)` 注入现成 loop（测试中驱动）。
"""
from __future__ import annotations

import asyncio
import atexit
import logging
import threading
from typing import Any, Coroutine, Optional

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_loop: Optional[asyncio.AbstractEventLoop] = None
_thread: Optional[threading.Thread] = None


def _ensure_loop() -> asyncio.AbstractEventLoop:
    global _loop, _thread
    with _lock:
        if _loop is not None and _loop.is_running() and not _loop.is_closed():
            return _loop
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=_run_loop, args=(loop,), name="vb-async-runtime", daemon=True)
        thread.start()
        _loop = loop
        _thread = thread
        logger.debug("常驻事件循环已启动: thread=%s", thread.name)
        return loop


def _run_loop(loop: asyncio.AbstractEventLoop) -> None:
    asyncio.set_event_loop(loop)
    try:
        loop.run_forever()
    finally:
        try:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        except Exception:
            pass
        loop.close()


def get_runtime_loop() -> asyncio.AbstractEventLoop:
    """获取（必要时启动）常驻事件循环。"""
    return _ensure_loop()


def run_coroutine_sync(coro: Coroutine[Any, Any, Any], timeout: Optional[float] = None) -> Any:
    """
    在常驻事件循环里运行协程并等待结果。

    注意：调用方线程不能正在运行另外的事件循环（否则 run_coroutine_threadsafe 会死锁）。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        # 当前线程已在事件循环里：关闭协程避免 "never awaited" 警告后报错
        coro.close()
        raise RuntimeError("run_coroutine_sync 不能在已运行的事件循环线程内调用，请改用 await")

    loop = get_runtime_loop()
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    return future.result(timeout=timeout)


def submit_coroutine(coro: Coroutine[Any, Any, Any]):
    """把协程提交到常驻事件循环但不等待（返回 concurrent.futures.Future）。"""
    return asyncio.run_coroutine_threadsafe(coro, get_runtime_loop())


def is_runtime_running() -> bool:
    return _loop is not None and _loop.is_running() and not _loop.is_closed()


def shutdown_runtime(wait: bool = True, timeout: float = 5.0) -> None:
    """关闭常驻事件循环（进程退出/测试清理）。"""
    global _loop, _thread
    with _lock:
        loop, thread = _loop, _thread
        _loop, _thread = None, None
    if loop is None:
        return
    try:
        if loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
    except Exception:
        pass
    if wait and thread is not None and thread.is_alive():
        thread.join(timeout)


def set_event_loop_for_tests(loop: Optional[asyncio.AbstractEventLoop]) -> None:
    """测试用：让 run_coroutine_sync 使用给定 loop（需在独立线程运行中或被 get_runtime_loop 包装）。"""
    global _loop, _thread
    with _lock:
        _loop = loop
        _thread = None


atexit.register(shutdown_runtime, False, 1.0)
