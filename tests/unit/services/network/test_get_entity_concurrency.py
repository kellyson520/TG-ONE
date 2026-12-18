"""get_entity 解析的并发上限 —— 线上 `获取聊天实体超时` 的回归测试。

线上证据（app.log，2026-12-17 16:32–23:36）：`获取聊天实体超时` 24 行 / 214 个 chat_id 级，
其中 19:00–19:01 那 20 行 / 182 个是同一轮批量统计：`get_multiple_chat_statistics` 的 gather
没有并发上限，182 个 `get_entity` 同时发出去，每个只给 5s，全撞超时。
这里守的是「同时在跑的 get_entity ≤ 并发上限」，以及限流没有动到负缓存 / 退避 / 合并告警的语义。

跑法：PYTHONPATH=. python -m pytest --noconftest -q \
        tests/unit/services/network/test_get_entity_concurrency.py
"""

import asyncio
import sys
import tempfile
import types
from pathlib import Path

import pytest


class _SlimSettings:
    """core.config.settings 的替身：只提供被测模块真正读到的字段。"""

    API_LOG_LEVEL = "INFO"
    ENABLE_API_DEBUG = False

    def __init__(self) -> None:
        # 持久化缓存落到临时目录，别在仓库里留 sqlite 文件
        self.PERSIST_CACHE_SQLITE = (
            Path(tempfile.mkdtemp(prefix="tg_one_cache_")) / "cache.db"
        )

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        return ""


def _structlog_stub() -> types.ModuleType:
    """structlog 没装时的最小替身（core.logging 只在 import 期取这几个名字）。"""
    mod = types.ModuleType("structlog")

    class _LoggerFactory:
        def __init__(self, *a, **k):
            pass

    class _BoundLogger:
        def __init__(self, *a, **k):
            pass

        def bind(self, **k):
            return self

        def __getattr__(self, name):
            return lambda *a, **k: None

    mod.stdlib = types.SimpleNamespace(
        LoggerFactory=_LoggerFactory, BoundLogger=_BoundLogger
    )
    mod.get_logger = lambda *a, **k: _BoundLogger()
    mod.configure = lambda *a, **k: None
    mod.is_configured = lambda: True
    mod.make_filtering_bound_logger = lambda *a, **k: None
    mod.processors = types.SimpleNamespace(
        TimeStamper=lambda **k: None,
        JSONRenderer=lambda **k: None,
        add_log_level=None,
        StackInfoRenderer=lambda: None,
        format_exc_info=None,
        UnicodeDecoder=lambda: None,
        remove_parameters=lambda *a, **k: None,
        add_logger_name=None,
    )
    mod.contextvars = types.SimpleNamespace(
        bind_contextvars=lambda **k: None,
        merge_contextvars=None,
        clear_contextvars=lambda: None,
    )
    mod.dev = types.SimpleNamespace(set_debug=lambda *a, **k: None)
    return mod


def _import_optimizer_module():
    """import 被测模块；这个环境只有 pytest + telethon + sqlalchemy，缺的依赖垫替身。

    依赖装齐（pydantic / structlog 都在）的环境里走真货，一个替身都不装。
    """
    try:
        from services.network import api_optimization

        return api_optimization
    except ModuleNotFoundError:
        if "core.config" not in sys.modules:
            config_mod = types.ModuleType("core.config")
            config_mod.settings = _SlimSettings()
            sys.modules["core.config"] = config_mod
        if "structlog" not in sys.modules:
            sys.modules["structlog"] = _structlog_stub()
            sys.modules["structlog.stdlib"] = sys.modules["structlog"].stdlib
        from services.network import api_optimization

        return api_optimization


api_optimization = _import_optimizer_module()
TelegramAPIOptimizer = api_optimization.TelegramAPIOptimizer


@pytest.fixture(autouse=True)
def _clear_chat_statistics_cache():
    """`cached` 的缓存是进程级单例（键里带 str(self)，对象地址复用就会串），每例清一次。"""
    from core.cache.unified_cache import get_smart_cache

    cache = get_smart_cache("chat_statistics")
    cache.clear()
    yield
    cache.clear()


class _FakeEntity:
    def __init__(self, chat_id: int) -> None:
        self.id = chat_id
        self.participants_count = 1
        self.username = None


class _FakeFullChat:
    """GetFullChannelRequest 的最小返回体。"""

    def __init__(self, chat_id: int) -> None:
        self.full_chat = types.SimpleNamespace(
            read_inbox_max_id=7, participants_count=1
        )


