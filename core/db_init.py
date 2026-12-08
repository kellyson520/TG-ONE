import logging
from .database import Database
from models.models import Base
# 必须导入所有定义了模型的模块，否则 create_all 找不到表

logger = logging.getLogger(__name__)

async def init_db_tables(db_url: str) -> None:
    """
    异步创建所有数据库表
    """
    logger.info("Initializing database tables...")
    
    # [Pre-flight] 执行数据库健康检查与修复
    try:
        from repositories.health_check import check_and_fix_dbs_at_startup
        check_and_fix_dbs_at_startup()
    except Exception as e:
        logger.warning(f"Database health check skipped or failed: {e}")
    
    # [Fix] 优先执行数据库迁移 (Schema Migration)
    # 确保在 create_all 之前现有表结构已有新字段
    try:
        from models.models import migrate_db
        from sqlalchemy import create_engine
        
        # 构造同步 URL 用于迁移
        sync_db_url = db_url.replace('+aiosqlite', '').replace('+asyncpg', '')
        if 'sqlite' in sync_db_url:
            # 确保使用绝对路径，避免由于 CWD 不同导致操作不同数据库文件
            from pathlib import Path
            from core.config import settings
            db_path = settings.DB_DIR / "forward.db"
            sync_db_url = f"sqlite:///{db_path.as_posix()}"
            logger.info(f"[Fix] 使用绝对路径同步引擎: {sync_db_url}")
            
        logger.info(f"Running schema migration with sync engine: {sync_db_url}")
        sync_engine = create_engine(sync_db_url)
        migrate_db(sync_engine)
        sync_engine.dispose()
        logger.info("Schema migration completed.")
    except Exception as e:
        logger.error(f"Schema migration failed: {e}")
        # 迁移失败不应完全阻断启动，尝试继续创建表

    # 异步创建表 (使用 async engine)
    try:
        db = Database(db_url)
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, checkfirst=True)
        await db.close()
        logger.info("Database tables verified/created successfully.")
    except Exception as e:
        logger.error(f"Async table creation failed: {e}")
        raise e  # 创建表失败是致命的

    # [WAL] SQLite 性能优化 PRAGMA（WAL 模式 + 调优参数）
    # [FIX] 之前直接把 db_url 丢给 create_async_engine：当 db_url 是 sqlite:///xxx
    # （同步 pysqlite 驱动）时会抛
    #   The asyncio extension requires an async driver to be used.
    #   The loaded 'pysqlite' is not async.
    # 结果整段 PRAGMA 从来没生效过 —— WAL 没开、busy_timeout 还是默认 5s，
    # 线上表现为 journal 顶到 journal_size_limit、偶发 database is locked。
    # 另外 PRAGMA journal_mode 不能在事务里执行（SQLite 会静默忽略），
    # 所以这里用 AUTOCOMMIT 连接，并把最终生效的 journal_mode 读回来记日志。
    if 'sqlite' in db_url:
        try:
            from sqlalchemy.engine import make_url
            from sqlalchemy.ext.asyncio import create_async_engine
            from sqlalchemy import text

            url = make_url(db_url)
            if url.drivername == "sqlite":            # sqlite:/// → sqlite+aiosqlite:///
                url = url.set(drivername="sqlite+aiosqlite")
            elif url.drivername == "sqlite+pysqlite":  # 显式写了同步驱动
                url = url.set(drivername="sqlite+aiosqlite")

            pragma_engine = create_async_engine(
                url.render_as_string(hide_password=False), echo=False
            )
            try:
                async with pragma_engine.connect() as conn:
                    await conn.execution_options(isolation_level="AUTOCOMMIT")
                    for stmt in (
                        "PRAGMA journal_mode = WAL",         # 读写并发不互锁（持久化在库头，只需设一次）
                        "PRAGMA synchronous = NORMAL",       # FULL→NORMAL，性能提升 3~5x
                        "PRAGMA cache_size = -64000",        # 64MB 共享页缓存
                        "PRAGMA busy_timeout = 10000",       # 10s 超时而非立即报错
                        "PRAGMA wal_autocheckpoint = 1000",  # 每 1000 页自动 checkpoint
                    ):
                        await conn.execute(text(stmt))
                    mode = (await conn.execute(text("PRAGMA journal_mode"))).scalar()
                    timeout = (await conn.execute(text("PRAGMA busy_timeout"))).scalar()
            finally:
                await pragma_engine.dispose()

            if str(mode).lower() == "wal":
                logger.info(f"[WAL] SQLite PRAGMA 已生效: journal_mode={mode}, busy_timeout={timeout}ms, cache=64MB")
            else:
                # 常见原因：库文件在只读挂载、或同一库被别的连接以非 WAL 打开
                logger.warning(f"[WAL] PRAGMA 执行了但 journal_mode={mode}（期望 wal），WAL 未生效")
        except Exception as e:
            logger.warning(f"[WAL] SQLite PRAGMA 配置失败（非致命）: {e}")


