import os
import sys
import logging

# 锁定入口：禁止直接运行此文件，必须通过 main.py 启动
if __name__ == "__main__":
    print("ERROR: This file cannot be run directly.")
    print("Please start the application through main.py instead.")
    sys.exit(1)

from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.cors import CORSMiddleware
try:
    from prometheus_client import make_asgi_app
    HAS_PROMETHEUS = True
except ImportError:
    HAS_PROMETHEUS = False
    def make_asgi_app(): return None

from web_admin.middlewares.metrics_middleware import MetricsMiddleware
from datetime import datetime, timedelta
import asyncio


# JWT 配置 - 已迁移至 core.config.settings
# 设置日志
logger = logging.getLogger(__name__)

# 导入内部模块
from core.config import settings
from models.models import get_db_health
from web_admin.core.health import resolve_telegram_status
from services.system_service import system_service
from web_admin.routers.auth_router import router as auth_router
from web_admin.routers.rules.rule_crud_router import router as rule_crud_router
from web_admin.routers.rules.rule_content_router import router as rule_content_router
from web_admin.routers.rules.rule_viz_router import router as rule_viz_router
from web_admin.routers.user_router import router as user_router
from web_admin.routers.system.log_router import router as log_router
from web_admin.routers.system.maintain_router import router as maintain_router
from web_admin.routers.system.stats_router import router as system_stats_router
from web_admin.routers.stats_router import router as business_stats_router
from web_admin.routers.websocket_router import router as websocket_router
from web_admin.routers.security_router import router as security_router
from web_admin.routers.simulator_router import router as simulator_router
from core.helpers.realtime_stats import realtime_stats_cache

from web_admin.routers.spa_router import router as spa_router
from web_admin.rss.routes.rss import router as rss_page_router
from web_admin.rss.api.endpoints.feed import router as rss_feed_router
from web_admin.rss.api.endpoints.subscription import router as rss_sub_router

# 安全模块导入 (Phase 1 Security Enhancement)
from web_admin.security.csrf import CSRFMiddleware
from web_admin.middlewares.ip_guard_middleware import IPGuardMiddleware
from web_admin.routers.settings_router import router as settings_router
from web_admin.security.exceptions import PageRedirect
from web_admin.security.exceptions import PageRedirect
from web_admin.middlewares.trace_middleware import TraceMiddleware
from web_admin.middlewares.context_middleware import ContextMiddleware
from web_admin.middlewares.rate_limit_middleware import RateLimitMiddleware
from web_admin.middlewares.maintenance import MaintenanceMiddleware

# 模板和静态文件路径配置
# 模板和静态文件路径配置 (Refactored to web_admin.core.templates)
# BASE_DIR, TEMPLATES_DIR, STATIC_DIR moved to core.templates

# 生命周期管理
@asynccontextmanager
async def lifespan(app: FastAPI):
    # 安装 WebSocket 日志处理器
    try:
        from web_admin.security.log_broadcast_handler import install_websocket_log_handler
        install_websocket_log_handler()
        logger.info("WebSocket 日志推送已启用")
    except Exception as e:
        logger.error(f"无法启动 WebSocket 日志推送: {e}")
        
    logger.info("Web Admin API 已启动")
    # [FIX] 关闭期把异常「吞掉」而不是 raise。
    # contextlib._AsyncGeneratorContextManager.__aexit__ 会 athrow() 把 CancelledError /
    # GeneratorExit 抛进生成器；生成器若原样再抛出，contextlib 认为它「没有停止」，
    # 于是抛 RuntimeError: generator didn't stop after athrow() —— 线上每次重启都刷一条，
    # 而且这条错误会把真正的关闭流程掩埋掉。
    try:
        yield
    except asyncio.CancelledError:
        logger.warning("Web Admin API 生命周期中断 (Cancelled)，按正常关闭处理")
    except GeneratorExit:
        logger.debug("Web Admin API 生命周期收到 GeneratorExit")
    except BaseException as e:
        logger.error(f"Web Admin API 生命周期异常: {str(e)}", exc_info=True)
    finally:
        logger.info("Web Admin API 已关闭")


# 创建 FastAPI 应用
app = FastAPI(
    title="Telegram Forwarder Admin",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url=None
)


def _get_cors_allowed_origins() -> list[str]:
    configured = getattr(settings, "WEB_CORS_ALLOWED_ORIGINS", None) or []
    if isinstance(configured, str):
        configured = [origin.strip() for origin in configured.split(",") if origin.strip()]
    if configured:
        return list(dict.fromkeys(configured))

    port = settings.WEB_PORT
    default_hosts = getattr(settings, "WEB_CORS_DEFAULT_HOSTS", None) or []
    if isinstance(default_hosts, str):
        default_hosts = [host.strip() for host in default_hosts.split(",") if host.strip()]
    origins = [origin for host in default_hosts for origin in (f"http://{host}:{port}", f"https://{host}:{port}")]
    host = settings.WEB_HOST
    if host and host not in {"0.0.0.0", "::", "*"}:
        origins.extend([f"http://{host}:{port}", f"https://{host}:{port}"])
    return list(dict.fromkeys(origins))

