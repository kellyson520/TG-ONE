"""极简 TTL 记忆层：用内存换 CPU，专治「同一个聚合结果被面板反复重算」。

设计要点（都是踩过的坑）：
* **single-flight**：并发 10 个请求同时进来只算一次，其余等待同一份结果
  —— 否则面板一次刷新并发 4 个接口，缓存反而是 4 倍的冷启动。
* **异常不进缓存**：算失败就抛给调用方，别把空结果缓存 5 秒。
* **有界**：max_entries 满了淘汰最旧（面板接口的 key 基数很小，够用）。
* **可观测**：hits/misses/evictions/耗时，方便在 /healthz 或日志里看命中率。
"""
import asyncio
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple


class TTLMemo:
    def __init__(self, ttl: float = 5.0, max_entries: int = 256):
        self.ttl = float(ttl)
        self.max_entries = int(max_entries)
        self._store: Dict[str, Tuple[float, Any]] = {}
        self._inflight: Dict[str, asyncio.Task] = {}
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._coalesced = 0

    async def get_or_compute(self, key: str, factory: Callable[[], Awaitable[Any]]) -> Any:
        now = time.monotonic()
        cached = self._store.get(key)
        if cached is not None and now - cached[0] < self.ttl:
            self._hits += 1
            return cached[1]

        task = self._inflight.get(key)
        if task is not None:
            # 有人正在算同一个 key —— 等它的结果，不要重复算
            self._coalesced += 1
            return await asyncio.shield(task)

        self._misses += 1
        task = asyncio.ensure_future(factory())
        self._inflight[key] = task
        try:
            value = await asyncio.shield(task)
        finally:
            self._inflight.pop(key, None)
        # 只有成功的结果才进缓存
        self._put(key, value)
        return value

    def _put(self, key: str, value: Any) -> None:
        if len(self._store) >= self.max_entries and key not in self._store:
            oldest = min(self._store.items(), key=lambda kv: kv[1][0])[0]
            self._store.pop(oldest, None)
            self._evictions += 1
        self._store[key] = (time.monotonic(), value)

    def invalidate(self, key: Optional[str] = None) -> None:
        if key is None:
            self._store.clear()
        else:
            self._store.pop(key, None)

    def stats(self) -> Dict[str, Any]:
        total = self._hits + self._misses
        return {
            "ttl_seconds": self.ttl,
            "entries": len(self._store),
            "hits": self._hits,
            "misses": self._misses,
            "coalesced": self._coalesced,
            "evictions": self._evictions,
            "hit_rate": round(self._hits / total, 3) if total else 0.0,
        }


def memoized(ttl: float = 5.0, max_entries: int = 128, copy_result: bool = True):
    """给 async 方法/函数套一层 TTL 记忆（按函数名 + 参数做 key）。

    面板这类「同一份聚合结果被反复拉」的接口，直接用这个装饰器即可，
    不用去改调用方。`copy_result=True` 会深拷贝返回值，避免调用方就地改坏缓存。
    """
    import copy
    import functools

    def decorator(func):
        memo = TTLMemo(ttl=ttl, max_entries=max_entries)

        def _key(args, kwargs):
            return "%s|%r|%r" % (func.__qualname__, args, sorted(kwargs.items()))

        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            async def _compute():
                value = await func(*args, **kwargs)
                return copy.deepcopy(value) if copy_result else value
            result = await memo.get_or_compute(_key(args, kwargs), _compute)
            return copy.deepcopy(result) if copy_result else result

        wrapper.cache_stats = memo.stats      # type: ignore[attr-defined]
        wrapper.invalidate = memo.invalidate  # type: ignore[attr-defined]
        return wrapper

    return decorator
