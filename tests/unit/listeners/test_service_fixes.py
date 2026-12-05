"""TG 服务侧三个线上 bug 的回归测试。

背景（2026-12-05 巡检）：
1. 每小时 300+ 条 `[Fetch] 源消息确实不存在`，其中一个会话占 240 条；任务表里
   917 个 failed 全是 "Source message not found"。根因：用户账号在几百个会话里，
   监听器**不区分有没有规则**，每条消息都建 process_message 任务，worker 再全量
   get_messages —— 大部分会话早已退出/受限，永远取不到。
2. `RuleQueryService.get_all_rules_with_chats()` 被当类方法调用
   → TypeError: missing 1 required positional argument: 'self'（规则菜单整个不可用）。
"""
import logging

import pytest


class TestMonitoredChatFilter:
    """监听器入队前的规则过滤。"""

    def test_should_enqueue_blocks_unmonitored_chat(self):
        from listeners.message_listener import _should_enqueue

        assert _should_enqueue(-1001431595717, {-1002146561116}) is False

    def test_should_enqueue_allows_monitored_chat(self):
        from listeners.message_listener import _should_enqueue

        assert _should_enqueue(-1002146561116, {-1002146561116}) is True

    def test_should_enqueue_fails_open_when_lookup_failed(self):
        """查不到集合时必须放行：宁可多建任务，也不能漏掉真规则的消息。"""
        from listeners.message_listener import _should_enqueue

        assert _should_enqueue(-1001431595717, None) is True


class TestSourceMissLogLimiter:
    """源消息缺失告警必须按 chat 聚合，不能刷屏。"""

    def test_repeated_identical_warning_is_aggregated(self):
        from services.worker_service import _ChatLogLimiter

        limiter = _ChatLogLimiter(interval=300.0)
        first, suppressed_first = limiter.should_log(-1001431595717)
        assert first is True and suppressed_first == 0

        for _ in range(9):
            should, _ = limiter.should_log(-1001431595717)
            assert should is False, "同一窗口内不该重复放行"

        # 换一个 chat 不受影响
        other, _ = limiter.should_log(-1001712944034)
        assert other is True

    def test_window_expiry_reports_suppressed_count(self):
        import time as _t

        from services.worker_service import _ChatLogLimiter

        limiter = _ChatLogLimiter(interval=300.0)
        assert limiter.should_log("chat")[0] is True
        for _ in range(3):
            assert limiter.should_log("chat")[0] is False
        # 把窗口拨回 5 分钟前，模拟下一个窗口
        limiter._last["chat"] = _t.time() - 301
        should, suppressed = limiter.should_log("chat")
        assert should is True
        assert suppressed == 3, f"应报出被压掉的次数，实际 {suppressed}"


class TestForwardManagementRuleQuery:
    """规则菜单不能再踩「类调用实例方法」。"""

    @pytest.mark.asyncio
    async def test_get_channel_rules_uses_container_service(self, monkeypatch):
        from handlers.button import forward_management as fm
        from core import container as container_module

        class FakeService:
            async def get_all_rules_with_chats(self):
                return ["rule-a", "rule-b"]

        monkeypatch.setattr(container_module.container, "rule_query_service", FakeService(), raising=False)

        handler = fm.ForwardManager()
        rules = await handler.get_channel_rules()
        assert rules == ["rule-a", "rule-b"]

    @pytest.mark.asyncio
    async def test_get_channel_rules_returns_empty_on_error(self, monkeypatch):
        from handlers.button import forward_management as fm
        from core import container as container_module

        class BoomService:
            async def get_all_rules_with_chats(self):
                raise RuntimeError("db down")

        monkeypatch.setattr(container_module.container, "rule_query_service", BoomService(), raising=False)

        handler = fm.ForwardManager()
        assert await handler.get_channel_rules() == []


class TestSourceUnreachableCooldown:
    """「会话不可访问」要一次说清并停止重试，而不是每条消息失败一次。"""

    def test_cooldown_after_threshold(self):
        from services.worker_service import _SourceUnreachableTracker

        t = _SourceUnreachableTracker(threshold=3, window=600, cooldown=900)
        chat = -1001431595717
        assert t.in_cooldown(chat) is False
        assert t.record_miss(chat)[0] is False
        assert t.record_miss(chat)[0] is False
        entered, misses = t.record_miss(chat)
        assert entered is True and misses == 3
        assert t.in_cooldown(chat) is True, "达到阈值后必须进冷却"

    def test_success_clears_history(self):
        from services.worker_service import _SourceUnreachableTracker

        t = _SourceUnreachableTracker(threshold=2, window=600, cooldown=900)
        chat = 123
        t.record_miss(chat)
        t.record_success(chat)
        entered, misses = t.record_miss(chat)
        assert entered is False and misses == 1, "成功一次就该清账，偶发 miss 不该累计"

    def test_window_expiry_drops_old_misses(self):
        import time as _t

        from services.worker_service import _SourceUnreachableTracker

        t = _SourceUnreachableTracker(threshold=2, window=10, cooldown=900)
        chat = 456
        t.record_miss(chat)
        t._hits[chat] = [_t.time() - 11]  # 把这条挪到窗口外
        entered, misses = t.record_miss(chat)
        assert entered is False and misses == 1

    def test_cooldown_expires(self):
        import time as _t

        from services.worker_service import _SourceUnreachableTracker

        t = _SourceUnreachableTracker(threshold=1, window=600, cooldown=900)
        chat = 789
        t.record_miss(chat)
        assert t.in_cooldown(chat) is True
        t._cooldown_until[chat] = _t.time() - 1
        assert t.in_cooldown(chat) is False
