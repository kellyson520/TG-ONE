"""实体缓存缺失的补偿逻辑测试。

线上真实报错：
    ValueError: Could not find the input entity for PeerUser(user_id=8836336107)
任务类型 process_message，来源是一个 bot 私聊（「拼车小助手」）。

根因：Telethon 解析纯数字 chat_id 必须有 access_hash；重启后 session 缓存里没有时
直接 ValueError。原来的"恢复"是 client.get_entity(chat_id) —— 对纯数字 user_id
同样抛这个错，等于没修。正确做法是拉一遍 dialogs 把 access_hash 写回 session。
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services import queue_service as qs


async def _run_guarded_passthrough(target_key, pair_key, op_name, func, **kwargs):
    """run_guarded_operation 的替身：直接 await 被测函数。

    注意必须 async —— 用同步 lambda 返回协程会让 AsyncMock 把协程原样吐出来
    （TypeError: 'coroutine' object is not subscriptable）。
    """
    return await func()


def _client_that_misses_then_works(peer_id=8836336107):
    """第一次 get_messages 抛实体缺失，iter_dialogs 之后成功。"""
    state = {"warmed": False, "dial_calls": 0, "msg_calls": 0}

    async def get_messages(chat_id, ids=None, **kwargs):
        state["msg_calls"] += 1
        if not state["warmed"]:
            raise ValueError(
                "Could not find the input entity for PeerUser(user_id=%d) (PeerUser)." % peer_id
            )
        return [SimpleNamespace(id=394369)]

    async def iter_dialogs(limit=None):
        state["dial_calls"] += 1
        state["warmed"] = True
        for i in range(3):
            yield SimpleNamespace(id=i, entity=SimpleNamespace(id=1000 + i))

    client = SimpleNamespace(
        get_messages=AsyncMock(side_effect=get_messages),
        iter_dialogs=MagicMock(side_effect=lambda limit=None: iter_dialogs(limit)),
    )
    return client, state


@pytest.fixture(autouse=True)
def _reset_cooldown():
    # 冷却按 client 分桶（dict），bot 通道的预热不能吃掉 user 通道的冷却
    qs._ENTITY_WARM_LAST_TS.clear()
    qs._ENTITY_WARM_LOCKS.clear()
    yield
    qs._ENTITY_WARM_LAST_TS.clear()
    qs._ENTITY_WARM_LOCKS.clear()


@pytest.mark.asyncio
async def test_entity_miss_pulls_dialogs_and_retries():
    client, state = _client_that_misses_then_works()
    with patch.object(qs, "settings", SimpleNamespace(ENTITY_RECOVERY_COOLDOWN_S=60, ENTITY_CACHE_WARM_LIMIT=500)), \
         patch.object(qs.telegram_queue_service, "run_guarded_operation",
                      AsyncMock(side_effect=_run_guarded_passthrough)):
        msgs = await qs.get_messages_queued(client, 8836336107, ids=[394369])
    assert msgs[0].id == 394369, "补完缓存后必须重试成功"
    assert state["dial_calls"] == 1
    assert state["msg_calls"] == 2


@pytest.mark.asyncio
async def test_cooldown_prevents_dialog_storm():
    """短时间内第二个坏 chat_id 不许再拉一遍 dialogs（否则被坏任务拖死）。"""
    client, state = _client_that_misses_then_works()
    settings = SimpleNamespace(ENTITY_RECOVERY_COOLDOWN_S=60, ENTITY_CACHE_WARM_LIMIT=500)
    with patch.object(qs, "settings", settings), \
         patch.object(qs.telegram_queue_service, "run_guarded_operation",
                      AsyncMock(side_effect=_run_guarded_passthrough)):
        await qs.get_messages_queued(client, 8836336107, ids=[394369])
        state["warmed"] = False  # 模拟另一个仍然坏掉的 peer
        with pytest.raises(ValueError):
            await qs.get_messages_queued(client, 999999999, ids=[1])
    assert state["dial_calls"] == 1, "冷却期内不许重复拉 dialogs"


@pytest.mark.asyncio
async def test_warm_disabled_keeps_original_error():
    client, state = _client_that_misses_then_works()
    with patch.object(qs, "settings", SimpleNamespace(ENTITY_RECOVERY_COOLDOWN_S=60, ENTITY_CACHE_WARM_LIMIT=0)), \
         patch.object(qs.telegram_queue_service, "run_guarded_operation",
                      AsyncMock(side_effect=_run_guarded_passthrough)):
        with pytest.raises(ValueError):
            await qs.get_messages_queued(client, 8836336107, ids=[394369])
    assert state["dial_calls"] == 0


@pytest.mark.asyncio
async def test_other_value_errors_are_not_treated_as_entity_miss():
    client = SimpleNamespace(
        get_messages=AsyncMock(side_effect=ValueError("some other problem")),
        iter_dialogs=MagicMock(),
    )
    with patch.object(qs, "settings", SimpleNamespace(ENTITY_RECOVERY_COOLDOWN_S=60, ENTITY_CACHE_WARM_LIMIT=500)), \
         patch.object(qs.telegram_queue_service, "run_guarded_operation",
                      AsyncMock(side_effect=_run_guarded_passthrough)):
        with pytest.raises(ValueError, match="some other problem"):
            await qs.get_messages_queued(client, 1, ids=[2])
    client.iter_dialogs.assert_not_called()


def test_is_entity_cache_miss_matcher():
    assert qs._is_entity_cache_miss(ValueError("Could not find the input entity for PeerUser(user_id=1)"))
    assert not qs._is_entity_cache_miss(ValueError("Something else"))
