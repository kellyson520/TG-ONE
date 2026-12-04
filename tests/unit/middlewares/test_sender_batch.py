"""批量转发链路的单元测试（不碰真实 Telegram）。

覆盖四个容易翻车的点：
1. 模式判定必须**按 ctx 逐条求值**（原来拿 primary_ctx 代表整批 → 混批内容错乱）；
2. 相册不能被批次边界切开，且相册里只要一条判 copy 就整组 copy（防内容泄漏）；
3. 一批 N 条必须发 N 次 FORWARD_SUCCESS（rule_logs / 统计按条计数）；
4. 非相册的多条 copy 必须发 N 次（原来只发 primary，静默丢 N-1 条）。
"""
import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.pipeline import MessageContext
from middlewares.sender import SenderMiddleware, _resolve_send_mode, _unit_key


def _passthrough(fn, *a, **kw):
    """retry_manager.execute 的替身：把调用原样转给被测函数（返回协程由调用方 await）。"""
    return fn(*a, **kw)


def _msg(mid, text="hi", grouped_id=None, media=None):
    m = MagicMock()
    m.id = mid
    m.text = text
    m.message = text
    m.media = media
    m.date = datetime(2026, 12, 4, 8, 0, 0)
    m.grouped_id = grouped_id
    return m


def _rule(rule_id=1, target=-1001234, **kw):
    base = dict(
        id=rule_id,
        target_chat=SimpleNamespace(telegram_chat_id=target),
        source_chat=SimpleNamespace(telegram_chat_id=-100999),
        is_replace=False,
        is_ai=False,
        is_summary=False,
        is_original_sender=True,
        force_pure_forward=False,
        enable_dedup=False,
        message_thread_id=None,
        enable_only_push=False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _ctx(mid, rule, client=None, **meta):
    ctx = MessageContext(
        client=client or AsyncMock(),
        task_id=mid,
        chat_id=-100999,
        message_id=mid,
        message_obj=_msg(mid),
    )
    ctx.metadata.update(meta)
    ctx.start_time = 0.0
    return ctx


@pytest.fixture
def sender():
    bus = AsyncMock()
    bus.publish = AsyncMock()
    return SenderMiddleware(event_bus=bus)


# ---------------------------------------------------------------- 模式判定
def test_resolve_mode_per_context_not_primary():
    rule = _rule()
    replaced = _ctx(1, rule, **{"modified_text_1": "改写后的文本"})
    plain = _ctx(2, rule)
    assert _resolve_send_mode(replaced, rule)[0] == "copy"
    assert _resolve_send_mode(plain, rule)[0] == "forward"


def test_force_pure_forward_beats_replace():
    rule = _rule(force_pure_forward=True, is_replace=True)
    ctx = _ctx(1, rule, **{"modified_text_1": "x"})
    assert _resolve_send_mode(ctx, rule)[0] == "forward"


def test_is_original_sender_false_means_copy():
    # 模型默认 is_original_sender=False，这是既有行为，必须保留（否则大批规则发送模式被改写）
    rule = _rule(is_original_sender=False)
    assert _resolve_send_mode(_ctx(1, rule), rule)[0] == "copy"


# ---------------------------------------------------------------- 单元/run 切分
def test_album_grouped_into_one_unit():
    rule = _rule()
    a = _ctx(1, rule)
    a.message_obj = _msg(1, grouped_id=777)
    b = _ctx(2, rule)
    b.message_obj = _msg(2, grouped_id=777)
    c = _ctx(3, rule)
    c.message_obj = _msg(3, grouped_id=None)
    units, runs = SenderMiddleware(event_bus=AsyncMock())._plan_units([a, b, c], rule)
    assert [len(u["ctxs"]) for u in units] == [2, 1]
    assert len(runs) == 1  # 都是 forward，合并成一段


def test_album_with_one_copy_member_becomes_copy():
    rule = _rule()
    a = _ctx(1, rule)
    a.message_obj = _msg(1, grouped_id=777)
    b = _ctx(2, rule, **{"modified_text_1": "改写"})
    b.message_obj = _msg(2, grouped_id=777)
    units, _ = SenderMiddleware(event_bus=AsyncMock())._plan_units([a, b], rule)
    assert len(units) == 1
    assert units[0]["mode"] == "copy"


def test_mixed_modes_split_into_contiguous_runs():
    rule = _rule()
    ctxs = [
        _ctx(1, rule),
        _ctx(2, rule),
        _ctx(3, rule, **{"modified_text_1": "x"}),
        _ctx(4, rule, **{"modified_text_1": "y"}),
        _ctx(5, rule),
    ]
    units, runs = SenderMiddleware(event_bus=AsyncMock())._plan_units(ctxs, rule)
    assert [r["mode"] for r in runs] == ["forward", "copy", "forward"]
    assert [len(r["ctxs"]) for r in runs] == [2, 2, 1]


# ---------------------------------------------------------------- 发送与记账
@pytest.mark.asyncio
async def test_forward_run_single_batch_call_and_per_message_events(sender):
    rule = _rule()
    ctxs = [_ctx(i, rule) for i in (11, 12, 13)]
    calls = []

    async def fake_forward(client, source_chat_id, target_chat_id, messages, **kwargs):
        calls.append((list(messages), kwargs))
        return {"sent_ids": list(messages), "failed_ids": {}, "results": MagicMock()}

    with patch("middlewares.sender.forward_messages_queued", new=fake_forward), \
         patch("middlewares.sender.forward_recorder") as recorder, \
         patch("core.helpers.smart_retry.retry_manager") as retry:
        retry.execute = MagicMock(side_effect=_passthrough)
        await sender._execute_send(rule, ctxs)

    assert len(calls) == 1, "3 条 forward 必须合成 1 次批量调用"
    assert calls[0][0] == [11, 12, 13]
    assert calls[0][1]["return_details"] is True
    # 按条计数：3 条 → 3 次 FORWARD_SUCCESS
    success = [c for c in sender.bus.publish.await_args_list if c.args[0] == "FORWARD_SUCCESS"]
    assert len(success) == 3
    assert sorted(c.args[1]["msg_id"] for c in success) == [11, 12, 13]


@pytest.mark.asyncio
async def test_partial_failure_marks_only_failed_context(sender):
    rule = _rule()
    ctxs = [_ctx(i, rule) for i in (21, 22, 23)]

    async def fake_forward(client, source_chat_id, target_chat_id, messages, **kwargs):
        return {"sent_ids": [21, 23], "failed_ids": {22: "MessageIdInvalidError: gone"}, "results": []}

    with patch("middlewares.sender.forward_messages_queued", new=fake_forward), \
         patch("middlewares.sender.forward_recorder") as recorder, \
         patch("core.helpers.smart_retry.retry_manager") as retry:
        retry.execute = MagicMock(side_effect=_passthrough)
        await sender._execute_send(rule, ctxs)

    assert ctxs[0].metadata[f"_send_outcome_{rule.id}"]["ok"] is True
    assert ctxs[1].metadata[f"_send_outcome_{rule.id}"]["ok"] is False
    assert ctxs[2].metadata[f"_send_outcome_{rule.id}"]["ok"] is True
    success = [c for c in sender.bus.publish.await_args_list if c.args[0] == "FORWARD_SUCCESS"]
    failed = [c for c in sender.bus.publish.await_args_list if c.args[0] == "FORWARD_FAILED"]
    assert len(success) == 2 and len(failed) == 1
    assert rule.id in ctxs[1].failed_rules


@pytest.mark.asyncio
async def test_copy_batch_sends_every_context(sender):
    """回归：非相册的多条 copy 曾只发 primary，静默丢 N-1 条。"""
    rule = _rule(is_replace=True)
    ctxs = [_ctx(i, rule, **{"modified_text_1": f"t{i}"}) for i in (31, 32, 33)]

    fake_sender = MagicMock()
    fake_sender.send = AsyncMock()

    with patch("core.helpers.unified_sender.UnifiedSender", return_value=fake_sender), \
         patch("middlewares.sender.forward_recorder") as recorder, \
         patch("core.helpers.smart_retry.retry_manager") as retry:
        retry.execute = MagicMock(side_effect=_passthrough)
        await sender._execute_send(rule, ctxs)

    assert fake_sender.send.await_count == 3, "3 条 copy 必须发 3 次"
    success = [c for c in sender.bus.publish.await_args_list if c.args[0] == "FORWARD_SUCCESS"]
    assert len(success) == 3


@pytest.mark.asyncio
async def test_album_forward_keeps_order_and_dedups_ids(sender):
    rule = _rule()
    a = _ctx(41, rule)
    a.message_obj = _msg(41, grouped_id=900)
    b = _ctx(42, rule)
    b.message_obj = _msg(42, grouped_id=900)
    seen = {}

    async def fake_forward(client, source_chat_id, target_chat_id, messages, **kwargs):
        seen["ids"] = list(messages)
        return {"sent_ids": list(messages), "failed_ids": {}, "results": None}

    with patch("middlewares.sender.forward_messages_queued", new=fake_forward), \
         patch("middlewares.sender.forward_recorder") as recorder, \
         patch("core.helpers.smart_retry.retry_manager") as retry:
        retry.execute = MagicMock(side_effect=_passthrough)
        await sender._execute_send(rule, [a, b])

    assert seen["ids"] == [41, 42], "相册顺序不能被 sort/set 打乱"


@pytest.mark.asyncio
async def test_push_raises_only_own_failure(sender):
    """一条失败不能把同批已成功的兄弟任务也拖去重试。"""
    rule = _rule()
    bad = _ctx(51, rule)
    good = _ctx(52, rule)

    async def fake_push(rule_id, target_id, context, callback, **kwargs):
        # 模拟一批 2 条：51 失败、52 成功
        context.metadata[f"_send_outcome_{rule_id}"] = (
            {"ok": False, "exc": RuntimeError("boom")} if context is bad else {"ok": True}
        )

    with patch("middlewares.sender.smart_buffer") as buf:
        buf.push = AsyncMock(side_effect=fake_push)
        with pytest.raises(Exception):
            await sender._push_rule_to_buffer(bad, rule)
        await sender._push_rule_to_buffer(good, rule)  # 不抛


def test_unit_key_album_vs_single():
    rule = _rule()
    album = _ctx(61, rule)
    album.message_obj = _msg(61, grouped_id=1234)
    single = _ctx(62, rule)
    assert _unit_key(album) == (-100999, 1234)
    assert _unit_key(single) == (-100999, "msg", 62)
