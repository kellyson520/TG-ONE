"""把 asyncio 的「递归取消」改成迭代取消。

## 为什么要这个

线上反复出现（worker 侧日志）：

    File "/usr/local/lib/python3.12/asyncio/tasks.py", line 721, in cancel
        if child.cancel(msg=msg):
    [Previous line repeated 990 more times]
    RecursionError: maximum recursion depth exceeded

第 721 行属于 CPython 的 `_GatheringFuture.cancel()` —— 也就是 **asyncio.gather()
的返回值**：

    class _GatheringFuture(futures.CancelError):
        def cancel(self, msg=None):
            for child in self._children:
                if child.cancel(msg=msg):     # ← 递归入口

只要一个 gather 的某个 child 本身又是在等 gather（嵌套 gather / gather 套 shield 套
gather 等等），取消就会一层层递归下去。层数超过递归上限（默认 1000）就直接
RecursionError，而且抛在 `TimerHandle._run` 里（timeout 回调），表现为
「事件循环未处理异常」，任务半死不活。

## 怎么做

不动 asyncio 的语义，只把这条路改成**显式栈**：

1. 先用 DFS 把整棵「等待树」（`_fut_waiter` + 全部 `_children`）摊平成列表；
2. 从最深处往回逐个调用**原生** cancel —— 此时子节点已经是取消态，原生实现里那句
   `child.cancel()` 会在第一层就返回，递归深度恒为 1，与树的深度无关。

幂等、可重复 install（用标记位防重复包装），并且不改 `_children` / 返回值语义：
原生 cancel 返回 bool（表示是否真的取消了东西），这里保留「只要有子节点真被取消就返回 True」。
"""

from __future__ import annotations

import asyncio
import logging
import asyncio.tasks as _atasks
from contextlib import suppress
from asyncio.futures import Future

logger = logging.getLogger(__name__)

_INSTALLED = False
_MAX_WALK = 20000  # 防御：病态结构（成环/超大扇出）最多走这么多节点

_ORIG_GATHER_CANCEL = None
_GATHER_CLS = getattr(_atasks, "_GatheringFuture", None)


def _flatten_cancel_tree(root) -> list:
    """把等待树摊平成列表（深度优先，含 _fut_waiter 与全部 _children）。"""
    seen = set()
    order = []
    stack = [root]
    while stack and len(order) < _MAX_WALK:
        node = stack.pop()
        if node is None:
            continue
        key = id(node)
        if key in seen:
            continue
        seen.add(key)
        order.append(node)

        waiter = getattr(node, "_fut_waiter", None)
        if waiter is not None:
            stack.append(waiter)
        children = getattr(node, "_children", None)
        if children:
            with suppress(TypeError):
                for child in list(children):
                    stack.append(child)
    return order


def _iterative_gather_cancel(self, msg=None):
    """`_GatheringFuture.cancel` 的迭代版。

    关键点：**绝不能**对子树里的 gather 调 `.cancel()`（那是补丁自身，会重新展开整棵树，
    变成 O(n²) 甚至更糟）；对它们直接走基类 `Future.cancel`——只改自身状态、不碰 children，
    树由我们自己从深到浅逐层取消。
    """
    gather_cls = _GATHER_CLS
    order = _flatten_cancel_tree(self)
    if len(order) <= 1:
        return bool(Future.cancel(self, msg))

    if len(order) >= _MAX_WALK:
        logger.warning(
            "[CancelGuard] 等待树超过 %d 个节点（疑似成环），按原样处理", _MAX_WALK
        )

    ret = False
    # 反序 = 从最深处往回：先摘叶子，再摘父节点，等 Task 被取消时它的 _fut_waiter
    # 已经是取消态，原实现里的递归在第一层就短路。
    for node in reversed(order):
        if node is self:
            continue
        try:
            if isinstance(node, gather_cls):
                if Future.cancel(node, msg):
                    ret = True
                node._cancel_requested = True
            elif node.cancel(msg=msg):
                ret = True
        except Exception as exc:  # 单个节点失败不该拖垮整次取消
            logger.debug("[CancelGuard] 取消节点失败: %r", exc)

    try:
        if Future.cancel(self, msg):
            ret = True
        self._cancel_requested = True
    except Exception as exc:
        logger.debug("[CancelGuard] 取消自身失败: %r", exc)
    return ret


def install() -> bool:
    """安装补丁（幂等）。返回本次是否真的装上了。"""
    global _INSTALLED, _ORIG_GATHER_CANCEL
    if _INSTALLED:
        return False

    gather_future_cls = getattr(_atasks, "_GatheringFuture", None)
    if gather_future_cls is None:  # pragma: no cover - 只有非 CPython 才会走到
        logger.warning("[CancelGuard] 找不到 _GatheringFuture，跳过补丁")
        return False

    _ORIG_GATHER_CANCEL = gather_future_cls.cancel
    gather_future_cls.cancel = _iterative_gather_cancel
    _INSTALLED = True
    logger.debug("[CancelGuard] 已安装迭代取消补丁")
    return True


def uninstall() -> None:
    """还原（测试用）。"""
    global _INSTALLED, _ORIG_GATHER_CANCEL
    if not _INSTALLED:
        return
    gather_future_cls = getattr(_atasks, "_GatheringFuture", None)
    if gather_future_cls is not None and _ORIG_GATHER_CANCEL is not None:
        gather_future_cls.cancel = _ORIG_GATHER_CANCEL
    _INSTALLED = False
    _ORIG_GATHER_CANCEL = None
_GATHER_CLS = getattr(_atasks, "_GatheringFuture", None)
