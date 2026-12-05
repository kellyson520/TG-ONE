"""async generator + asyncio.timeout 陷阱的回归测试。

线上真实堆栈（终于抓到的一次，靠「首次带堆栈」的异常记录）：

    RecursionError: maximum recursion depth exceeded
      uvloop/cbhandles.pyx  TimerHandle._run
      asyncio/timeouts.py:123 in _on_timeout
        self._task.cancel()
      asyncio/tasks.py:721 in cancel
        if child.cancel(msg=msg):      ← 重复 990 次

根因：`iter_dialogs_safe` 是 async generator，却用 `async with asyncio.timeout(...)` 把
**带 yield 的循环**包在里面。消费者一旦在 yield 处 break，生成器挂起在 yield 上，而
Timeout 的 TimerHandle 仍然 armed；到点后 `_on_timeout` 去 cancel 一个早已不在等它的任务。

修复：不依赖定时器句柄，改成每个迭代检查 deadline；消费者显式 `aclose()`。
"""
import asyncio
import inspect
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.helpers import dialog_helper as dh


def _fake_dialogs(count, delay=0.0):
    async def gen(*args, **kwargs):
        for i in range(count):
            if delay:
                await asyncio.sleep(delay)
            yield MagicMock(name=f"dialog-{i}", id=i)
    return gen


def test_no_asyncio_timeout_around_yield():
    """结构性断言：这个 async generator 里不许再出现 `async with asyncio.timeout`。"""
    src = inspect.getsource(dh.DialogHelper.iter_dialogs_safe)
    code_lines = [
        line for line in src.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    joined = "\n".join(code_lines)
    assert "asyncio.timeout(" not in joined, (
        "又用 asyncio.timeout 包住带 yield 的循环了 —— 消费者 break 时它不会解绑，"
        "会重演 RecursionError"
    )


@pytest.mark.asyncio
async def test_iterates_normally_without_timeout_wrapper():
    client = MagicMock()
    client.iter_dialogs = _fake_dialogs(3)
    helper = dh.DialogHelper(client)

    seen = []
    async for dialog in helper.iter_dialogs_safe(limit=10, timeout=5.0):
        seen.append(dialog.id)

    assert seen == [0, 1, 2]


@pytest.mark.asyncio
async def test_deadline_breaks_out_instead_of_hanging():
    """超时靠 deadline 检查生效（而不是靠定时器句柄 cancel）。"""
    client = MagicMock()
    client.iter_dialogs = _fake_dialogs(50, delay=0.05)
    helper = dh.DialogHelper(client)

    count = 0
    async for _ in helper.iter_dialogs_safe(limit=50, timeout=0.1, max_retries=0):
        count += 1

    assert 0 < count < 50, "应当在 deadline 后停下，而不是跑完全部 50 条"


@pytest.mark.asyncio
async def test_early_break_leaves_generator_closable():
    """消费者 break 后必须能干净地 aclose（不能留下挂起的定时器）。"""
    client = MagicMock()
    client.iter_dialogs = _fake_dialogs(10)
    helper = dh.DialogHelper(client)

    gen = helper.iter_dialogs_safe(limit=10, timeout=5.0)
    await gen.__anext__()
    await gen.aclose()  # 不应抛异常
