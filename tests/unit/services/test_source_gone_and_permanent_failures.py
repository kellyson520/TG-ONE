"""线上两类「永久结果被当故障/故障被当永久」的回归测试。

背景（13 天线上日志 22000+ 行核算）：
1. `[Fetch] 源消息确实不存在 chat=-1002146561116 ids=1 原始返回=TotalList 条目=1`
   5237 行，其中 97% 集中在两天；并且 chat -1002146561116 因连续 5 次「取不到源消息」
   被判定「会话不可访问」，15 分钟冷却里该会话的**正常**消息被成批判失败。
   但 `TotalList 条目=N` 是 Telegram 明确回了 MessageEmpty（消息被删），是日常业务结果，
   不是会话不可达 —— 只有 ChannelPrivate / PeerIdInvalid 这类访问级失败才算。
   另外 `[]`（空 TotalList / 条目=0）与 `[None]`（明确不在）必须继续分开记录，
   `None`（调用没成功）仍走 TransientError，不能退回「消息不存在」。
2. `MessageIdInvalidError (ForwardMessagesRequest)` 是永久失败（RPC 400），
   必须一路 PermanentError → repo.fail（不重排、不重试）；它的问题是日志：
   一次失败在 sender + worker 各打一条 ERROR，最终刷成 18 行。
"""
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.exceptions import PermanentError, TransientError
from services import worker_service as worker_module
from services.worker_service import (
    _ChatLogLimiter,
    _SourceUnreachableTracker,
    WorkerService,
)
from middlewares import sender as sender_module
from middlewares.sender import SenderMiddleware


# ---------------------------------------------------------------- helpers
def _worker(repo=None, pipeline=None):
    return WorkerService(
        client=MagicMock(),
        task_repo=repo or SimpleNamespace(fail=AsyncMock(), reschedule=AsyncMock(),
                                          complete=AsyncMock()),
        pipeline=pipeline or MagicMock(),
    )


def _task(task_id=1, msg_id=200):
    return SimpleNamespace(
        id=task_id,
        task_type="process_message",
        task_data=f'{{"chat_id": -100123, "message_id": {msg_id}}}',
        grouped_id=None,
        attempts=0,
    )


class ChannelPrivateError(Exception):
    """按类名匹配（worker 用 __name__ 判断），不需要真的 telethon 实例。"""


# ---------------------------------------------------- 源消息不存在 ≠ 会话不可达
@pytest.mark.asyncio
async def test_message_gone_does_not_enter_cooldown(monkeypatch):
    """[None] 是「消息被删」，不是「会话访问不了」：不能攒 miss 进冷却。"""
    tracker = _SourceUnreachableTracker(threshold=2, window=600, cooldown=900)
    monkeypatch.setattr(worker_module, "_source_unreachable", tracker)
    monkeypatch.setattr(worker_module, "_source_gone_limiter", _ChatLogLimiter(1800.0))
    monkeypatch.setattr(
        worker_module, "get_messages_queued", AsyncMock(return_value=[None])
    )

    worker = _worker()
    task = _task()
    for _ in range(6):  # 远超阈值 2
        related, valid = await worker._fetch_group_messages(
            task, -1002146561116, 200, [], MagicMock()
        )
        assert valid == []

    assert tracker.in_cooldown(-1002146561116) is False, "消息被删不该触发 15 分钟会话冷却"
    assert worker.repo.fail.await_count == 6
    assert worker.repo.fail.await_args.args[1] == "Source message not found"


@pytest.mark.asyncio
async def test_source_gone_logs_at_info_not_warning(monkeypatch, caplog):
    """「源消息确实不存在」是正常业务结果，不能再按 WARNING 刷屏。"""
    monkeypatch.setattr(worker_module, "_source_unreachable", _SourceUnreachableTracker())
    monkeypatch.setattr(worker_module, "_source_gone_limiter", _ChatLogLimiter(1800.0))
    monkeypatch.setattr(
        worker_module, "get_messages_queued", AsyncMock(return_value=[None])
    )

    worker = _worker()
    with caplog.at_level(logging.INFO, logger=worker_module.__name__):
        await worker._fetch_group_messages(_task(), -1001431595717, 200, [], MagicMock())

    fetch_records = [r for r in caplog.records if "[Fetch]" in r.getMessage()]
    assert fetch_records, "至少要留一条诊断日志，不能完全静默"
    assert all(r.levelno == logging.INFO for r in fetch_records), \
        [r.levelname for r in fetch_records]
    assert "条目=1" in fetch_records[0].getMessage(), "必须保留 条目=N 的诊断字段"