class _FakeClient:
    """假 Telethon client：记录同时在跑的 get_entity 数量（max in-flight）。"""

    def __init__(self, resolve_delay: float = 0.0) -> None:
        self.resolve_delay = resolve_delay
        self.inflight = 0
        self.peak_inflight = 0
        self.resolved = []

    async def get_entity(self, chat_id):
        self.inflight += 1
        self.peak_inflight = max(self.peak_inflight, self.inflight)
        try:
            if self.resolve_delay:
                await asyncio.sleep(self.resolve_delay)
            self.resolved.append(chat_id)
            return _FakeEntity(chat_id)
        finally:
            self.inflight -= 1

    async def __call__(self, request):
        return _FakeFullChat(0)


def test_batch_keeps_inflight_get_entity_under_the_cap():
    """一轮 182 个 chat_id（线上 19:00 那批）：同时在跑的 get_entity ≤ 并发上限。"""
    chat_ids = [1000000000 + i for i in range(182)]
    client = _FakeClient(resolve_delay=0.01)
    optimizer = TelegramAPIOptimizer(client)
    cap = TelegramAPIOptimizer._ENTITY_CONCURRENCY

    results = asyncio.run(optimizer.get_multiple_chat_statistics(chat_ids))

    assert len(results) == len(chat_ids)
    assert client.peak_inflight > 0, "假客户端根本没被调用，用例没测到东西"
    assert client.peak_inflight <= cap, (
        f"max in-flight get_entity = {client.peak_inflight} > 上限 {cap}"
    )
    # 限流之后没人挤兑超时：负缓存和失败计数都该是干净的
    assert optimizer._neg_fail_counts == {}
    assert optimizer._negative_cache == {}


def test_get_entity_waits_for_an_entity_slot():
    """槽位占满时解析不许发出去，放开后立刻恢复 —— 卡点在 get_entity 上。"""
    async def scenario():
        client = _FakeClient(resolve_delay=0.0)
        optimizer = TelegramAPIOptimizer(client)
        cap = TelegramAPIOptimizer._ENTITY_CONCURRENCY
        for _ in range(cap):
            await optimizer._entity_semaphore.acquire()

        task = asyncio.create_task(optimizer.get_chat_statistics(1234567890))
        await asyncio.sleep(0.05)
        blocked_peak = client.peak_inflight

        for _ in range(cap):
            optimizer._entity_semaphore.release()

        await asyncio.wait_for(task, timeout=5)
        return blocked_peak, client.peak_inflight

    blocked_peak, peak_after = asyncio.run(scenario())
    assert blocked_peak == 0, "没有槽位却把 get_entity 发出去了"
    assert peak_after == 1


def test_entity_resolve_is_not_blocked_by_api_semaphore():
    """解析走自己的信号量：_api_semaphore 占满时解析照样能跑（两条路不嵌套）。"""
    async def scenario():
        client = _FakeClient(resolve_delay=0.0)
        optimizer = TelegramAPIOptimizer(client)
        cap = TelegramAPIOptimizer._API_CONCURRENCY
        for _ in range(cap):
            await optimizer._api_semaphore.acquire()

        task = asyncio.create_task(optimizer.get_chat_statistics(1234567890))
        await asyncio.sleep(0.05)
        resolved_while_api_full = len(client.resolved)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(cap):
            optimizer._api_semaphore.release()
        return resolved_while_api_full

    assert asyncio.run(scenario()) == 1


def test_timeout_releases_slot_and_keeps_backoff_semantics():
    """解析超时后槽位要归还；负缓存 / 指数退避 / 合并告警的语义一点没改。"""
    async def scenario():
        client = _FakeClient(resolve_delay=10.0)  # 永远不会按期返回
        optimizer = TelegramAPIOptimizer(client)
        # 用已有的重试档旋钮把等待压到 50ms，免得跑一次用例等 5s（不是新超时常量）
        optimizer._RETRY_TIMEOUT = 0.05
        chat_id = 1234567890
        optimizer._neg_fail_counts[str(chat_id)] = 1  # 预置：之前已经失败过 1 次

        result = await optimizer.get_chat_statistics(chat_id)

        expected_ttl = min(
            TelegramAPIOptimizer._NEGATIVE_CACHE_TTL * 2,
            TelegramAPIOptimizer._NEGATIVE_CACHE_MAX_TTL,
        )
        assert result == {}
        assert optimizer._neg_fail_counts[str(chat_id)] == 2
        assert optimizer._negative_cache[str(chat_id)][1] == expected_ttl
        # 超时仍然登记到 _note_entity_timeout 的合并窗口里
        assert [entry[:2] for entry in optimizer._timeout_burst] == [(str(chat_id), 2)]

        # 槽位归还了：换一个正常 id 能立刻跑完，不被这次超时卡住
        client.resolve_delay = 0.0
        ok = await asyncio.wait_for(
            optimizer.get_chat_statistics(1234567891), timeout=1
        )
        assert ok.get("chat_id") == 1234567891

    asyncio.run(scenario())
