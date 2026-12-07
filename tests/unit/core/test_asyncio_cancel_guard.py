"""取消守卫（iterative _GatheringFuture.cancel）回归测试。

复现线上形态：嵌套 gather 太深，原生取消会一路递归到 RecursionError。
"""
import asyncio
import contextlib
import sys

import pytest

from core.helpers import asyncio_cancel_guard as guard


async def _build_nested_gathers(depth: int):
    """返回一个 depth 层的嵌套 gather 链：gather(gather(...gather(pending)))"""
    inner = asyncio.get_running_loop().create_future()
    fut = inner
    for _ in range(depth):
        fut = asyncio.gather(fut)
    return fut, inner


def test_original_cancel_recurses_to_error():
    """先证明前提：不打补丁时，深层嵌套 gather 取消会炸栈。"""
    guard.uninstall()

    async def scenario():
        fut, inner = await _build_nested_gathers(sys.getrecursionlimit() + 200)
        with pytest.raises(RecursionError):
            fut.cancel()
        inner.cancel()

    asyncio.run(scenario())


def test_guard_cancels_deep_tree_iteratively():
    """打补丁后，同样深度不再递归：全部子节点被取消，且返回 True。"""
    assert guard.install() is True
    try:

        async def scenario():
            depth = sys.getrecursionlimit() + 500
            fut, inner = await _build_nested_gathers(depth)
            assert fut.cancel() is True
            assert fut.cancelled() or fut.done()
            assert inner.cancelled()
            with contextlib.suppress(BaseException):
                fut.exception()  # 取值，避免 "exception was never retrieved" 噪声
            return depth

        depth = asyncio.run(scenario())
        assert depth > sys.getrecursionlimit()
    finally:
        guard.uninstall()


def test_install_is_idempotent_and_uninstall_restores():
    guard.uninstall()
    assert guard.install() is True
    assert guard.install() is False, "重复 install 不该再包一层"

    import asyncio.tasks as _atasks

    assert _atasks._GatheringFuture.cancel is guard._iterative_gather_cancel
    guard.uninstall()
    assert _atasks._GatheringFuture.cancel is guard._ORIG_GATHER_CANCEL or not guard._INSTALLED


def test_shallow_gather_cancel_still_returns_true():
    """浅层 gather 的行为必须和原生一致：真的取消了东西就返回 True。"""
    assert guard.install() is True
    try:

        async def scenario():
            a = asyncio.get_running_loop().create_future()
            b = asyncio.get_running_loop().create_future()
            fut = asyncio.gather(a, b)
            assert fut.cancel() is True
            assert a.cancelled() and b.cancelled()

        asyncio.run(scenario())
    finally:
        guard.uninstall()
