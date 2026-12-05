"""TTL 记忆层测试：面板聚合接口靠它把「每次刷新重算」变成「每 N 秒算一次」。"""
import asyncio

import pytest

from core.cache.ttl_memo import TTLMemo, memoized


class TestTTLMemo:
    @pytest.mark.asyncio
    async def test_hits_within_ttl_and_misses_after(self):
        memo = TTLMemo(ttl=0.2)
        calls = []

        async def factory():
            calls.append(1)
            return len(calls)

        assert await memo.get_or_compute("k", factory) == 1
        assert await memo.get_or_compute("k", factory) == 1
        assert len(calls) == 1, "TTL 内不应重算"

        await asyncio.sleep(0.25)
        assert await memo.get_or_compute("k", factory) == 2
        assert len(calls) == 2

    @pytest.mark.asyncio
    async def test_single_flight_coalesces_concurrent_callers(self):
        """面板一次刷新会并发打 4 个接口 —— 同一个 key 只能算一次"""
        memo = TTLMemo(ttl=5.0)
        calls = []

        async def slow():
            calls.append(1)
            await asyncio.sleep(0.1)
            return "payload"

        results = await asyncio.gather(*[memo.get_or_compute("k", slow) for _ in range(8)])
        assert results == ["payload"] * 8
        assert len(calls) == 1
        stats = memo.stats()
        assert stats["coalesced"] == 7
        assert stats["misses"] == 1

    @pytest.mark.asyncio
    async def test_exception_is_not_cached(self):
        memo = TTLMemo(ttl=5.0)
        attempts = []

        async def boom():
            attempts.append(1)
            raise RuntimeError("db down")

        for _ in range(3):
            with pytest.raises(RuntimeError):
                await memo.get_or_compute("k", boom)
        assert len(attempts) == 3, "失败结果不能进缓存，否则一次抖动=5 秒空数据"

    @pytest.mark.asyncio
    async def test_eviction_keeps_entries_bounded(self):
        memo = TTLMemo(ttl=60, max_entries=3)
        for i in range(6):
            await memo.get_or_compute("k%d" % i, lambda i=i: asyncio.sleep(0, result=i))
        assert memo.stats()["entries"] <= 3
        assert memo.stats()["evictions"] >= 3

    @pytest.mark.asyncio
    async def test_invalidate(self):
        memo = TTLMemo(ttl=60)
        calls = []

        async def factory():
            calls.append(1)
            return len(calls)

        await memo.get_or_compute("k", factory)
        memo.invalidate("k")
        assert await memo.get_or_compute("k", factory) == 2


class TestMemoizedDecorator:
    @pytest.mark.asyncio
    async def test_caches_by_params(self):
        calls = []

        @memoized(ttl=5)
        async def compute(days: int = 1):
            calls.append(days)
            return {"days": days}

        assert await compute(days=1) == {"days": 1}
        assert await compute(days=1) == {"days": 1}
        assert await compute(days=7) == {"days": 7}
        assert calls == [1, 7], "不同参数要分开缓存"

    @pytest.mark.asyncio
    async def test_returned_value_is_copied(self):
        """调用方就地改返回值不能污染缓存"""
        @memoized(ttl=5)
        async def compute():
            return {"items": [1, 2, 3]}

        first = await compute()
        first["items"].append(999)
        second = await compute()
        assert second == {"items": [1, 2, 3]}
