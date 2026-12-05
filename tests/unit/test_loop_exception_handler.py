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
