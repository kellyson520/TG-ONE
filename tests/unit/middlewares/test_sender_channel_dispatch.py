"""发送通道分流的单元测试（不碰真实 Telegram）。

守的是「加通道」这一层的地基：
1. 默认模式（SEND_CHANNEL_MODE=user_only）必须与没有这一层时**完全一致**：
   一次批量调用、client 是 ctx 自己的、channel 传 "user"、outcome 只有一条；
2. 开多通道后：相册整组同一个通道（不被拆散）、id 集合完整不重不漏、顺序不乱；
3. 每条 ctx 记的 outcome 带 channel，看板/对账能按通道拆；
4. copy 路径走的是单元所属通道的 client。
"""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.pipeline import MessageContext
from middlewares.sender import SenderMiddleware
from services import send_channel as sc


def _passthrough(fn, *a, **kw):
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


def _ctx(mid, rule, client=None, grouped_id=None, **meta):
    ctx = MessageContext(
        client=client or AsyncMock(),
        task_id=mid,
        chat_id=-100999,
        message_id=mid,
        message_obj=_msg(mid, grouped_id=grouped_id),
    )
    ctx.metadata.update(meta)
    ctx.start_time = 0.0
    return ctx


class _Settings:
    def __init__(self, mode="user_only", weights="2:3", sources="-100999", failover=False):
        self.SEND_CHANNEL_MODE = mode
        self.SEND_CHANNEL_SPLIT_WEIGHTS = weights
        self.SEND_CHANNEL_BOT_SOURCES = sources
        self.SEND_CHANNEL_FAILOVER = failover


@pytest.fixture(autouse=True)
def _clean_channels():
    sc.send_channels.reset()
    yield
    sc.send_channels.reset()


@pytest.fixture
def sender():
    bus = AsyncMock()
    bus.publish = AsyncMock()
    return SenderMiddleware(event_bus=bus)


def _split_mode():
    """进入 split 模式并注册一条 bot 通道。"""
    return patch.object(sc, "_settings", return_value=_Settings(mode="split"))


async def _run_send(sender, rule, ctxs, channel_capture):
    async def fake_forward(client, source_chat_id, target_chat_id, messages, **kwargs):
        channel_capture.append(
            {
                "ids": list(messages),
                "client": client,
                "channel": kwargs.get("channel"),
            }
        )
        return {"sent_ids": list(messages), "failed_ids": {}, "results": None}

    with patch("middlewares.sender.forward_messages_queued", new=fake_forward), \
         patch("middlewares.sender.forward_recorder"), \
         patch("core.helpers.smart_retry.retry_manager") as retry:
        retry.execute = MagicMock(side_effect=_passthrough)
        await sender._execute_send(rule, ctxs)


# ---------------------------------------------------------------- 默认零变化
@pytest.mark.asyncio
async def test_default_mode_keeps_single_batch_with_ctx_client(sender):
    rule = _rule()
    shared_client = AsyncMock()
    ctxs = [_ctx(i, rule, client=shared_client) for i in (11, 12, 13)]
    calls = []

    with patch.object(sc, "_settings", return_value=_Settings(mode="user_only")):
        await _run_send(sender, rule, ctxs, calls)

    assert len(calls) == 1, "默认模式必须仍是一次批量调用"
    assert calls[0]["ids"] == [11, 12, 13]
    assert calls[0]["channel"] == "user"
    assert calls[0]["client"] is shared_client, "user 通道必须用 ctx 自带的 client"


@pytest.mark.asyncio
async def test_default_mode_outcome_has_channel_user(sender):
    rule = _rule()
    ctxs = [_ctx(21, rule)]
    with patch.object(sc, "_settings", return_value=_Settings(mode="user_only")):
        await _run_send(sender, rule, ctxs, [])
    assert ctxs[0].metadata[f"_send_outcome_{rule.id}"]["channel"] == "user"


# ---------------------------------------------------------------- 分流
@pytest.mark.asyncio
async def test_split_covers_all_ids_exactly_once(sender):
    rule = _rule()
    ctxs = [_ctx(i, rule) for i in range(100, 108)]
    bot_client = AsyncMock()
    sc.send_channels.register(sc.SendChannel(name="bot", client=bot_client, weight=3))

    calls = []
    with _split_mode():
        await _run_send(sender, rule, ctxs, calls)

    all_ids = [mid for c in calls for mid in c["ids"]]
    assert sorted(all_ids) == list(range(100, 108)), "分流后必须不重不漏"
    assert len(calls) >= 1