# 注册路由
app.include_router(auth_router)
app.include_router(rule_viz_router)
app.include_router(rule_content_router)
app.include_router(rule_crud_router)
app.include_router(user_router)
app.include_router(log_router)
app.include_router(maintain_router)
app.include_router(system_stats_router)
app.include_router(business_stats_router)
app.include_router(websocket_router)
app.include_router(security_router)
app.include_router(simulator_router)
app.include_router(settings_router)
# 注意：SPA 的兜底路由 `/{path:path}` 必须最后注册 —— 见文件末尾处。

# RSS 模块路由 (仅在启用时挂载)
if settings.RSS_ENABLED:
    app.include_router(rss_page_router, prefix="/rss", tags=["RSS Pages"])
    app.include_router(rss_feed_router, prefix="/api/rss/feed", tags=["RSS API"])
    app.include_router(rss_sub_router, prefix="/api/rss/sub", tags=["RSS API"])
    logger.info("✅ RSS Features enabled")

@app.exception_handler(PageRedirect)
async def page_redirect_handler(request: Request, exc: PageRedirect):
    return RedirectResponse(url=exc.url, status_code=302)

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    from core.context import trace_id_var
    trace_id = trace_id_var.get()
    
    # 记录详细错误
    logger.error(f"Uncaught Exception: {str(exc)} [TraceID: {trace_id}]", exc_info=True)
    
    # 根据请求类型返回
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "error": "Internal Server Error",
                "message": str(exc) if settings.DEBUG else "服务器内部错误，请联系管理员",
                "trace_id": trace_id
            }
        )
    
    # 页面请求
    return HTMLResponse(
        content=f"<html><body><h1>500 Internal Server Error</h1><p>Trace ID: {trace_id}</p></body></html>",
        status_code=500
    )

cors_allowed_origins = _get_cors_allowed_origins()

# CORS 配置
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_allowed_origins,
    allow_credentials="*" not in cors_allowed_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Context Middleware (Initialize security context)
app.add_middleware(ContextMiddleware)

# Trace ID 追踪 (最外层，确保捕获所有逻辑)
app.add_middleware(TraceMiddleware)

# Metrics Middleware (Collect metrics)
app.add_middleware(MetricsMiddleware)

# CSRF 防护 (Phase 2)
app.add_middleware(CSRFMiddleware)

# Rate Limiting (Phase 9)
app.add_middleware(RateLimitMiddleware)

# IP 访问控制 (Phase 3)
# 注意：最后添加的中间件最先执行。IP检查应在CSRF和鉴权之前。
app.add_middleware(IPGuardMiddleware)

# 维护模式中间件 (工业级更新系统)
# 必须在所有中间件之后添加，确保最先执行
app.add_middleware(MaintenanceMiddleware)

# Mount React assets
FRONTEND_DIST = os.path.join(os.path.dirname(__file__), "frontend", "dist")
FRONTEND_ASSETS = os.path.join(FRONTEND_DIST, "assets")
if os.path.exists(FRONTEND_ASSETS):
    app.mount("/assets", StaticFiles(directory=FRONTEND_ASSETS), name="assets")

# 模板引擎配置已迁移至 web_admin.core.templates



# 辅助函数
def _issue_token(user_id: int) -> str:
    """生成 JWT 访问令牌 (兼容性)"""

    
    expires_delta = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    expire = datetime.utcnow() + expires_delta
    to_encode = {"sub": str(user_id), "exp": expire, "type": "access"}
    
    import jwt
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


# 鉴权依赖
def _get_allow_registration():
    return system_service.get_allow_registration()

def _set_allow_registration(v: bool):
    system_service.set_allow_registration(v)

# 鉴权依赖
# from web_admin.security.deps import get_current_user, login_required, admin_required

