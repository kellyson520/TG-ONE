"""forward_messages_queued / forward_messages_batch 的批量语义测试。

重点：
1. 多 id 走批量、单 id 走单条；
2. `message_thread_id` 必须真的传到 top_msg_id（以前透传进 api_optimizer 会 TypeError，
   被当成「批量失败」静默降级成逐条，话题规则永远吃不到批量）；
3. 整批失败降级逐条时，失败的 id 必须落到 failed_ids，不能只 log 一句就 return（伪造成功）；
4. FloodWait / 可重试错误必须整批上抛，绝不拆成 N 次单条（那会把限流放大 N 倍）；
5. 120 个 id 必须按 chunk 切块，且 random_id 稳定可复现（重试幂等）。
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.queue_service import forward_messages_queued
from services.network.telegram_api_optimizer import api_optimizer


class _PassthroughQueue:
    """telegram_queue_service.run_guarded_operation 的替身：直接执行 lambda。"""

    async def run_guarded_operation(self, target_key, pair_key, operation_name, func, **kwargs):
        return await func()


@pytest.fixture
def guarded():
    with patch("services.queue_service.telegram_queue_service", new=_PassthroughQueue()):
        yield


@pytest.mark.asyncio
async def test_multi_id_uses_batch_with_thread(guarded):
    client = AsyncMock()
    batch = AsyncMock(return_value="BATCH_OK")
    with patch.object(api_optimizer, "forward_messages_batch", new=batch):
        res = await forward_messages_queued(
            client, -1001, -1002, [11, 12, 13], message_thread_id=777
        )
    assert res == "BATCH_OK"
    kwargs = batch.await_args.kwargs
    assert kwargs["message_thread_id"] == 777, "话题 ID 必须传到批量请求（top_msg_id）"
    assert batch.await_args.args[3] == [11, 12, 13]


@pytest.mark.asyncio
async def test_single_id_uses_single_path(guarded):
    client = AsyncMock()
    client.forward_messages = AsyncMock(return_value="SINGLE_OK")
    batch = AsyncMock()
    with patch.object(api_optimizer, "forward_messages_batch", new=batch):
        res = await forward_messages_queued(client, -1001, -1002, 42)
    assert res == "SINGLE_OK"
    batch.assert_not_awaited()
    assert client.forward_messages.await_args.args[1] == 42


@pytest.mark.asyncio
async def test_batch_failure_falls_back_and_reports_failed_ids(guarded):
    """整批 400 时逐条重试：成功的进 sent_ids，失败的进 failed_ids（不许静默吞）。"""
    client = AsyncMock()

    async def fake_single(target, msg_id, from_peer=None, **kwargs):
        if msg_id == 12:
            raise ValueError("MessageIdInvalidError: message not found")
        return f"ok-{msg_id}"

    client.forward_messages = AsyncMock(side_effect=fake_single)
    batch = AsyncMock(side_effect=ValueError("400 CHANNEL_PRIVATE"))
    with patch.object(api_optimizer, "forward_messages_batch", new=batch):
        details = await forward_messages_queued(
            client, -1001, -1002, [11, 12, 13], return_details=True
        )

    assert details["sent_ids"] == [11, 13]
    assert list(details["failed_ids"]) == [12]
    assert "MessageIdInvalidError" in details["failed_ids"][12]


@pytest.mark.asyncio
async def test_flood_wait_is_not_downgraded(guarded):
    """限流必须整批抛出：拆成 N 次单条只会把 FloodWait 放大。"""
    from services.queue_service import FloodWaitException

    client = AsyncMock()
    client.forward_messages = AsyncMock()
    batch = AsyncMock(side_effect=FloodWaitException(30))
    with patch.object(api_optimizer, "forward_messages_batch", new=batch):
        with pytest.raises(FloodWaitException):
            await forward_messages_queued(client, -1001, -1002, [11, 12, 13])
    client.forward_messages.assert_not_awaited()


@pytest.mark.asyncio
async def test_ids_dedup_keeps_order(guarded):
    client = AsyncMock()
    batch = AsyncMock(return_value=None)
    with patch.object(api_optimizer, "forward_messages_batch", new=batch):
        await forward_messages_queued(client, -1001, -1002, [13, 11, 13, 12])
    assert batch.await_args.args[3] == [13, 11, 12], "去重但不许改变到达顺序"


@pytest.mark.asyncio
async def test_batch_disabled_loops_single(guarded):
    client = AsyncMock()
    client.forward_messages = AsyncMock(return_value="SINGLE")
    batch = AsyncMock()
    with patch.object(api_optimizer, "forward_messages_batch", new=batch), \
         patch("services.queue_service.settings") as fake_settings:
        fake_settings.ENABLE_BATCH_FORWARD_API = False
        res = await forward_messages_queued(client, -1001, -1002, [11, 12])
    batch.assert_not_awaited()
    assert client.forward_messages.await_count == 1  # 单条路径整列表一次发
    assert res == "SINGLE"


# ---------------------------------------------------------------- 切块 / random_id
class _FakeClient:
    def __init__(self):
        self.requests = []

    async def __call__(self, request):
        self.requests.append(request)
        return f"resp-{len(self.requests)}"


@pytest.mark.asyncio
async def test_batch_chunks_over_100_ids():
    fake = _FakeClient()
    ids = list(range(1, 121))  # 120 个
    res = await api_optimizer.forward_messages_batch(
        fake, -1001, -1002, ids, chunk_size=50
    )
    assert len(fake.requests) == 3, "120 个 id 按 50 切块 → 3 次请求"
    assert [len(r.id) for r in fake.requests] == [50, 50, 20]
    assert isinstance(res, list) and len(res) == 3


@pytest.mark.asyncio
async def test_chunk_size_never_exceeds_100():
    fake = _FakeClient()
    await api_optimizer.forward_messages_batch(fake, -1001, -1002, list(range(1, 251)), chunk_size=500)
    assert all(len(r.id) <= 100 for r in fake.requests)
    assert sum(len(r.id) for r in fake.requests) == 250


@pytest.mark.asyncio
async def test_random_id_is_deterministic_for_retry():
    fake1, fake2 = _FakeClient(), _FakeClient()
    await api_optimizer.forward_messages_batch(fake1, -1001, -1002, [7, 8], chunk_size=10)
    await api_optimizer.forward_messages_batch(fake2, -1001, -1002, [7, 8], chunk_size=10)
    assert fake1.requests[0].random_id == fake2.requests[0].random_id, "重试必须复用同一 random_id 才幂等"
    r = fake1.requests[0]
    assert len(r.random_id) == len(r.id)
    assert all(0 <= x < 2 ** 63 for x in r.random_id)
