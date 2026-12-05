
import pytest
import asyncio
from unittest.mock import MagicMock, AsyncMock, patch
from services.network.api_optimization import TelegramAPIOptimizer
from telethon.tl.types import Channel

@pytest.fixture
def mock_client():
    client = AsyncMock()
    # Ensure get_entity is also an AsyncMock (implied by AsyncMock parent but setting explicit doesn't hurt)
    return client

@pytest.fixture
def optimizer(mock_client):
    return TelegramAPIOptimizer(mock_client)

@pytest.mark.asyncio
async def test_get_chat_statistics_success(optimizer, mock_client):
    """Test successful retrieval of chat statistics"""
    # Mock entity
    mock_entity = MagicMock(spec=Channel)
    mock_entity.id = 123
    mock_entity.title = "Test Channel"
    mock_client.get_entity.return_value = mock_entity
    
    # Mock full chat response
    mock_full_chat = MagicMock()
    mock_full_chat.full_chat = MagicMock()
    mock_full_chat.full_chat.read_inbox_max_id = 1000
    mock_full_chat.full_chat.participants_count = 500
    
    mock_client.return_value = mock_full_chat
    
    stats = await optimizer.get_chat_statistics(123)
    
    assert stats['chat_id'] == 123
    assert stats['total_messages'] == 1000
    assert stats['participants_count'] == 500
    assert stats['api_method'] == "GetFullChannelRequest"

@pytest.mark.asyncio
async def test_get_chat_statistics_timeout_fallback(optimizer, mock_client):
    """Test fallback when GetFullChannelRequest times out"""
    # Mock entity with some basic info
    mock_entity = MagicMock(spec=Channel)
    mock_entity.id = 456
    mock_entity.title = "Slow Channel"
    mock_entity.participants_count = 100 # Basic info on entity
    mock_entity.username = "slow_channel"
    mock_client.get_entity.return_value = mock_entity
    
    # Mock timeout on Full Request
    mock_client.side_effect = asyncio.TimeoutError
    
    stats = await optimizer.get_chat_statistics(456)
    
    # Should use fallback
    assert stats['chat_id'] == 456
    assert stats['participants_count'] == 100
    assert stats['api_method'] == "EntityFallback"
    assert stats['total_messages'] == 0 # Cannot get this from basic entity

@pytest.mark.asyncio
async def test_get_chat_statistics_get_entity_fail(optimizer, mock_client):
    """Test failure when get_entity fails"""
    mock_client.get_entity.side_effect = Exception("Network Error")
    
    stats = await optimizer.get_chat_statistics(789)
    assert stats == {}


# ── 不可达 chat_id 的超时代价与告警噪音 ───────────────────────────────────────
# 线上实测（2026-12-05 06:57:01 一秒内 13 条）：14 个不可达 chat_id 每轮定时任务
# 都吃满 5.000s 精确超时，而告警是「一条一个 id」，把 app.log 刷满却看不出是同一批。

def _clear_stats_cache():
    """清掉 get_chat_statistics 的 unified_cache，避免第二次调用直接命中缓存"""
    from core.cache.unified_cache import get_smart_cache
    get_smart_cache("chat_statistics", l1_ttl=1, l2_ttl=2).clear()


@pytest.fixture
def timeout_client():
    """get_entity 永远超时的 client：记录每次传入的 timeout 值"""
    timeouts = []

    async def fake_wait_for(coro, timeout):
        timeouts.append(timeout)
        if hasattr(coro, "close"):
            coro.close()  # 避免 "coroutine was never awaited"
        raise asyncio.TimeoutError()

    client = AsyncMock()
    return client, timeouts, fake_wait_for


