"""Web 面板后端口径回归测试。

背景（2026-12-05 面板巡检，用户反馈「一堆 bug」）：
1. 顶栏 CPU/内存显示 **NaN%** —— /api/system/resources 实际生效的实现（maintain_router）
   只返回 `cpu` / `memory`，而前端读 `cpu_percent` / `memory_percent` → Math.round(undefined)。
2. 仪表盘「数据库大小」永远 **0.0 MB** —— 前端读 `system.db_size_mb`，后端从来不提供。
3. 用户管理「近期活动」永远 **从未登录** —— `users.last_login` 全仓没有写入点。
4. 系统日志页 <Select.Item value=""> 直接抛异常，React 无 error boundary → 整个 SPA 变白屏
   （前端 bundle 已打补丁，见 web_admin/frontend/dist/PATCHES.md；这里只锁后端契约）。
"""
import pytest

from web_admin.routers.system import maintain_router, stats_router


@pytest.mark.asyncio
async def test_resources_exposes_both_key_styles():
    """/system/resources 同一个 path 注册了两次，实际生效的是 maintain_router 那份。

    前端读 cpu_percent / memory_percent，所以这里必须两套键都给，
    否则顶栏就是 Math.round(undefined) → NaN%。
    """
    resp = await maintain_router.get_system_resources(user=object())
    data = resp.data
    for key in ("cpu", "memory", "cpu_percent", "memory_percent"):
        assert key in data, f"缺少 {key}，前端会渲染 NaN"
        assert isinstance(data[key], (int, float))
    assert 0 <= data["cpu_percent"] <= 100


@pytest.mark.asyncio
async def test_system_stats_includes_db_size(monkeypatch):
    """仪表盘「数据库大小」读 system.db_size_mb —— 必须由后端提供真实值。"""
    async def fake_overview():
        return {"overview": {"total_rules": 2, "active_rules": 2, "today_total": 10, "hourly": []},
                "dedup_stats": {"cached_signatures": 5}}

    async def fake_perf():
        return {"system_resources": {"cpu_percent": 12.0, "memory_percent": 34.0,
                                     "status": "healthy"},
                "queue_status": {"active_queues": 1, "avg_delay": "0s", "error_rate": "0%"}}

    async def fake_detailed(days=1):
        return {"type_distribution": []}

    async def fake_search(query="", limit=10):
        return {"records": []}

    async def fake_storage():
        return {"db_mb": 53.5, "data_mb": 218.0}

    from services.analytics_service import analytics_service

    monkeypatch.setattr(analytics_service, "get_analytics_overview", fake_overview)
    monkeypatch.setattr(analytics_service, "get_performance_metrics", fake_perf)
    monkeypatch.setattr(analytics_service, "get_detailed_stats", fake_detailed)
    monkeypatch.setattr(analytics_service, "search_records", fake_search)

    import services.storage_stats as storage_stats

    monkeypatch.setattr(storage_stats, "get_storage_snapshot", fake_storage)

    resp = await stats_router.get_system_stats(user=object())
    assert resp.success is True
    system = resp.data["system"]
    assert system["db_size_mb"] == 53.5
    assert system["data_size_mb"] == 218.0
    assert resp.data["rules"]["enabled_rate"] == 100.0


@pytest.mark.asyncio
async def test_login_updates_last_login(monkeypatch):
    """登录成功必须写 users.last_login，否则面板永远显示「从未登录」。"""
    from web_admin.routers import auth_router

    calls = {}

    class FakeRepo:
        async def update_user(self, user_id, **kwargs):
            calls["user_id"] = user_id
            calls["kwargs"] = kwargs
            return None

    class FakeContainer:
        user_repo = FakeRepo()

    class FakeUser:
        id = 1
        username = "kellyson"

    async def fake_create_session(user_id, ip, ua):
        return "access", "refresh"

    async def fake_log_event(**kwargs):
        return None

    monkeypatch.setattr(auth_router, "container", FakeContainer())
    monkeypatch.setattr(auth_router.authentication_service, "create_session", fake_create_session)
    monkeypatch.setattr(auth_router.audit_service, "log_event", fake_log_event)

    class FakeRequest:
        class client:
            host = "127.0.0.1"
        headers = {"user-agent": "pytest"}

    class FakeResponse:
        def set_cookie(self, **kwargs):
            pass

    result = await auth_router._create_login_response(FakeUser(), FakeRequest(), FakeResponse())

    assert result["success"] is True
    assert calls["user_id"] == 1
    assert "last_login" in calls["kwargs"] and calls["kwargs"]["last_login"]


@pytest.mark.asyncio
async def test_user_list_includes_last_login(monkeypatch):
    """用户管理表格的「近期活动」列读 last_login —— 列表接口不能漏字段。"""
    from datetime import datetime

    from web_admin.routers import user_router

    class DTO:
        id = 1
        username = "kellyson"
        is_admin = True
        is_active = True
        created_at = datetime(2026, 2, 2, 12, 3, 37)
        last_login = datetime(2026, 12, 5, 2, 2, 27)

    class Repo:
        async def get_all_users(self):
            return [DTO()]

    class FakeContainer:
        user_repo = Repo()

    async def fake_login_counts():
        return {1: 7}

    monkeypatch.setattr(user_router, "container", FakeContainer())
    monkeypatch.setattr(user_router, "_login_counts", fake_login_counts)

    resp = await user_router.list_users(user=object())
    assert resp.success is True
    row = resp.data[0]
    assert row["last_login"] == "2026-12-05T02:02:27", f"实际: {row}"
    # 前端模板「登录 {login_count} 次」，缺这个键就只剩「登录  次」
    assert row["login_count"] == 7
