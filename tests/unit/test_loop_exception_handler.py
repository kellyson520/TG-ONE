"""事件循环未处理异常记录的单元测试。

线上真实情况：`__main__` 的异常处理器只打了 `str(context)[:800]`，等于只记录了一个
`<Timeout [active] when=...>` 的句柄 repr —— 十二次 RecursionError 一次堆栈都没有，
根本没法定位。现在改成「同签名首次打完整堆栈，之后只计数」。
"""
import logging
from types import SimpleNamespace

import pytest

import main as entry


@pytest.fixture(autouse=True)
def _reset_counters():
    entry._LOOP_EXC_COUNTS.clear()
    entry._LOOP_EXC_FULL_LOGGED.clear()
    yield
    entry._LOOP_EXC_COUNTS.clear()
    entry._LOOP_EXC_FULL_LOGGED.clear()


def _logger():
    return SimpleNamespace(
        error=__import__("unittest.mock").mock.MagicMock(),
        warning=__import__("unittest.mock").mock.MagicMock(),
        debug=__import__("unittest.mock").mock.MagicMock(),
    )


def _ctx(exception=None, message="Exception in callback"):
    return {"message": message, "exception": exception, "handle": object()}


def test_first_occurrence_logs_full_stack():
    logger = _logger()
    try:
        raise RecursionError("maximum recursion depth exceeded")
    except RecursionError as exc:
        entry._record_loop_exception(logger, _ctx(exc))

    assert logger.error.call_count == 1
    kwargs = logger.error.call_args.kwargs
    assert kwargs.get("exc_info") is not None, "首次必须带堆栈，否则和以前一样查不出东西"
    exc_info = kwargs["exc_info"]
    assert exc_info[0] is RecursionError
    assert logger.warning.call_count == 0


def test_repeats_degrade_to_warning_then_debug():
    logger = _logger()
    for _ in range(3):
        entry._record_loop_exception(logger, _ctx(ValueError("same thing")))

    assert logger.error.call_count == 1, "同一签名只打一次堆栈"
    assert logger.warning.call_count == 2

    for _ in range(10):
        entry._record_loop_exception(logger, _ctx(ValueError("same thing")))
    assert logger.debug.call_count > 0, "超过阈值降到 debug，不能刷屏"


def test_different_signatures_each_get_one_stack():
    logger = _logger()
    entry._record_loop_exception(logger, _ctx(ValueError("aaa")))
    entry._record_loop_exception(logger, _ctx(ValueError("bbb")))
    entry._record_loop_exception(logger, _ctx(KeyError("aaa")))
    assert logger.error.call_count == 3


def test_context_without_exception_still_recorded():
    logger = _logger()
    entry._record_loop_exception(logger, _ctx(None, "Task was destroyed but it is pending"))
    assert logger.error.call_count == 1
    assert logger.error.call_args.kwargs.get("exc_info") is None


def test_signature_is_short_and_stable():
    sig = entry._loop_exc_signature(ValueError("x" * 1000), None)
    assert len(sig) <= 140
    assert entry._loop_exc_signature(ValueError("x"), None) == entry._loop_exc_signature(ValueError("x"), None)


# ---------------------------------------------------------------- 任务链诊断
class _FakeCoro:
    """够用的协程替身：有 __qualname__ 和 cr_code。"""

    def __init__(self, name, filename="worker_service.py", lineno=42):
        self.__qualname__ = name
        self.cr_code = SimpleNamespace(co_filename=filename, co_firstlineno=lineno)


class _FakeTask:
    """沿 _fut_waiter 串起来的假任务链。"""

    def __init__(self, coro=None, waiter=None):
        self._coro = coro
        self._fut_waiter = waiter

    def get_coro(self):
        return self._coro


def _chain(depth, name_prefix="layer"):
    task = _FakeTask(_FakeCoro(f"{name_prefix}-0"))
    for i in range(1, depth):
        task = _FakeTask(_FakeCoro(f"{name_prefix}-{i}"), waiter=task)
    return task


def test_task_chain_labels_walks_the_waiter_chain():
    labels = entry._task_chain_labels(_chain(4))
    assert len(labels) == 4
    # 从最外层任务开始往里走：最外层是最后包上去的 layer-3，最里层是 layer-0
    assert labels[0].startswith("layer-3@worker_service.py:42")
    assert labels[-1].startswith("layer-0@")