@pytest.mark.asyncio
async def test_retry_uses_shorter_timeout_and_escalates(timeout_client, monkeypatch):
    """第一次给满 5s，失败过的 id 只给 1.5s；退避档位继续升"""
    client, timeouts, fake_wait_for = timeout_client
    optimizer = TelegramAPIOptimizer(client)
    monkeypatch.setattr("services.network.api_optimization.asyncio.wait_for", fake_wait_for)

    clock = {"now": 1000.0}
    monkeypatch.setattr("services.network.api_optimization.time.time", lambda: clock["now"])

    _clear_stats_cache()
    await optimizer.get_chat_statistics(1234567890)
    assert timeouts[-1] == 5.0
    assert optimizer._neg_fail_counts["1234567890"] == 1
    assert optimizer._negative_cache["1234567890"][1] == optimizer._NEGATIVE_CACHE_TTL

    # 走过冷却期（否则会命中负反馈缓存直接返回，压根不会再试）
    clock["now"] += optimizer._NEGATIVE_CACHE_TTL + 1
    _clear_stats_cache()
    await optimizer.get_chat_statistics(1234567890)
    assert timeouts[-1] == 1.5, "失败过的 id 不该再等满 5 秒"
    assert optimizer._neg_fail_counts["1234567890"] == 2
    assert optimizer._negative_cache["1234567890"][1] == optimizer._NEGATIVE_CACHE_TTL * 2


@pytest.mark.asyncio
async def test_burst_of_timeouts_logs_one_summary(timeout_client, monkeypatch):
    """一轮里多个 id 同时超时 → 只留一条汇总告警，而不是一条一个 id"""
    client, _, fake_wait_for = timeout_client
    optimizer = TelegramAPIOptimizer(client)
    optimizer._TIMEOUT_BURST_WINDOW = 0.01
    monkeypatch.setattr("services.network.api_optimization.asyncio.wait_for", fake_wait_for)

    with patch("services.network.api_optimization.logger") as log:
        for chat_id in (1111111111, 2222222222, 3333333333):
            _clear_stats_cache()
            await optimizer.get_chat_statistics(chat_id)
        flush_task = optimizer._timeout_flush_task
        assert flush_task is not None
        await flush_task   # 等合并窗口结束

    assert log.warning.call_count == 1, "三个 id 不该产生三条告警"
    message = str(log.warning.call_args[0])
    assert "3 个 chat_id" in message
    assert "1111111111" in message


@pytest.mark.asyncio
async def test_single_timeout_keeps_readable_message(timeout_client, monkeypatch):
    """只有一个 id 超时时，保持原来那条好读的日志（含 id / 第几次 / 冷却秒数）"""
    client, _, fake_wait_for = timeout_client
    optimizer = TelegramAPIOptimizer(client)
    optimizer._TIMEOUT_BURST_WINDOW = 0.01
    monkeypatch.setattr("services.network.api_optimization.asyncio.wait_for", fake_wait_for)

    with patch("services.network.api_optimization.logger") as log:
        _clear_stats_cache()
        await optimizer.get_chat_statistics(1249729895)
        flush_task = optimizer._timeout_flush_task
        assert flush_task is not None
        await flush_task

    assert log.warning.call_count == 1
    message = str(log.warning.call_args[0])
    assert "获取聊天实体超时: 1249729895" in message
    assert "连续第 1 次" in message


@pytest.mark.asyncio
async def test_success_clears_backoff_state(optimizer, mock_client):
    """拿到实体后必须把退避状态清干净，否则下次偶发失败会直接按高挡位冷却"""
    optimizer._neg_fail_counts["1234567890"] = 3
    optimizer._negative_cache["1234567890"] = (0.0, 480.0)

    mock_entity = MagicMock(spec=Channel)
    mock_entity.id = 1234567890
    mock_entity.title = "Recovered"
    mock_client.get_entity.return_value = mock_entity
    mock_client.side_effect = asyncio.TimeoutError  # GetFullChannel 超时 → 走降级

    _clear_stats_cache()
    await optimizer.get_chat_statistics(1234567890)

    assert "1234567890" not in optimizer._neg_fail_counts
    assert "1234567890" not in optimizer._negative_cache
