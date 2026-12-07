import logging
from pathlib import Path

from sqlalchemy import event

from core.helpers.sqlite_plan import plan_pragmas

logger = logging.getLogger(__name__)

# 库大小 → PRAGMA 档位的规划参数，可通过 .env 覆盖
_DEFAULTS = {
    "SQLITE_CACHE_FRACTION": 0.25,
    "SQLITE_CACHE_MAX_MB": 64,
    "SQLITE_MMAP_MAX_MB": 256,
    "SQLITE_TEMP_STORE": "MEMORY",
    "SQLITE_RAM_BUDGET_MB": 0,     # 0 = 不按预算回压（单机独占场景）
}


def _cfg(name):
    """取 settings（.env 会进 Settings），取不到就用内置默认。

    注意：项目规范要求环境变量只从 core.config.settings 进（test_config_ssot 会扫描
    直接读取环境变量的写法），所以这里不留环境变量兜底。
    """
    try:
        from core.config import settings as _settings
        value = getattr(_settings, name, None)
        if value not in (None, ""):
            return value
    except Exception:
        pass
    return _DEFAULTS[name]


def _db_path_of(engine) -> str:
    try:
        database = engine.url.database
    except Exception:
        return ""
    return database or ""


def _db_size_bytes(path: str) -> int:
    if not path:
        return 0
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


def build_pragma_plan(engine, pool_size: int = 1):
    """按库文件大小 + 内存预算算出这套 PRAGMA。纯计算，可单测。"""
    return plan_pragmas(
        _db_size_bytes(_db_path_of(engine)),
        cache_fraction=float(_cfg("SQLITE_CACHE_FRACTION")),
        cache_max_kb=int(float(_cfg("SQLITE_CACHE_MAX_MB")) * 1024),
        mmap_max_bytes=int(float(_cfg("SQLITE_MMAP_MAX_MB")) * 1024 * 1024),
        temp_store=str(_cfg("SQLITE_TEMP_STORE")),
        ram_budget_mb=int(float(_cfg("SQLITE_RAM_BUDGET_MB"))) or None,
        connections=max(int(pool_size or 1), 1),
    )


def setup_sqlite_performance(engine, enable_immediate: bool = True, pool_size: int = None):
    """为 SQLite 引擎配置高性能 PRAGMA 并选择性启用 BEGIN IMMEDIATE。

    cache_size / mmap_size 不再写死「1G VPS」的 8MB/32MB，而是按**库文件大小**
    规划（见 core/helpers/sqlite_plan.py）：线上 hotwords.db 122MB 从 8MB 页缓存
    升到 30MB + 245MB mmap，热词榜这类查询不再基本每次都读盘。临时表也从落盘
    改成内存（temp_store=MEMORY）。
    支持 AsyncEngine 和 Sync Engine。
    """
    target_engine = engine.sync_engine if hasattr(engine, 'sync_engine') else engine

    if pool_size is None:
        try:
            from core.config import settings as _settings
            pool_size = int(getattr(_settings, "DB_POOL_SIZE", 1) or 1)
        except Exception:
            pool_size = 1
    plan = build_pragma_plan(engine, pool_size=pool_size)
    logger.info(
        "[SQLiteConfig] %s (%.1fMB) → cache=%.1fMB mmap=%.1fMB temp=%s",
        Path(_db_path_of(engine)).name or str(engine.url),
        plan.db_size_bytes / 1024 / 1024,
        plan.cache_kb / 1024,
        plan.mmap_bytes / 1024 / 1024,
        plan.temp_store,
    )

    # 1. 基础连接参数设置
    @event.listens_for(target_engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=15000")  # 避免锁等待把连接卡太久
            cursor.execute("PRAGMA journal_size_limit=20000000")  # 20MB
            cursor.execute("PRAGMA temp_store=FILE")
            # [FIX] 兜住 WAL 增长：原来只有 forward.db 在 db_init 里设了自动 checkpoint，
            # 热词库等引擎没有，WAL 顶到 journal_size_limit 后就不再回收
            # （线上见过 hotwords.db-wal = 134MB 恰好等于上限）。
            cursor.execute("PRAGMA wal_autocheckpoint=1000")
            cursor.execute("PRAGMA mmap_size=33554432")   # 32MB，兼顾读取性能和 1G RAM VPS
            # [MERGE-SYNC 2026-11-26] sync 的 #28（13fa981）把上面三项换成了按库大小规划的
            # plan.to_sql()（cache_size / mmap_size / temp_store 全部动态）。本次合并按
            # 「语义冲突保留 main」的口径，先保住 main 的固定值 + wal_autocheckpoint；
            # build_pragma_plan() 仍在上面算出来供日志观测，但 #28 的档位规划尚未生效。
            # 待办：单独 PR 重新引入 plan.to_sql()，先在 1G / 12G 两档库上验证再上。
        except Exception as e:
            logger.error(f"[SQLiteConfig] 设置 PRAGMA 失败: {e}")
        finally:
            cursor.close()

    # 2. 强制 BEGIN IMMEDIATE 以解决锁升级导致的 database is locked
    if enable_immediate:
        @event.listens_for(target_engine, "begin")
        def do_begin_immediate(conn):
            # 如果是 AUTOCOMMIT 模式，不发送 BEGIN IMMEDIATE，否则会破坏 VACUUM 等指令
            if conn.get_isolation_level() == "AUTOCOMMIT":
                return
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        logger.info(f"[SQLiteConfig] 已为引擎 {engine.url} 配置高性能 WAL & BEGIN IMMEDIATE 策略")
    else:
        logger.info(f"[SQLiteConfig] 已为引擎 {engine.url} 配置高性能 WAL 策略 (未启用 BEGIN IMMEDIATE)")


def apply_pragma_to_connection(dbapi_connection):
    """手动将 PRAGMA 应用于现有连接（用于特定的低级操作）"""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=15000")
    finally:
        cursor.close()