# 健康检查路由
@app.get("/healthz")
async def healthz():
    db = {}
    try:
        db = get_db_health()
    except Exception:
        db = {}

    temp_storage = {}
    try:
        import shutil
        total, used, free = shutil.disk_usage(settings.TEMP_DIR)
        temp_storage = {
            "total_gb": round(total / (1024**3), 2),
            "free_gb": round(free / (1024**3), 2),
            "warning": free < 1024 * 1024 * 500  # Warning if less than 500MB
        }
    except Exception as e:
        temp_storage = {"error": str(e)}

    # 容器真实内存上限 + 建议缓存预算（面板 limits 只是申请值，cgroup 才是真上限）
    try:
        from core.helpers.memory_info import read_memory_info
        memory_info = read_memory_info()
    except Exception as exc:
        logger.warning("读取内存上限失败: %s", exc)
        memory_info = {"error": str(exc)}

    # SQLite 实际生效的档位（证明 .env 的 SQLITE_* 真的生效，而不是「部署了没生效」）
    try:
        from core.helpers.memory_info import read_sqlite_pragmas_async
        sqlite_pragmas = await read_sqlite_pragmas_async()
    except Exception as exc:
        logger.warning("读取 SQLite 档位失败: %s", exc)
        sqlite_pragmas = {"error": str(exc)}

    # Check Telegram Client
    telegram_status = "unknown"
    try:
        from core.container import container
        telegram_status = await resolve_telegram_status(container.bot_client)
    except Exception as e:
        logger.warning(f'已忽略预期内的异常: {e}' if 'e' in locals() else '已忽略静默异常')

    sys_stats = {}
    try:
        sys_stats = await realtime_stats_cache.get_system_stats()
    except Exception:
        sys_stats = {}

    return JSONResponse({
        'status': 'ok', 
        'db_connected': bool((db or {}).get('connected')), 
        'telegram_status': telegram_status,
        'temp_storage': temp_storage,
        'memory': memory_info,
        'sqlite': sqlite_pragmas,
        'system': sys_stats
    })

@app.get("/readyz")
async def readyz():
    """System readiness check for monitoring."""
    try:
        cfg_ready = bool(settings.BOT_TOKEN) and bool(settings.API_ID)
    except Exception:
        cfg_ready = False
        
    db_ok = False
    try:
        db_ok = bool(get_db_health().get('connected'))
    except Exception:
        db_ok = False
        
    st = 'ready' if (cfg_ready and db_ok) else 'not_ready'
    return JSONResponse({'status': st, 'config_ready': cfg_ready, 'db_connected': db_ok})

# Mount Prometheus Metrics
if HAS_PROMETHEUS:
    metrics_app = make_asgi_app()
    app.mount("/metrics", metrics_app)
else:
    logger.warning("Prometheus client not found, skipping /metrics endpoint")

# SPA 兜底必须最后注册。
# `/{path:path}` 会吞掉在它之后注册的所有路由：线上实测 /healthz、/readyz、/metrics、/rss
# 全部返回 index.html（398 字节 text/html）—— 健康检查永远是 200 的「假健康」，
# Prometheus 抓不到任何指标。把它放到所有显式路由和 mount 之后即可。
app.include_router(spa_router)  # Catch-all for SPA (MUST be last)



# Archive view moved to page_router

# Duplicate rule routes removed. Usage delegated to web_admin.routers.rule_router.


# Legacy routes removed.


# 统计路由已迁移至 web_admin/routers/stats_router.py (@router.get("/series"))

# 转发规则详情路由在 web_admin/routers/rule_router.py 中处理


# 导出 app 对象供外部使用
__all__ = ["app", "start_web_server", "stop_web_server"]


# 全局服务器实例引用
_server_instance = None

async def start_web_server(host: str, port: int) -> None:
    """异步启动 Web 服务器"""
    global _server_instance
    import uvicorn
    import logging
    
    # 确保 uvicorn 日志传播到 root logger
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        log = logging.getLogger(logger_name)
        log.handlers = []  # 移除 uvicorn 默认处理器
        log.propagate = True
        
    config = uvicorn.Config(
        app, 
        host=host, 
        port=port, 
        log_config=None,  # 禁用 uvicorn 内部日志配置
        timeout_keep_alive=30, # 保持连接超时
        # [FIX] uvicorn 默认 timeout_graceful_shutdown=0 表示「无限等」，
        # 线上一次 restart 在 stopping 状态卡 70~90 秒就是这么来的。
        # 10 秒足够把 in-flight 请求收尾，超时就强断，别让面板一直停在 stopping。
        timeout_graceful_shutdown=10,
    )
    
    # 手动设置 should_exit 而不是依赖 uvicorn 的信号处理
    # 因为我们在 main.py 中已经有统一的信号处理逻辑
    server = uvicorn.Server(config)
    
    # 覆盖 install_signal_handlers 方法以禁用它
    # 或者如果不传递 install_signal_handlers 参数到 Config (新版 uvicorn 可能略有不同，但通常 Server 不会强制 install 除非 Config 说要)
    # Config 默认 install_signal_handlers=True. 
    # 但是 Config 不直接接受参数来覆盖 Server 的行为，Server.run 会调用 install_signal_handlers
    # 正确的做法是：
    config.install_signal_handlers = False # 禁用 Uvicorn 的信号劫持
    
    _server_instance = server
    logger.info(f"正在启动 Uvicorn Server on {host}:{port}")
    await server.serve()

async def stop_web_server() -> None:
    """手动停止 Web 服务器"""
    if _server_instance:
        logger.info("正在停止 Web Server...")
        _server_instance.should_exit = True
        # 此时 start_web_server 中 await server.serve() 会在不久后返回
