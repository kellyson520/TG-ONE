"""队列层「通道维度」的单元测试。

守两件事：
1. **user 通道的限流键与历史逐字相同**（`channel_scope("user", k) == k`），否则上线后
   老限流状态全部失效、重启瞬间打穿 pacing。
2. **通道之间互不干扰**：bot 吃到的 FloodWait 不能把 user 一起冻住。这条如果破了，
   多通道不但不提速，反而会让吞吐腰斩 —— 这是双通道最容易踩的坑。

顺带钉住一处历史笔误：copy 路径（source_chat_id=None）的 pair 键原来被写成
`f"bot->{target}"`，那个字面量 "bot" 与真正的 bot 通道毫无关系，多通道下会让
「无源 copy 发送」和「bot 通道」共用一把锁。
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services import queue_service as qs


@pytest.fixture
def svc():
    """干净的 TelegramQueueService：无 pacing 延迟、无残留键。"""
    s = qs.TelegramQueueService()
    s._global_next_at = 0.0
    s._target_next_at = {}
    s._pair_next_at = {}
    s._flood_wait_until.clear()
    with patch.object(s, "_pacing_interval_seconds", return_value=0.0):
        yield s


async def _call(svc, channel, target=-1001234, source=None, result="ok"):
    captured = {}

    # 必须是同步函数：生产代码是 `self._update_next_at(target_key, pair_key)` 直接调用，
    # 写成 async 会得到一个没被 await 的协程，断言就永远拿不到键。
    def _update(target_key, pair_key):
        captured["target_key"] = target_key
        captured["pair_key"] = pair_key

    svc._update_next_at = _update
    out = await svc.run_guarded_operation(
        target, source, "SendMsg", AsyncMock(return_value=result),
        handle_flood_wait_sleep=False, channel=channel,
    )
    return out, captured


# ---------------------------------------------------------------- 键隔离
@pytest.mark.asyncio
async def test_user_channel_keys_are_byte_identical_to_legacy(svc):
    _, keys = await _call(svc, "user", target=-1001234, source=-1009999)
    assert keys["target_key"] == "-1001234", "user 通道的 target 键必须原样"
    assert keys["pair_key"] == "-1009999->-1001234"


@pytest.mark.asyncio
async def test_bot_channel_keys_are_scoped(svc):
    _, keys = await _call(svc, "bot", target=-1001234, source=-1009999)
    assert keys["target_key"] == "bot|-1001234"
    assert keys["pair_key"] == "bot|-1009999->-1001234"


@pytest.mark.asyncio
async def test_two_channels_never_share_a_key(svc):
    _, user_keys = await _call(svc, "user", target=-1001234)
    _, bot_keys = await _call(svc, "bot", target=-1001234)
    assert user_keys["target_key"] != bot_keys["target_key"]
    assert user_keys["pair_key"] != bot_keys["pair_key"]


@pytest.mark.asyncio
async def test_copy_path_does_not_use_bot_literal(svc):
    """历史笔误：source=None 时 pair 键曾是 'bot->{target}'，与 bot 通道撞名。"""
    _, user_keys = await _call(svc, "user", target=-1001234, source=None)
    assert user_keys["pair_key"] == "nosource->-1001234"
    assert not user_keys["pair_key"].startswith("bot->")

    _, bot_keys = await _call(svc, "bot", target=-1001234, source=None)
    assert bot_keys["pair_key"] == "bot|nosource->-1001234"


# ---------------------------------------------------------------- FloodWait 隔离
@pytest.mark.asyncio
async def test_flood_wait_on_bot_does_not_freeze_user(svc):
    """核心不变量：一条通道被限流，另一条必须照常发。"""
    svc._flood_wait_until["bot|-1001234"] = __import__("time").time() + 300
    assert svc._flood_wait_remaining("bot|-1001234") > 0
    assert svc._flood_wait_remaining("-1001234") == 0, "user 通道不该被 bot 的限流波及"

    out, _ = await _call(svc, "user", target=-1001234)
    assert out == "ok", "user 通道必须仍然能发出去"


@pytest.mark.asyncio
async def test_flood_wait_is_recorded_on_its_own_channel_key(svc):
    """限流必须记在「本通道的键」上：否则 user 通道会连带被冻 7 秒×N 次。"""
    async def _boom():
        raise Exception("A wait of 7 seconds is required")

    with patch.object(qs.asyncio, "sleep", AsyncMock()):
        with pytest.raises(qs.FloodWaitException):
            await svc.run_guarded_operation(
                -1001234, -1009999, "SendMsg", _boom,
                handle_flood_wait_sleep=False, channel="bot",
            )

    assert svc._flood_wait_remaining("bot|-1001234") > 0
    assert svc._flood_wait_remaining("-1001234") == 0, "user 通道不该被记录限流"


# ---------------------------------------------------------------- 参数不泄漏
@pytest.mark.asyncio
async def test_send_message_queued_does_not_leak_channel_to_client():
    """channel 是队列层的参数，绝不能透进 Telethon 的 send_message。"""
    client = MagicMock()
    client.send_message = AsyncMock(return_value="sent")
    seen = {}

    async def _guarded(target_chat_id, source_chat_id, op, func, **kwargs):
        seen["channel"] = kwargs.get("channel")
        return await func()

    with patch.object(qs.telegram_queue_service, "run_guarded_operation", _guarded):
        await qs.send_message_queued(client, -1001234, "hello", channel="bot")

    assert seen["channel"] == "bot"
    kwargs = client.send_message.await_args.kwargs
    assert "channel" not in kwargs, "channel 泄漏到 Telethon 参数里了"