async def init_hotword_db() -> None:
    """初始化热词独占数据库 hotwords.db"""
    logger.info("Initializing hotword database tables...")
    from core.db_factory import DbFactory
    from models.hotword import Base as HotwordBase
    from core.config import settings

    settings.HOT_DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    engine = DbFactory.get_hotword_async_engine()
    from sqlalchemy import text
    try:
        # [FIX] 拆成短事务。原来建表 / 建索引 / 去重重建全挤在一个 engine.begin() 里：
        # 每次开机都要把 60 万行 hot_period_stats 全表 GROUP BY 后 DELETE+INSERT，
        # 这期间一直持着写锁 → 启动期 "database is locked"、WAL 顶到 journal_size_limit
        # (128MB)、甚至 "database or disk is full"，前置耗时以分钟计。
        async with engine.begin() as conn:
            await conn.run_sync(HotwordBase.metadata.create_all, checkfirst=True)

        async with engine.connect() as conn:
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS idx_hotword_date_word ON hot_period_stats(date_key, word)"
            ))
            await conn.commit()

        # 唯一索引存在 = 表里不可能有重复行 → 整段去重重建可以跳过（查 sqlite_master，O(1)）
        async with engine.connect() as conn:
            has_unique = (await conn.execute(text(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='uq_hot_period_word'"
            ))).first() is not None

        if has_unique:
            logger.info("[HotwordDB] uq_hot_period_word 已存在，跳过热词表去重重建")
            return

        logger.warning("[HotwordDB] 唯一索引缺失，执行一次性去重重建（本次启动会持写锁）")
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE IF EXISTS hot_period_stats_dedup"))
            await conn.execute(text("""
                CREATE TEMP TABLE hot_period_stats_dedup AS
                SELECT
                    MIN(id) AS id,
                    channel,
                    word,
                    period,
                    date_key,
                    SUM(score) AS score,
                    SUM(user_count) AS user_count
                FROM hot_period_stats
                GROUP BY channel, word, period, date_key
            """))
            await conn.execute(text("DELETE FROM hot_period_stats"))
            await conn.execute(text("""
                INSERT INTO hot_period_stats(id, channel, word, period, date_key, score, user_count)
                SELECT id, channel, word, period, date_key, score, user_count
                FROM hot_period_stats_dedup
            """))
            await conn.execute(text("DROP TABLE IF EXISTS hot_period_stats_dedup"))
            await conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_hot_period_word "
                "ON hot_period_stats(channel, word, period, date_key)"
            ))

        logger.info("Hotword database tables and indexes verified/created successfully.")
    except Exception as e:
        logger.error(f"Hotword database initialization failed: {e}")
        raise e

if __name__ == "__main__":
    import asyncio
    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    # 从配置读取 URL
    # 从配置读取 URL
    from core.config import settings
    # db_url = "sqlite+aiosqlite:///db/forward.db"
    db_url = settings.DATABASE_URL if settings.DATABASE_URL else "sqlite+aiosqlite:///db/forward.db"
    asyncio.run(init_db_tables(db_url))