def test_task_chain_labels_is_bounded():
    """深度封顶，防止病态链把日志撑爆。"""
    labels = entry._task_chain_labels(_chain(500), max_depth=10)
    assert len(labels) == 10


def test_dump_deepest_reports_the_worst_chain(monkeypatch):
    deep, shallow = _chain(30, "deep"), _chain(3, "shallow")
    monkeypatch.setattr(
        entry.asyncio, "all_tasks", lambda loop=None: [deep, shallow]
    )
    logger = _logger()
    entry._dump_deepest_task_chains(object(), logger)

    first = logger.error.call_args_list[0]
    assert "活跃任务 %d 个" in first.args[0]
    assert first.args[1] == 2 and first.args[2] == 30, "应该报出活跃任务数 + 最深的 30 层"

    chain_args = logger.error.call_args_list[1].args
    assert "deep-3@" in chain_args[2], "链应该从最外层 deep-3 开始"


def test_recursion_error_triggers_chain_dump(monkeypatch):
    calls = {}
    monkeypatch.setattr(entry, "_dump_deepest_task_chains", lambda loop, logger, **kw: calls.setdefault("hit", True))
    logger = _logger()
    entry._record_loop_exception(
        logger, _ctx(RecursionError("maximum recursion depth exceeded"), "Exception in callback"), loop=object()
    )
    assert calls.get("hit") is True


def test_non_recursion_error_does_not_dump_chain(monkeypatch):
    calls = {}
    monkeypatch.setattr(entry, "_dump_deepest_task_chains", lambda loop, logger, **kw: calls.setdefault("hit", True))
    logger = _logger()
    entry._record_loop_exception(logger, _ctx(ValueError("boom"), "whatever"), loop=object())
    assert "hit" not in calls, "只有 RecursionError 才需要任务链快照，别给普通异常加噪音"


def test_dump_is_silent_without_loop():
    """拿不到 loop 时安静退出 —— 不给异常处理器加噪音。"""
    logger = _logger()
    entry._dump_deepest_task_chains(None, logger)
    assert logger.error.call_count == 0
    assert logger.warning.call_count == 0


def test_chain_follows_children_when_no_waiter():
    """gather 嵌套的父子关系在 _children 上，不在 _fut_waiter 上。"""
    leaf = SimpleNamespace(_fut_waiter=None, _children=None)
    mid = SimpleNamespace(_fut_waiter=None, _children=[leaf])
    root = SimpleNamespace(_fut_waiter=None, _children=[mid])

    assert entry._chain_depth(root) == 3


def test_chain_prefers_waiter_then_children():
    nxt = SimpleNamespace(_fut_waiter=None, _children=None)
    node = SimpleNamespace(_fut_waiter=nxt, _children=[object()])
    assert entry._next_hop(node) is nxt, "有 _fut_waiter 时优先跟它"


def test_dump_reports_deep_gather_nesting(monkeypatch):
    """复现线上形态：任务链 _fut_waiter 只有 3 层，但 gather 嵌套 990 层。"""
    deep = SimpleNamespace(_fut_waiter=None, _children=None)
    for _ in range(50):
        deep = SimpleNamespace(_fut_waiter=None, _children=[deep])
    shallow_task = _chain(2)

    monkeypatch.setattr(entry.asyncio, "all_tasks", lambda loop=None: [deep, shallow_task])
    logger = _logger()
    entry._dump_deepest_task_chains(object(), logger)

    first = logger.error.call_args_list[0]
    assert first.args[2] == 51, "应该报出 gather 嵌套的 51 层，而不是 task 的 2 层"


def test_depth_sees_deep_branch_not_just_first_child():
    """线上真实形态：第一个孩子很浅，深层分支在后面的兄弟里。"""
    deep = SimpleNamespace(_fut_waiter=None, _children=None)
    for _ in range(40):
        deep = SimpleNamespace(_fut_waiter=None, _children=[deep])
    root = SimpleNamespace(_fut_waiter=None, _children=[SimpleNamespace(_fut_waiter=None, _children=None), deep])

    assert entry._chain_depth(root) == 42, "只看第一个孩子会低估成 2"


def test_depth_handles_cycles():
    """防御：真实对象的父子关系不该有环，但有也不能把异常处理器卡死。"""
    a = SimpleNamespace(_fut_waiter=None, _children=None)
    b = SimpleNamespace(_fut_waiter=a, _children=[a])
    a._children = [b]
    assert entry._chain_depth(a) < 10
