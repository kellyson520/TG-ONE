"""Pipeline 异常日志不能被中间件层数放大。

线上一次发送失败（rule=5，MessageIdInvalidError）沿 7 层中间件逐层重抛，
旧实现对每层都 `logger.error(..., exc_info=True)`，单条消息失败产出
12 个 Traceback / 2MB 日志，直接触发 tgwatch 的 PROD_LOG_ERR_BURST。
"""
import logging

import pytest

from core.exceptions import PermanentError
from core.pipeline import MessageContext, Middleware, Pipeline


class _PassThrough(Middleware):
    def __init__(self, name: str):
        self.name = name

    async def process(self, ctx, _next_call):
        await _next_call()


class _Boom(Middleware):
    async def process(self, ctx, _next_call):
        raise PermanentError("send failed rule=5 target=3198337360: boom")


def _ctx():
    return MessageContext(client=None, task_id=1, chat_id=-100123, message_id=42, message_obj=None)


@pytest.fixture(autouse=True)
def _no_db_lookup(monkeypatch):
    import core.helpers.id_utils as id_utils

    async def _name(_chat_id):
        return "TestChat"

    monkeypatch.setattr(id_utils, "get_display_name_async", _name)


@pytest.mark.asyncio
async def test_one_failure_logs_one_traceback(caplog):
    pipeline = Pipeline().add(_PassThrough("loader")).add(_Boom()).add(_PassThrough("sender"))
    ctx = _ctx()

    with caplog.at_level(logging.DEBUG, logger="core.pipeline"):
        with pytest.raises(PermanentError):
            await pipeline.execute(ctx)

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    with_stack = [r for r in errors if r.exc_info]

    # 3 层中间件 → 旧实现会有 3 条中间件堆栈 + 1 条整体堆栈
    assert len(with_stack) == 1, [r.getMessage() for r in with_stack]
    assert "中间件 _Boom 执行失败" in with_stack[0].getMessage()
    # 收口摘要仍然保留，只是不再重复堆栈
    summaries = [r for r in errors if "整体流程执行失败" in r.getMessage()]
    assert len(summaries) == 1
    assert len(errors) == 2, [r.getMessage() for r in errors]
    # 异常照旧向上传播，流程控制字段不被日志改动影响
    assert ctx.is_terminated is True
    assert isinstance(ctx.error, PermanentError)


@pytest.mark.asyncio
async def test_each_distinct_failure_gets_its_own_traceback(caplog):
    """标记挂在异常对象上：两次独立失败必须各有堆栈，不能被去重吞掉。"""
    pipeline = Pipeline().add(_Boom())

    with caplog.at_level(logging.DEBUG, logger="core.pipeline"):
        for _ in range(2):
            with pytest.raises(PermanentError):
                await pipeline.execute(_ctx())

    with_stack = [r for r in caplog.records if r.levelno >= logging.ERROR and r.exc_info]
    assert len(with_stack) == 2