@pytest.mark.asyncio
async def test_empty_total_list_still_keeps_legacy_behaviour(monkeypatch):
    """[] （条目=0）与 [None] 必须区分开：这条线行为不动，仍计入访问失败。"""
    tracker = _SourceUnreachableTracker(threshold=2, window=600, cooldown=900)
    monkeypatch.setattr(worker_module, "_source_unreachable", tracker)
    monkeypatch.setattr(worker_module, "_source_gone_limiter", _ChatLogLimiter(1800.0))
    monkeypatch.setattr(worker_module, "get_messages_queued", AsyncMock(return_value=[]))

    worker = _worker()
    await worker._fetch_group_messages(_task(), -1002010238341, 200, [], MagicMock())
    assert tracker.in_cooldown(-1002010238341) is False
    await worker._fetch_group_messages(_task(), -1002010238341, 200, [], MagicMock())
    assert tracker.in_cooldown(-1002010238341) is True


@pytest.mark.asyncio
async def test_get_messages_none_is_still_transient(monkeypatch):
    """请求没成功（None）必须继续走 TransientError 重试，不能退回「消息不存在」。"""
    monkeypatch.setattr(worker_module, "_source_unreachable", _SourceUnreachableTracker())
    monkeypatch.setattr(worker_module, "_source_gone_limiter", _ChatLogLimiter(1800.0))
    monkeypatch.setattr(worker_module, "get_messages_queued", AsyncMock(return_value=None))

    worker = _worker()
    with pytest.raises(TransientError):
        await worker._fetch_group_messages(_task(), -100999, 200, [], MagicMock())
    worker.repo.fail.assert_not_awaited()


@pytest.mark.asyncio
async def test_channel_private_errors_do_count_toward_cooldown(monkeypatch):
    """真正「会话访问不了」的是访问级 RPC 失败，这条线必须继续进冷却。"""
    tracker = _SourceUnreachableTracker(threshold=2, window=600, cooldown=900)
    monkeypatch.setattr(worker_module, "_source_unreachable", tracker)
    monkeypatch.setattr(
        worker_module,
        "get_messages_queued",
        AsyncMock(side_effect=ChannelPrivateError("private channel")),
    )

    worker = _worker()
    for _ in range(2):
        with pytest.raises(ChannelPrivateError):
            await worker._fetch_group_messages(_task(), -1002418186559, 200, [], MagicMock())

    assert tracker.in_cooldown(-1002418186559) is True


@pytest.mark.asyncio
async def test_cooldown_skips_telegram_call_and_reports_recovery(monkeypatch):
    """冷却期内不再打 Telegram；恢复后把期间跳过的条数报出来。"""
    tracker = _SourceUnreachableTracker(threshold=1, window=600, cooldown=0.0)
    monkeypatch.setattr(worker_module, "_source_unreachable", tracker)
    monkeypatch.setattr(worker_module, "_source_gone_limiter", _ChatLogLimiter(1800.0))

    get = AsyncMock(return_value=[None])
    monkeypatch.setattr(worker_module, "get_messages_queued", get)
    worker = _worker()

    tracker.record_miss(-100111)          # 进冷却（cooldown=0 → 立即可用，方便测跳过计数）
    tracker._cooldown_until[-100111] = 1e18   # 手工钉住「冷却中」

    await worker._fetch_group_messages(_task(), -100111, 200, [], MagicMock())
    get.assert_not_awaited(), "冷却期内不该再请求 Telegram"
    assert tracker.record_skipped(-100111) == 2

    tracker._cooldown_until.pop(-100111)
    assert tracker.record_success(-100111) == 2, "恢复时要把跳过条数交回去"


