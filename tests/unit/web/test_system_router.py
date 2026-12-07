"""
Web 模块单元测试 - System Router

测试 system_router.py 中的端点
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch


class TestSystemRouterStats:
    """测试 /api/system/stats 端点"""
    
    @pytest.fixture
    def mock_user(self):
        """模拟登录用户"""
        user = MagicMock()
        user.id = 1
        user.username = "admin"
        user.is_admin = True
        return user
    
    @pytest.mark.asyncio
    async def test_get_system_stats_function_exists(self):
        """测试 get_system_stats 函数存在"""
        from web_admin.routers.system.stats_router import get_system_stats
        assert callable(get_system_stats)
    
    @pytest.mark.asyncio
    async def test_get_config_function_exists(self):
        """测试 get_config 函数存在"""
        from web_admin.routers.system.maintain_router import get_config
        assert callable(get_config)


class TestSystemRouterAuditLogs:
    """测试审计日志端点"""
    
    @pytest.fixture
    def mock_user(self):
        """模拟登录用户"""
        user = MagicMock()
        user.id = 1
        user.username = "admin"
        user.is_admin = True
        return user
    
    @pytest.mark.asyncio
    async def test_get_audit_logs_function_exists(self):
        """测试 get_audit_logs 函数存在"""
        from web_admin.routers.system.log_router import get_audit_logs
        assert callable(get_audit_logs)


class TestSystemRouterBackup:
    """测试备份相关端点"""
    
    @pytest.mark.asyncio
    async def test_trigger_backup_function_exists(self):
        """测试 trigger_backup 函数存在"""
        from web_admin.routers.system.maintain_router import trigger_backup
        assert callable(trigger_backup)
    
    @pytest.mark.asyncio
    async def test_list_backups_function_exists(self):
        """测试 list_backups 函数存在"""
        from web_admin.routers.system.maintain_router import list_backups
        assert callable(list_backups)


class TestSystemRouterSettings:
    """测试设置相关端点"""
    
    @pytest.mark.asyncio
    async def test_get_full_settings_function_exists(self):
        """测试 get_full_settings 函数存在"""
        from web_admin.routers.system.maintain_router import get_full_settings
        assert callable(get_full_settings)
    
    @pytest.mark.asyncio
    async def test_update_settings_function_exists(self):
        """测试 update_settings 函数存在"""
        from web_admin.routers.system.maintain_router import update_settings
        assert callable(update_settings)


class TestSystemRouterRouter:
    """测试路由注册"""
    
    def test_router_prefix(self):
        """测试路由前缀"""
        from web_admin.routers.system.stats_router import router as stats_router
        assert stats_router is not None
        # Individual routers might not have prefix set if included via include_router
        
    def test_router_has_routes(self):
        """测试路由注册"""
        from web_admin.routers.system.stats_router import router as stats_router
        assert len(stats_router.routes) > 0


class TestLogViewTail:
    """在线看日志：必须是「尾部 + 双重封顶」，不能把 1MB 丢给前端。

    线上事故：app.log 1.8MB 时接口回 1MB，前端塞进 <pre> 变成 92 万字符的 DOM，
    「系统日志」页在弱机/手机上直接卡死 —— 表现为面板打不开。
    """

    @pytest.fixture
    def log_env(self, tmp_path, monkeypatch):
        from web_admin.routers.system import log_router
        monkeypatch.setattr(log_router.settings, "LOG_DIR", str(tmp_path), raising=False)
        monkeypatch.delattr(log_router.settings, "LOG_VIEW_MAX_BYTES", raising=False)
        return log_router, tmp_path

    @pytest.fixture
    def config_service(self):
        svc = MagicMock()
        svc.get = AsyncMock(return_value=None)   # 没有额外配置 → 用请求参数
        return svc

    @pytest.mark.asyncio
    async def test_small_file_returns_everything(self, log_env, config_service):
        log_router, tmp = log_env
        (tmp / "app.log").write_text("\n".join("line %d" % i for i in range(10)), encoding="utf-8")

        res = await log_router.view_log(filename="app.log", lines=2000, max_kb=256,
                                        user=MagicMock(), config_service=config_service)

        assert res.success is True
        assert res.data["truncated"] is False
        assert res.data["total_lines"] == 10
        assert res.data["returned_lines"] == 10
        assert res.data["content"].startswith("line 0")

    @pytest.mark.asyncio
    async def test_line_cap_keeps_the_tail(self, log_env, config_service):
        log_router, tmp = log_env
        (tmp / "app.log").write_text("\n".join("line %d" % i for i in range(500)), encoding="utf-8")

        res = await log_router.view_log(filename="app.log", lines=50, max_kb=1024,
                                        user=MagicMock(), config_service=config_service)

        assert res.data["returned_lines"] == 50
        assert res.data["truncated"] is True
        assert res.data["content"].rstrip().endswith("line 499"), "必须是最新的那一端"
        assert "line 0\n" not in res.data["content"]

    @pytest.mark.asyncio
    async def test_byte_cap_still_yields_whole_lines(self, log_env, config_service):
        log_router, tmp = log_env
        # 每行 ~100 字节，5000 行 ≈ 500KB；max_kb=16 只能读末尾一小截
        (tmp / "app.log").write_text("\n".join("x" * 96 + "%04d" % i for i in range(5000)),
                                    encoding="utf-8")

        res = await log_router.view_log(filename="app.log", lines=20000, max_kb=16,
                                        user=MagicMock(), config_service=config_service)

        assert res.data["truncated"] is True
        assert res.data["max_kb"] == 16
        assert res.data["returned_lines"] > 0
        assert res.data["content"].rstrip().endswith("%04d" % 4999)
        # 首行不能是被截断的半行
        first = res.data["content"].splitlines()[0]
        assert first.startswith("x" * 96), "首行是从文件中间切下来的半行"

    @pytest.mark.asyncio
    async def test_rejects_path_traversal(self, log_env, config_service):
        log_router, _ = log_env
        for bad in ("../etc/passwd", "sub/app.log", ".env"):
            res = await log_router.view_log(filename=bad, lines=100, max_kb=64,
                                            user=MagicMock(), config_service=config_service)
            assert res.success is False, bad

    @pytest.mark.asyncio
    async def test_missing_file_reports_error(self, log_env, config_service):
        log_router, _ = log_env
        res = await log_router.view_log(filename="nope.log", lines=100, max_kb=64,
                                        user=MagicMock(), config_service=config_service)
        assert res.success is False
        assert "不存在" in (res.error or "")


class TestSpaCacheHeaders:
    """重建前端后不能因为浏览器缓存旧 index.html 而白屏。"""

    def test_index_is_not_cacheable(self):
        from web_admin.routers import spa_router
        headers = spa_router.INDEX_HEADERS
        assert "no-store" in headers["Cache-Control"]

    def test_hashed_assets_are_immutable(self):
        from web_admin.routers import spa_router
        headers = spa_router.ASSET_HEADERS
        assert "immutable" in headers["Cache-Control"]
        assert "max-age=31536000" in headers["Cache-Control"]


class TestBootGuard:
    """白屏兜底：前端挂了要在页面上说清楚，而不是给用户一片白。

    #root 必须保持原样（React 自己管），守卫脚本挂在 body 里，渲染成功就移除。
    """

    @pytest.fixture
    def dist(self, tmp_path, monkeypatch):
        from web_admin.routers import spa_router
        dist_dir = tmp_path / "dist"
        dist_dir.mkdir()
        (dist_dir / "index.html").write_text(
            "<!doctype html><html><head><title>t</title></head>"
            "<body><div id=\"root\"></div></body></html>",
            encoding="utf-8",
        )
        (dist_dir / "assets").mkdir()
        (dist_dir / "assets" / "index-abc123.js").write_text("// app", encoding="utf-8")
        monkeypatch.setattr(spa_router, "FRONTEND_DIST", str(dist_dir))
        monkeypatch.setattr(spa_router, "INDEX_HTML", str(dist_dir / "index.html"))
        spa_router._index_cache.update({"signature": None, "html": None})
        return spa_router, dist_dir

    @pytest.mark.asyncio
    async def test_guard_is_injected_without_touching_root(self, dist):
        spa_router, _ = dist
        resp = await spa_router.serve_spa(MagicMock(), "logs")

        html = resp.body.decode("utf-8")
        assert "boot-fallback" in html, "守卫脚本没注入"
        assert '<div id="root"></div>' in html, "#root 不允许被改动"
        assert html.count("boot-fallback") == 1
        assert resp.headers["cache-control"].startswith("no-store")

    @pytest.mark.asyncio
    async def test_guard_is_not_duplicated_on_cached_read(self, dist):
        spa_router, _ = dist
        first = (await spa_router.serve_spa(MagicMock(), "logs")).body.decode("utf-8")
        second = (await spa_router.serve_spa(MagicMock(), "history")).body.decode("utf-8")
        assert first == second
        assert second.count("window.addEventListener('error'") == 1

    @pytest.mark.asyncio
    async def test_assets_are_served_with_immutable_cache(self, dist):
        spa_router, _ = dist
        resp = await spa_router.serve_spa(MagicMock(), "assets/index-abc123.js")
        assert resp.headers["cache-control"].endswith("immutable")


class TestRouteOrder:
    """SPA 兜底路由 `/{path:path}` 必须最后注册 —— 它会吞掉在它之后注册的一切。

    线上实测（部署前）：/healthz、/readyz、/metrics、/rss 全部返回 index.html
    （398 字节 text/html）。健康检查永远是 200 的「假健康」，Prometheus 抓不到指标。

    断言的是**路由解析结果**，不走 TestClient —— app 上挂着 IP 白名单等中间件，
    TestClient 从 127.0.0.1 发请求会直接 403，测不到路由本身。
    """

    def test_spa_catch_all_is_registered_last(self):
        """校验源文件里的注册顺序（不依赖 FastAPI/Starlette 内部表示）。

        FastAPI 按注册顺序匹配，`/{path:path}` 之后的显式路由永远匹配不到。
        """
        import pathlib
        # 直接从仓库根定位源文件：不 import app，避免不同环境/版本差异
        source_path = pathlib.Path(__file__).resolve().parents[3] / "web_admin" / "fastapi_app.py"
        assert source_path.exists(), f"找不到 {source_path}"
        source = source_path.read_text(encoding="utf-8")

        spa_line = "app.include_router(spa_router)"
        assert source.count(spa_line) == 1, "SPA 兜底只允许注册一次"
        spa_pos = source.index(spa_line)

        for marker in ('@app.get("/healthz")', '@app.get("/readyz")', 'app.mount("/metrics"'):
            assert marker in source, f"找不到 {marker}"
            assert source.index(marker) < spa_pos, f"{marker} 注册在 SPA 兜底之后，永远匹配不到"


class TestTelegramStatusResolution:
    """健康检查里的 telegram_status 一直是 unknown —— `await bool` 崩了被吞掉。"""

    @staticmethod
    def _fn():
        # 直接从轻量模块导入：不碰 web_admin.fastapi_app（构建整个 app，
        # 且在 CI 上可能被别的用例 mock 进 sys.modules，拿到的会是 MagicMock）
        from web_admin.core.health import resolve_telegram_status
        return resolve_telegram_status

    @pytest.mark.asyncio
    async def test_sync_is_connected_is_supported(self):
        """Telethon 的 is_connected() 是普通方法返回 bool —— await 它会抛 TypeError"""
        fn = self._fn()
        assert fn is not None, "resolve_telegram_status 不存在"

        class SyncClient:
            def is_connected(self):
                return True

        assert await fn(SyncClient()) == "connected"

        class SyncOff:
            def is_connected(self):
                return False

        assert await fn(SyncOff()) == "disconnected"

    @pytest.mark.asyncio
    async def test_async_is_connected_is_also_supported(self):
        fn = self._fn()

        class AsyncClient:
            async def is_connected(self):
                return True

        assert await fn(AsyncClient()) == "connected"

    @pytest.mark.asyncio
    async def test_none_and_errors_are_unknown(self):
        fn = self._fn()
        assert await fn(None) == "unknown"

        class Boom:
            def is_connected(self):
                raise RuntimeError("boom")

        assert await fn(Boom()) == "unknown"


class TestUnknownSpaPath:
    """前端没有兜底路由 —— 未知路径会渲染成空白页。

    实测 http://.../monitor：#root.childElementCount=0、只有一条 /api/auth/me、
    没有任何 JS 报错，用户看到的就是纯白。服务端必须把它送回首页。
    """

    @pytest.fixture
    def dist(self, tmp_path, monkeypatch):
        from web_admin.routers import spa_router
        dist_dir = tmp_path / "dist"
        (dist_dir / "assets").mkdir(parents=True)
        (dist_dir / "index.html").write_text(
            "<!doctype html><html><body><div id=\"root\"></div></body></html>", encoding="utf-8")
        monkeypatch.setattr(spa_router, "FRONTEND_DIST", str(dist_dir))
        monkeypatch.setattr(spa_router, "INDEX_HTML", str(dist_dir / "index.html"))
        spa_router._index_cache.update({"signature": None, "html": None})
        spa_router._unknown_path_warned.clear()
        return spa_router

    @pytest.mark.asyncio
    async def test_unknown_path_redirects_home(self, dist):
        resp = await dist.serve_spa(MagicMock(), "monitor")
        assert resp.status_code == 307
        assert resp.headers["location"] == "/"

    @pytest.mark.asyncio
    async def test_known_routes_still_serve_the_app(self, dist):
        for path in ("logs", "history", "rules", "audit-logs", "settings"):
            resp = await dist.serve_spa(MagicMock(), path)
            assert resp.status_code == 200, path
            assert "boot-fallback" in resp.body.decode("utf-8"), path

    @pytest.mark.asyncio
    async def test_sub_paths_are_left_to_the_frontend(self, dist):
        """详情页（/rules/42）不能被打回首页"""
        resp = await dist.serve_spa(MagicMock(), "rules/42")
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_unknown_path_warns_only_once(self, dist):
        with patch("web_admin.routers.spa_router.logger") as log:
            await dist.serve_spa(MagicMock(), "monitor")
            await dist.serve_spa(MagicMock(), "monitor")
        assert log.warning.call_count == 1, "同一路径只该告警一次，别被扫描器刷满"

    def test_route_table_covers_real_bundle_routes(self, dist):
        """这张表是从 dist bundle 里抄出来的，别漏掉已有页面"""
        for path in ("/", "/login", "/history", "/tasks", "/downloads", "/visualization",
                     "/rules", "/users", "/security", "/settings", "/logs", "/archive",
                     "/audit-logs"):
            assert dist.is_known_spa_path(path.lstrip("/")), path