@pytest.mark.asyncio
async def test_split_uses_bot_client_for_bot_channel(sender):
    rule = _rule()
    ctxs = [_ctx(i, rule) for i in range(200, 210)]
    bot_client = AsyncMock()
    sc.send_channels.register(sc.SendChannel(name="bot", client=bot_client, weight=9))

    calls = []
    with _split_mode():
        await _run_send(sender, rule, ctxs, calls)

    bot_calls = [c for c in calls if c["channel"] == "bot"]
    assert bot_calls, "权重 2:9 时应出现 bot 通道调用"
    for c in bot_calls:
        assert c["client"] is bot_client, "bot 通道必须用注册进来的 bot client"


@pytest.mark.asyncio
async def test_album_never_split_across_channels(sender):
    """相册是最容易出事的地方：拆开就会变成两条消息 / 顺序错乱。"""
    rule = _rule()
    album = [_ctx(i, rule, grouped_id=555) for i in (301, 302, 303)]
    bot_client = AsyncMock()
    sc.send_channels.register(sc.SendChannel(name="bot", client=bot_client, weight=1))

    calls = []
    with _split_mode():
        await _run_send(sender, rule, album, calls)

    album_ids = {301, 302, 303}
    for c in calls:
        touched = album_ids & set(c["ids"])
        assert touched in (set(), album_ids), (
            f"相册被拆散：一次调用只带了 {sorted(touched)}，通道={c['channel']}"
        )
    channel = album[0].metadata["send_channel"]
    assert all(c.metadata["send_channel"] == channel for c in album), "相册里每条必须同通道"


@pytest.mark.asyncio
async def test_album_and_single_are_allowed_on_different_channels(sender):
    rule = _rule()
    album = [_ctx(i, rule, grouped_id=777) for i in (401, 402)]
    single = _ctx(403, rule)
    bot_client = AsyncMock()
    sc.send_channels.register(sc.SendChannel(name="bot", client=bot_client, weight=3))

    calls = []
    with _split_mode():
        await _run_send(sender, rule, album + [single], calls)

    all_ids = [mid for c in calls for mid in c["ids"]]
    assert sorted(all_ids) == [401, 402, 403]


@pytest.mark.asyncio
async def test_sticky_channel_survives_resend(sender):
    """已落盘的通道决策必须复用（否则重试=换账号重发第二份）。"""
    rule = _rule()
    ctxs = [_ctx(501, rule, send_channel="bot")]
    bot_client = AsyncMock()
    sc.send_channels.register(sc.SendChannel(name="bot", client=bot_client, weight=1))

    calls = []
    with _split_mode():
        await _run_send(sender, rule, ctxs, calls)

    assert calls[0]["channel"] == "bot"
    assert calls[0]["client"] is bot_client


# ---------------------------------------------------------------- copy 路径
@pytest.mark.asyncio
async def test_copy_unit_uses_channel_client(sender):
    rule = _rule(is_replace=True)
    ctxs = [_ctx(i, rule, send_channel="bot", **{"modified_text_1": "改写"}) for i in (601,)]
    bot_client = AsyncMock()
    sc.send_channels.register(sc.SendChannel(name="bot", client=bot_client, weight=1))

    captured = {}

    class _FakeSender:
        def __init__(self, client):
            captured["client"] = client

        async def send(self, target_id, **kwargs):
            captured["kwargs"] = kwargs

    with _split_mode(), \
         patch("core.helpers.unified_sender.UnifiedSender", _FakeSender), \
         patch("middlewares.sender.forward_recorder"), \
         patch("core.helpers.smart_retry.retry_manager") as retry:
        retry.execute = MagicMock(side_effect=_passthrough)
        await sender._execute_send(rule, ctxs)

    assert captured["client"] is bot_client
    assert captured["kwargs"]["channel"] == "bot", "channel 必须透传到队列层（限流键按通道隔离）"


# ---------------------------------------------------------------- 事件
@pytest.mark.asyncio
async def test_success_event_carries_channel(sender):
    rule = _rule()
    ctxs = [_ctx(701, rule)]
    with patch.object(sc, "_settings", return_value=_Settings(mode="user_only")):
        await _run_send(sender, rule, ctxs, [])
    success = [c for c in sender.bus.publish.await_args_list if c.args[0] == "FORWARD_SUCCESS"]
    assert success and success[0].args[1]["channel"] == "user"