# ------------------------------------------------- 永久失败：只失败一次 + 不刷 ERROR
@pytest.mark.asyncio
async def test_permanent_error_fails_task_and_logs_warning_once(monkeypatch, caplog):
    """MessageIdInvalid 这类永久失败：标 failed（不重排）、WARNING、同类聚合。"""
    monkeypatch.setattr(worker_module, "_permanent_failure_limiter", _ChatLogLimiter(300.0))
    repo = SimpleNamespace(fail=AsyncMock(), reschedule=AsyncMock(), complete=AsyncMock())
    pipeline = SimpleNamespace(
        execute=AsyncMock(
            side_effect=PermanentError(
                "send failed rule=5 target=3198337360: The specified message ID is invalid"
            )
        )
    )
    worker = _worker(repo=repo, pipeline=pipeline)
    task = _task()
    message = SimpleNamespace(id=200, text="x")

    with caplog.at_level(logging.INFO, logger=worker_module.__name__):
        for _ in range(3):
            ok = await worker._execute_process_message(
                task, {}, -100123, message, [message], None, [], [task], worker_module.logger
            )
            assert ok is False

    repo.reschedule.assert_not_awaited(), "永久失败不能被当瞬时错误重排"
    assert repo.fail.await_count == 3
    assert repo.complete.await_count == 0
    warnings = [r for r in caplog.records if "任务永久失败" in r.getMessage()]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert warnings[0].levelno == logging.WARNING
    assert "已直接判失败，不重排" in warnings[0].getMessage()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], \
        "永久失败不该再打 ERROR"


# ------------------------------------------------------------------ sender 侧
def _fake_rule(rule_id=5, target="3198337360"):
    rule = MagicMock()
    rule.id = rule_id
    rule.target_chat = SimpleNamespace(telegram_chat_id=target)
    rule.enable_only_push = False
    rule.enable_dedup = False
    return rule


def _ctx(rule):
    from core.pipeline import MessageContext

    msg = SimpleNamespace(id=200, text="x", media=None, grouped_id=None)
    return MessageContext(
        client=MagicMock(), task_id=1, chat_id=-100123, message_id=200,
        message_obj=msg, rules=[rule],
    )


@pytest.mark.asyncio
async def test_sender_permanent_outcome_raises_permanent_error(monkeypatch, caplog):
    """MessageIdInvalid 的 outcome 必须上抛 PermanentError，不能被转成可重试，也不打 ERROR。"""
    from telethon.errors import MessageIdInvalidError

    rule = _fake_rule()
    ctx = _ctx(rule)
    ctx.metadata[sender_module._outcome_key(rule)] = {
        "ok": False,
        "exc": MessageIdInvalidError(request=None),
        "mode": "forward",
    }
    monkeypatch.setattr(sender_module.smart_buffer, "push", AsyncMock(return_value=None))

    mw = SenderMiddleware(event_bus=MagicMock())
    with caplog.at_level(logging.DEBUG, logger=sender_module.__name__):
        with pytest.raises(PermanentError) as excinfo:
            await mw._push_rule_to_buffer(ctx, rule)
    assert "rule=5" in str(excinfo.value) and "3198337360" in str(excinfo.value)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], \
        [r.getMessage() for r in caplog.records]


@pytest.mark.asyncio
async def test_sender_process_logs_permanent_failure_as_aggregated_warning(
    monkeypatch, caplog
):
    """process() 抛永久失败时只留一条 WARNING，不再一次失败两条 ERROR。"""
    monkeypatch.setattr(
        sender_module, "_permanent_failure_limiter",
        sender_module._PermanentFailureLimiter(300.0),
    )
    rule = _fake_rule()
    monkeypatch.setattr(sender_module.smart_buffer, "push", AsyncMock(return_value=None))
    mw = SenderMiddleware(event_bus=MagicMock())

    def make_ctx():
        c = _ctx(rule)
        c.metadata[sender_module._outcome_key(rule)] = {
            "ok": False,
            "exc": PermanentError(
                "send failed rule=5 target=3198337360: The specified message ID is invalid"
            ),
        }
        return c

    with caplog.at_level(logging.INFO, logger=sender_module.__name__):
        for _ in range(3):
            with pytest.raises(PermanentError):
                await mw.process(make_ctx(), AsyncMock())

    warnings = [r for r in caplog.records if "规则推送失败" in r.getMessage()]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert warnings[0].levelno == logging.WARNING
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
