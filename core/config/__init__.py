from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from functools import lru_cache
from typing import Optional, List, Any, Union
from pathlib import Path

import logging
import secrets
import os

# 设置日志
logger = logging.getLogger(__name__)

# 从文件加载RSS密钥的辅助函数
def _load_rss_secret_key() -> Optional[str]:
    """从文件加载RSS密钥"""
    rss_key = None
    try:
        # 定位到项目根目录下的 data/rss/secret.key
        base_dir = Path(__file__).resolve().parent.parent.parent
        key_file = base_dir / "data" / "rss" / "secret.key"
        
        if key_file.exists():
            # 读取文件内容并去除空白字符
            content = key_file.read_text(encoding='utf-8').strip()
            if content:
                rss_key = content
    except Exception as e:
        # 即使读取失败也不要让程序崩溃，记录警告即可
        logger.warning(f"尝试读取 RSS 密钥文件失败: {e}")
    return rss_key

class Settings(BaseSettings):
    """应用配置类，使用Pydantic v2实现类型安全的配置管理"""
    
    # === 基础配置 ===
    APP_ENV: str = Field(
        default="development",
        description="应用环境: development, testing, production"
    )
    DEBUG: bool = Field(
        default=False,
        description="是否启用调试模式"
    )
    
    # === 项目路径配置 ===
    BASE_DIR: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent,
        description="项目根目录"
    )
    DATA_ROOT: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent / "data",
        description="数据存储根目录"
    )
    DOWNLOAD_DIR: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent / "data" / "downloads",
        description="下载文件存储目录"
    )
    SESSION_DIR: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent / "data" / "sessions",
        description="会话文件存储目录"
    )
    TEMP_DIR: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent / "data" / "temp",
        description="临时文件存储目录"
    )
    HOT_DIR: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent / "data" / "hot",
        description="热词分析数据存储目录"
    )
    HOT_DB_PATH: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent / "data" / "db" / "hotwords.db",
        description="热词数据库文件路径"
    )
    LOG_DIR: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent / "data" / "logs",
        description="日志文件存储目录"
    )
    DB_DIR: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent / "data" / "db",
        description="数据库文件存储目录"
    )
    BACKUP_DIR: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent / "data" / "backups",
        description="数据库备份存储目录"
    )
    
    # === 日志配置 ===
    LOG_LEVEL: str = Field(
        default="INFO",
        description="日志级别: DEBUG, INFO, WARNING, ERROR, CRITICAL"
    )
    LOG_FORMAT: str = Field(default="text")
    LOG_INCLUDE_TRACEBACK: bool = Field(default=False)
    LOG_COLOR: bool = Field(default=True)
    LOG_MAX_BYTES: int = Field(default=10 * 1024 * 1024)
    LOG_BACKUP_COUNT: int = Field(default=5)
    LOG_BUFFER_SIZE: int = Field(
        default=50,
        description="日志内存缓冲区大小 (条数)"
    )
    LOG_FLUSH_INTERVAL: float = Field(
        default=3.0,
        description="日志强制刷新到磁盘的时间间隔 (秒)"
    )
    LOG_KEY_ONLY: bool = Field(default=True)
    
    LOG_MUTE_LOGGERS: Union[List[str], str] = Field(default=[])
    LOG_MUTE_CATEGORIES: Union[List[str], str] = Field(default=[])
    LOG_DROP_PATTERNS: str = Field(default="")
    LOG_ALLOW_PATTERNS: str = Field(default="")
    LOG_GLOBAL_DROP_PATTERNS: str = Field(default="")
    LOG_LEVEL_OVERRIDES: str = Field(default="")

    DRY_RUN_LOG_LEVEL: str = Field(
        default="INFO",
        description="模拟运行模式的日志级别"
    )
    TELETHON_LOG_LEVEL: str = Field(
        default="WARNING",
        description="Telethon 库的日志级别"
    )
    
    # === 数据库配置 ===
    DATABASE_URL: str = Field(
        default_factory=lambda: f"sqlite+aiosqlite:///{(Path(__file__).resolve().parent.parent.parent / 'data' / 'db' / 'forward.db').as_posix()}",
        description="数据库连接URL"
    )
    DB_POOL_SIZE: int = Field(
        default=5,
        description="数据库连接池大小"
    )
    DB_MAX_OVERFLOW: int = Field(
        default=5,
        description="数据库连接池最大溢出连接数"
    )
    DB_ECHO: bool = Field(
        default=False,
        description="是否打印SQL语句"
    )
    DB_POOL_TIMEOUT: int = Field(default=30)
    DB_POOL_RECYCLE: int = Field(default=3600)
    DB_POOL_PRE_PING: bool = Field(default=True)
    DATABASE_URL_SQLITE: Optional[str] = Field(default=None)
    DB_PATH: str = Field(
        default_factory=lambda: str(Path(__file__).resolve().parent.parent.parent / "data" / "db" / "forward.db"),
        description="SQLite 数据库文件路径"
    )
    HOT_DATABASE_URL: str = Field(
        default_factory=lambda: f"sqlite+aiosqlite:///{(Path(__file__).resolve().parent.parent.parent / 'data' / 'db' / 'hotwords.db').as_posix()}",
        description="热词数据库连接URL"
    )
    # === SQLite 内存档位（按库文件大小自动规划，见 core/helpers/sqlite_plan.py）===
    SQLITE_CACHE_FRACTION: float = Field(
        default=0.25,
        description="SQLite 页缓存占库文件大小的比例（夹在 8MB~CACHE_MAX 之间）"
    )
    SQLITE_CACHE_MAX_MB: int = Field(
        default=64,
        description="单个连接页缓存上限（MB）"
    )
    SQLITE_MMAP_MAX_MB: int = Field(
        default=256,
        description="单个连接 mmap 上限（MB），mmap 页在进程内共享，成本低于同尺寸页缓存"
    )
    SQLITE_TEMP_STORE: str = Field(
        default="MEMORY",
        description="临时表落点：MEMORY / FILE"
    )
    PANEL_STATS_CACHE_TTL: float = Field(
        default=5.0,
        description="面板聚合接口（/api/system/stats 等）结果的缓存秒数，用内存换 CPU"
    )
    SQLITE_RAM_BUDGET_MB: int = Field(
        default=0,
        description="SQLite 总内存预算（MB，0 = 不按预算回压）；设了之后按 池大小 均分页缓存"
    )

    # === Web Admin Defaults ===
    WEB_ADMIN_USERNAME: Optional[str] = Field(default=None)
    WEB_ADMIN_PASSWORD: Optional[str] = Field(default=None)
    COOKIE_SECURE: bool = Field(default=False)
    ALLOW_REGISTRATION: bool = Field(
        default=False, 
        description="是否允许 Web 用户注册"
    )
    
    # === 媒体处理配置 ===
    MAX_MEDIA_SIZE: float = Field(
        default=2000.0, 
        description="允许下载的最大媒体文件大小 (MB)"
    )
    
    # === 聊天信息更新配置 ===
    CHAT_UPDATE_TIME: str = Field(
        default="03:00", 
        description="每天定时更新聊天信息的时间"
    )
    CHAT_UPDATE_LIMIT: int = Field(
        default=50, 
        description="单次更新的最大聊天数量"
    )
    CHAT_UPDATE_BATCH_SIZE: int = Field(
        default=10,
        description="聊天信息更新批量处理大小"
    )
    CHAT_UPDATE_SLEEP_BASE: float = Field(
        default=2.0, 
        description="更新每个聊天后的基础休眠时间"
    )
    CHAT_UPDATE_SLEEP_JITTER: float = Field(
        default=0.5, 
        description="体眠时间抖动系数"
    )

    # === 持久化缓存 ===
    REDIS_URL: Optional[str] = Field(
        default=None, 
        description="Redis 连接 URL (例如 redis://localhost:6379/0)"
    )
    PERSIST_CACHE_SQLITE: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent / "data" / "db" / "cache.db",
        description="SQLite 持久化缓存文件路径"
    )

    # === API 优化与流量控制 ===
    API_LOG_LEVEL: str = Field(default="WARNING")
    ENABLE_API_DEBUG: bool = Field(default=False)
    
    ENABLE_KEYWORD_SEARCH_API: bool = Field(default=True)
    ENABLE_MEDIA_INFO_OPTIMIZATION: bool = Field(default=True)
    ENABLE_BATCH_FORWARD_API: bool = Field(
        default=True,
        validation_alias=AliasChoices("ENABLE_BATCH_FORWARD_API", "FORWARD_ENABLE_BATCH_API"),
        description=(
            "转发批量 API 开关。规范键 ENABLE_BATCH_FORWARD_API；"
            "兼容历史键 FORWARD_ENABLE_BATCH_API（线上 .env 曾用此键，早期被 extra='ignore' 静默丢弃）"
        ),
    )

    ENTITY_CACHE_WARM_LIMIT: int = Field(
        default=500,
        description=(
            "启动时预热实体缓存的会话条数（0=关闭）。Telethon 解析纯数字 chat_id 需要 access_hash，"
            "重启后缓存为空时，源自 bot/用户私聊的任务会撞 ValueError: Could not find the input entity"
        ),
    )
    SEND_CHANNEL_MODE: str = Field(
        default="user_only",
        validation_alias=AliasChoices("SEND_CHANNEL_MODE", "FORWARD_CHANNEL_MODE"),
        description=(
            "发送通道模式：user_only（默认，单通道，与历史行为一致）| split（多通道按权重分流）"
            "| bot_only（只用 bot 发，排障用）。多通道只影响「用哪个客户端发」，不改去重/记账语义"
        ),
    )
    SEND_CHANNEL_SPLIT_WEIGHTS: str = Field(
        default="2:3",
        description="split 模式下 user:bot 的权重（如 '2:3'）。bot=0 等价于 user_only",
    )
    SEND_CHANNEL_BOT_SOURCES: str = Field(
        default="",
        description=(
            "允许 bot 通道负责的源 chat_id 逗号白名单；空 = bot 一条也不发。"
            "bot 只能转发它看得见的源（频道需管理员、群需成员），这是首放量的安全闸"
        ),
    )
    SEND_CHANNEL_FAILOVER: bool = Field(
        default=False,
        description=(
            "通道主备切换：仅在「请求未发出」的 FloodWait/403 上切一次（切前先落 send_channel），"
            "超时/瞬态错误不切 —— 否则就是重复消息工厂"
        ),
    )
    SEND_CHANNEL_BOT_DISABLE_ON_ERROR: bool = Field(
        default=True,
        description="bot 通道 preflight（能读源、能写目标）失败时不注册该通道，避免 100% 失败",
    )

    ENTITY_RECOVERY_COOLDOWN_S: int = Field(
        default=60,
        description="运行期实体缺失时，两次「拉 dialogs 补缓存」之间的最小间隔秒数（防抖，避免被坏 chat_id 拖死）",
    )

    FORWARD_MAX_BATCH_SIZE: int = Field(default=50)
    FORWARD_MIN_BATCH_SIZE: int = Field(default=2)
    FORWARD_BATCH_CHUNK_SIZE: int = Field(
        default=50,
        description=(
            "单次 ForwardMessagesRequest 携带的 id 数。Telegram 硬上限 100（超出整批 400、一条都不发），"
            "工程上限建议 ≤50：失败代价减半，消息预算不变"
        ),
    )
    
    MEDIA_SAMPLE_SIZE: int = Field(default=1024)
    ENABLE_MEDIA_CACHE: bool = Field(default=True)
    
    SEARCH_CACHE_TTL: int = Field(default=300)
    MAX_SEARCH_RESULTS: int = Field(default=100)
    
    ENABLE_AUTO_FALLBACK: bool = Field(default=True)
    API_FALLBACK_TIMEOUT: int = Field(default=10)
    MAX_API_RETRIES: int = Field(default=3)
    
    ENABLE_PERFORMANCE_MONITORING: bool = Field(default=True)
    
    # === 智能聚合缓冲区 (Smart Buffer) ===
    ENABLE_SMART_BUFFER: bool = Field(
        default=True,
        description="是否启用智能聚合缓冲区 (公交车模式)"
    )
    SMART_BUFFER_DEBOUNCE: float = Field(
        default=3.5,
        description="智能聚合防抖时间 (秒)，在此时间内无新消息则发送"
    )
    SMART_BUFFER_MAX_WAIT: float = Field(
        default=8.0,
        description="智能聚合最大等待时间 (秒)，强制发车上限"
    )
    SMART_BUFFER_MAX_BATCH: int = Field(
        default=10,
        description=(
            "单次聚合消息最大数量。语义是「一次 ForwardMessagesRequest 的 id 数上限」（硬顶 100），"
            "媒体组完整性由 sender 侧 album 合并保证，不靠这个旋钮"
        )
    )

    # === 流量控制与节流 ===
    FORWARD_GLOBAL_MIN_INTERVAL_MS: int = Field(default=0)
    FORWARD_TARGET_MIN_INTERVAL_MS: int = Field(default=1200)
    FORWARD_PAIR_MIN_INTERVAL_MS: int = Field(default=800)
    FORWARD_PACING_JITTER: float = Field(default=0.2)
    
    # === 监控与健康检查 ===
    HEALTH_HOST: str = Field(default="0.0.0.0")
    HEALTH_PORT: int = Field(default=9000)
    
    # === 联网更新配置 ===
    AUTO_UPDATE_ENABLED: bool = Field(
        default=False,
        description="是否开启定时自动检查更新"
    )
    UPDATE_CHECK_INTERVAL: int = Field(
        default=86400,
        description="检查更新的间隔时间 (秒)"
    )
    UPDATE_REMOTE_URL: str = Field(
        default="https://github.com/kellyson520/TG-ONE.git",
        description="远程更新源 (Git Repo 或版本信息 URL)"
    )
    UPDATE_BRANCH: str = Field(
        default="main",
        description="用于更新的 Git 分支"
    )
    UPDATE_BACKUP_LIMIT: int = Field(
        default=10,
        description="保留的自动更新备份数量"
    )
    UPDATE_LOCK_FILE: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent / "data" / "UPDATE_LOCK.json",
        description="升级维护锁文件路径"
    )

    # === 灰度发布与通道配置 ===
    UPDATE_CHANNEL: str = Field(
        default="stable",
        description="更新通道: stable (稳定版), canary (金丝雀/开发版)"
    )
    UPDATE_CANARY_PROBABILITY: float = Field(
        default=1.0,
        description="灰度更新概率 (0.0 到 1.0)，用于控制自动更新的扩散范围"
    )

    # 限流并发控制 (Legacy & New)
    # 限流并发控制
    FORWARD_MAX_CONCURRENCY_GLOBAL: int = Field(default=50)
    FORWARD_MAX_CONCURRENCY_PER_TARGET: int = Field(default=2)
    FORWARD_MAX_CONCURRENCY_PER_PAIR: int = Field(default=1)

    # === 日志推送 (Telegram) ===
    LOG_PUSH_TG_ENABLE: bool = Field(default=False)
    LOG_PUSH_TG_BOT_TOKEN: Optional[str] = Field(default=None)
    LOG_PUSH_TG_CHAT_ID: Optional[Union[int, str]] = Field(default=None)
    LOG_PUSH_TG_LEVEL: str = Field(default="ERROR")
    
    # === Worker 重试策略 ===
    RETRY_BASE_DELAY: float = Field(
        default=1.0,
        description="基础延迟时间（秒）"
    )
    RETRY_MAX_DELAY: float = Field(
        default=3600.0,
        description="最大延迟时间（秒）"
    )
    RETRY_BACKOFF_FACTOR: float = Field(
        default=2.0,
        description="退避因子"
    )
    MAX_RETRIES: int = Field(
        default=5,
        description="最大重试次数"
    )
    
    # === 历史任务进阶配置 ===
    HISTORY_LOCAL_SEEN_LIMIT: int = Field(default=20000)
    HISTORY_BATCH_SIZE: int = Field(default=5)
    HISTORY_FLUSH_EVERY: int = Field(default=20)
    HISTORY_FLUSH_INTERVAL: float = Field(default=5.0)
    AUTO_DOWNGRADE_PROTECTED: bool = Field(default=False)
    HISTORY_POWER_SAVE: bool = Field(default=False)
    HISTORY_SMART_ADAPT: bool = Field(default=True)
    HISTORY_QUEUE_SIZE: int = Field(default=500)

    # 历史回溯的背压闸门（原先硬编码在 services/session_history.py 里：1000/100/0.8/0.5）。
    # 口径：max_pending 是 task_queue 里 status='pending' 的**任务行数**，而历史任务是
    # 一条消息一行，所以它等价于「允许多少条消息在途」，与 SMART_BUFFER_MAX_BATCH（每批条数）
    # 是两条正交的闸门。
    HISTORY_BACKPRESSURE_MAX_PENDING: int = Field(
        default=1000, description="历史任务允许的在途 pending 条数上限（越大灌得越猛）"
    )
    HISTORY_BACKPRESSURE_CHECK_INTERVAL: int = Field(
        default=100, description="每处理 N 条检查一次 pending 水位（1 表示每条都查）"
    )
    HISTORY_BACKPRESSURE_PAUSE_THRESHOLD: float = Field(
        default=0.8, description="pending 达到 max_pending 的该比例时暂停灌入"
    )
    HISTORY_BACKPRESSURE_RESUME_THRESHOLD: float = Field(
        default=0.5, description="pending 回落到该比例以下时恢复灌入"
    )
    
    # === 用户与备份配置 ===
    USER_ID: Optional[int] = Field(default=None)
    # === 备份与迁移配置 ===

    MIGRATE_BATCH_SIZE: int = Field(default=5000)
    DATABASE_URL_SQLITE: Optional[str] = Field(default=None)
    DATABASE_URL_TARGET: Optional[str] = Field(default=None)
    
    OS_USERNAME: str = Field(
        default_factory=lambda: os.getenv("USERNAME", "Administrator"),
        description="当前操作系统用户名，用于权限分配"
    )
    
    # === Telegram API 配置 ===
    API_ID: Optional[int] = Field(
        default=None,
        description="Telegram API ID"
    )
    API_HASH: Optional[str] = Field(
        default=None,
        description="Telegram API Hash"
    )
    BOT_TOKEN: Optional[str] = Field(
        default=None,
        description="Telegram Bot Token"
    )
    PHONE_NUMBER: Optional[str] = Field(
        default=None,
        description="Telegram 手机号"
    )

    # === 归档存储与 S3 (DuckDB/Parquet) ===
    ARCHIVE_ROOT: str = Field(
        default_factory=lambda: str(Path(__file__).resolve().parent.parent.parent / "data" / "archive" / "parquet"),
        description="归档数据根路径 (本地路径或 S3 URL)"
    )
    ARCHIVE_TEMP_DIR: Optional[Path] = Field(
        default=None,
        description="归档写入临时文件目录；未设置时使用 TEMP_DIR/archive"
    )
    ARCHIVE_PARQUET_COMPRESSION: str = Field(default="ZSTD")
    ARCHIVE_PARQUET_ROW_GROUP_SIZE: int = Field(default=20000)
    ARCHIVE_QUERY_DEBUG: bool = Field(default=False)
    ARCHIVE_WRITE_CHUNK_SIZE: int = Field(default=50000)
    
    # S3 / AWS 凭据
    AWS_REGION: Optional[str] = Field(default=None)
    S3_REGION: Optional[str] = Field(default=None)
    S3_ENDPOINT: Optional[str] = Field(default=None)
    AWS_ACCESS_KEY_ID: Optional[str] = Field(default=None)
    AWS_SECRET_ACCESS_KEY: Optional[str] = Field(default=None)
    AWS_SESSION_TOKEN: Optional[str] = Field(default=None)
    S3_SSL_ENABLE: bool = Field(default=True)
    
    # DuckDB 性能优化
    DUCKDB_THREADS: int = Field(default=0)
    DUCKDB_MEMORY_LIMIT: Optional[str] = Field(default="256MB")
    
    # === 热冷分层归档配置 ===
    HOT_DAYS_TASK: int = Field(default=1, description="TaskQueue 热数据保留天数")
    HOT_DAYS_LOG: int = Field(default=30, description="日志类热数据保留天数 (RuleLog/AuditLog/ErrorLog)")
    HOT_DAYS_SIGN: int = Field(default=60, description="去重签名保留天数 (MediaSignature)")
    HOT_DAYS_STATS: int = Field(default=180, description="统计数据保留天数")
    
    ARCHIVE_BATCH_SIZE: int = Field(default=10000, description="归档单批次处理记录数")
    ARCHIVE_MAX_WORKERS: int = Field(default=2, description="归档任务并发工作进程数")
    
    # === Bloom Filter 指数配置 ===
    BLOOM_ROOT: str = Field(
        default_factory=lambda: str(Path(__file__).resolve().parent.parent.parent / "data" / "archive" / "bloom"), 
        description="Bloom Filter 数据根路径"
    )
    BLOOM_BITS: int = Field(default=1 << 24)
    BLOOM_HASHES: int = Field(default=7)
    BLOOM_SHARD_BY: str = Field(default="chat")
    BLOOM_CACHE_MAX_ENTRIES: int = Field(default=1024)
    BLOOM_CACHE_TTL_SEC: int = Field(default=300)
    
    # === AI 提供者配置 ===
    OPENAI_API_KEY: Optional[str] = Field(default=None)
    OPENAI_API_BASE: Optional[str] = Field(default=None)
    
    GEMINI_API_KEY: Optional[str] = Field(default=None)
    GEMINI_API_BASE: Optional[str] = Field(default=None)
    
    CLAUDE_API_KEY: Optional[str] = Field(default=None)
    CLAUDE_API_BASE: Optional[str] = Field(default=None)
    
    DEEPSEEK_API_KEY: Optional[str] = Field(default=None)
    DEEPSEEK_API_BASE: Optional[str] = Field(default=None)
    
    GROK_API_KEY: Optional[str] = Field(default=None)
    QWEN_API_KEY: Optional[str] = Field(default=None)
    
    # === 清理和归档配置 ===
    CLEANUP_CRON_TIMES: Union[List[str], str] = Field(
        default=["03:30"],
        description="清理任务执行时间列表"
    )
    AUTO_ARCHIVE_ENABLED: bool = Field(
        default=True,
        description="是否启用自动归档"
    )
    AUTO_GC_ENABLED: bool = Field(
        default=True,
        description="是否启用自动垃圾回收"
    )
    
    # === 转发记录配置 ===
    FORWARD_RECORDER_MODE: str = Field(
        default="summary", 
        description="转发记录模式 (full/summary/off)"
    )
    FORWARD_RECORDER_DIR: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent / "data" / "zhuanfaji", 
        description="转发记录存储目录"
    )

    # === AI 总结调度配置 ===
    SUMMARY_CONCURRENCY: int = Field(
        default=5, 
        description="并发生成的总结任务数量"
    )
    SUMMARY_BATCH_SIZE: int = Field(
        default=20, 
        description="单次拉取的消息批次大小"
    )
    SUMMARY_BATCH_DELAY: int = Field(
        default=2, 
        description="拉取批次间的延迟（秒）"
    )

    # === 热词分析 (Hotword Analysis) ===
    ENABLE_HOTWORD: bool = Field(
        default=True,
        description="是否启用热词分析功能"
    )
    HOTWORD_SYNC_INTERVAL: float = Field(
        default=60.0,
        description="热词增量同步到磁盘的间隔 (秒)"
    )
    HOTWORD_BATCH_SIZE: int = Field(
        default=50,
        description="分词处理的消息批次大小"
    )
    HOTWORD_MIN_FREQ: int = Field(
        default=3,
        description="进入总榜的最小频次阈值"
    )
    HOTWORD_IDLE_TIMEOUT: float = Field(
        default=300.0,
        description="热词分析引擎空闲自动挂起时间 (秒)"
    )

    # === 错误通知配置 ===
    ERROR_NOTIFY_THROTTLE_SECONDS: int = Field(
        default=30, 
        description="相同错误的通知节流时间（秒）"
    )

    # === 归档查询配置 ===
    ARCHIVE_COLD_LOOKBACK_DAYS: int = Field(
        default=30, 
        description="归档冷数据查询的回溯天数"
    )

    # 归档保留天数
    HOT_DAYS_SIGN: int = Field(default=60)
    HOT_DAYS_LOG: int = Field(default=30)
    HOT_DAYS_STATS: int = Field(default=180)
    
    # 归档批量大小
    ARCHIVE_BATCH_SIZE: int = Field(default=10000)
    ARCHIVE_LOG_BATCH_SIZE: int = Field(default=20000)
    ARCHIVE_TASK_BATCH_SIZE: int = Field(default=10000)
    ARCHIVE_STATS_BATCH_SIZE: int = Field(default=20000)
    
    # 归档性能与压实
    ARCHIVE_WRITE_PARALLEL: bool = Field(default=False)
    ARCHIVE_WRITE_MAX_WORKERS: int = Field(default=1)
    ARCHIVE_COMPACT_ENABLED: bool = Field(default=False)
    ARCHIVE_COMPACT_MIN_FILES: int = Field(default=10)

    # 垃圾回收 (GC)
    GC_KEEP_DAYS: int = Field(
        default=3,
        description="垃圾回收保留天数"
    )
    GC_TEMP_DIRS: Union[List[str], str] = Field(
        default=["./data/temp"],
        description="垃圾回收临时目录列表"
    )
    TEMP_GUARD_MAX: int = Field(
        default=5 * 1024**3,  # 5 GiB
        description="临时目录最大大小"
    )
    
    # === 去重与持久化缓存 ===
    DEDUP_PERSIST_TTL_SECONDS: int = Field(
        default=2592000, 
        description="去重记录持久化TTL (默认30天)"
    )
    VIDEO_HASH_PERSIST_TTL_SECONDS: int = Field(
        default=15552000, 
        description="视频哈希持久化TTL (默认180天)"
    )
    
    # === RSS 进阶配置 ===
    RSS_ENABLED: bool = Field(
        default=False,
        description="是否启用RSS功能"
    )
    RSS_SECRET_KEY: Optional[str] = Field(
        default_factory=_load_rss_secret_key,
        description="RSS 密钥"
    )
    RSS_HOST: str = Field(default="127.0.0.1")
    RSS_PORT: int = Field(default=8000)
    RSS_BASE_URL: Optional[str] = Field(default=None)
    RSS_MEDIA_BASE_URL: str = Field(default="")
    RSS_MEDIA_DIR: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent / "data" / "rss" / "media"
    )
    RSS_DATA_DIR: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parent.parent.parent / "data" / "rss" / "data"
    )
    
    # === Web 服务配置 ===
    WEB_ENABLED: bool = Field(
        default=True,
        description="是否启用Web服务"
    )
    WEB_HOST: str = Field(
        default="0.0.0.0",
        description="Web服务监听地址"
    )
    WEB_PORT: int = Field(
        default=9000,
        description="Web服务监听端口"
    )
    WEB_CORS_ALLOWED_ORIGINS: Union[List[str], str] = Field(
        default_factory=list,
        description="允许跨域访问 Web 管理接口的 Origin 列表；留空时仅允许本机常见 Origin"
    )
    WEB_CORS_DEFAULT_HOSTS: Union[List[str], str] = Field(
        default_factory=lambda: ["127.0.0.1", "localhost"],
        description="未显式配置 CORS Origin 时用于生成默认 Origin 的 Web 主机列表"
    )
    WEB_RATE_LIMIT_TRUSTED_IPS: Union[List[str], str] = Field(
        default_factory=lambda: ["127.0.0.1", "localhost", "::1"],
        description="跳过 Web 管理接口限流的可信客户端 IP 列表"
    )
    
    # === UI 与分页配置 ===
    PROJECT_NAME: str = Field(default="TG Forwarder RSS")
    DEFAULT_TIMEZONE: str = Field(default="Asia/Shanghai")
    TIMEZONE: str = Field(default="Asia/Shanghai")
    RULES_PER_PAGE: int = Field(default=20)
    PUSH_CHANNEL_PER_PAGE: int = Field(default=10)
    AI_MODELS_PER_PAGE: int = Field(default=10)
    KEYWORDS_PER_PAGE: int = Field(default=50)
    
    # 按钮布局配置
    SUMMARY_TIME_ROWS: int = Field(default=10)
    SUMMARY_TIME_COLS: int = Field(default=6)
    DELAY_TIME_ROWS: int = Field(default=10)
    DELAY_TIME_COLS: int = Field(default=6)
    MEDIA_SIZE_ROWS: int = Field(default=10)
    MEDIA_SIZE_COLS: int = Field(default=6)
    MEDIA_EXTENSIONS_ROWS: int = Field(default=6)
    MEDIA_EXTENSIONS_COLS: int = Field(default=6)
    
    # === 业务规则与 AI ===
    DEFAULT_MAX_MEDIA_SIZE: int = Field(
        default=10,
        description="默认媒体大小限制（MB）"
    )
    DEFAULT_SUMMARY_TIME: str = Field(
        default="07:00",
        description="默认总结时间"
    )
    HISTORY_MESSAGE_LIMIT: int = Field(
        default=0,
        description="历史消息数量限制，0表示无限制"
    )
    DEFAULT_AI_MODEL: str = Field(default="gpt-4o")
    DEFAULT_SUMMARY_PROMPT: str = Field(
        default="请总结以下频道/群组24小时内的消息。"
    )
    DEFAULT_AI_PROMPT: str = Field(
        default="请尊重原意，保持原有格式不变，用简体中文重写下面的内容："
    )
    DEFAULT_AI_PERSONA: str = Field(
        default="",
        description="AI 默认人格/角色设定，留空表示不注入"
    )
    AI_REQUEST_TIMEOUT_SECONDS: float = Field(
        default=30.0,
        description="单次 AI provider 请求超时时间，防止流式响应卡住 worker"
    )
    AI_MEMORY_ENABLED: bool = Field(
        default=False,
        description="是否启用 AI 跨消息短期记忆"
    )
    AI_MEMORY_MAX_TURNS: int = Field(
        default=12,
        description="每个 AI 记忆会话最多保留的对话轮数"
    )
    AI_MEMORY_MAX_SESSIONS: int = Field(
        default=200,
        description="AI 记忆最多保留的会话数量"
    )
    AI_MEMORY_TTL_SECONDS: int = Field(
        default=86400,
        description="AI 记忆会话空闲过期时间"
    )
    AI_MEMORY_MAX_TEXT_CHARS: int = Field(
        default=800,
        description="AI 记忆中单条用户/助手文本最大字符数"
    )
    AI_PROMPT_AUTO_CONTEXT: bool = Field(
        default=True,
        description="提示词未显式包含变量时是否自动附加人格和记忆上下文"
    )
    BOT_MESSAGE_DELETE_TIMEOUT: int = Field(default=300)
    USER_MESSAGE_DELETE_ENABLE: bool = Field(default=False)
    
    # === 并发与性能优化 ===
    FORWARD_CONCURRENCY: int = Field(default=5)
    PROCESSED_GROUP_TTL_SECONDS: int = Field(default=120)
    PROCESSED_GROUP_MAX: int = Field(default=5000)
    VERBOSE_LOG: bool = Field(default=False)
    CLEAR_TEMP_ON_START: bool = Field(default=True)
    DUP_SCAN_PAGE_SIZE: int = Field(default=50)
    # === 去重与持久化增强 ===
    DEDUP_USE_REDIS: bool = Field(default=True)
    DEDUP_USE_MEMORY: bool = Field(default=True)
    DEDUP_BATCH_SIZE: int = Field(default=1000)
    DEDUP_FLUSH_INTERVAL: float = Field(default=3.0)
    DEDUP_DATABASE_URL: Optional[str] = Field(default=None)

    # === StatsRepo 写缓冲配置 ===
    # 日志 Buffer 三水位线
    STATS_LOG_BUFFER_WARN: int = Field(
        default=2000,
        description="日志 Buffer 黄色水位：触发紧急 flush，不丢弃数据"
    )
    STATS_LOG_BUFFER_EVICT: int = Field(
        default=3500,
        description="日志 Buffer 橙色水位：按等级驱逐低优日志并触发 flush"
    )
    STATS_LOG_BUFFER_HARD_CAP: int = Field(
        default=5000,
        description="日志 Buffer 红色水位：强制驱逐（ERROR/CRITICAL 永不丢弃）"
    )
    # Stats 数据累加器水位
    STATS_BUFFER_WARN: int = Field(
        default=5000,
        description="Stats 内存累加器黄色水位：异步 flush"
    )
    STATS_BUFFER_CAP: int = Field(
        default=10000,
        description="Stats 内存累加器红色水位：同步阻塞 flush（不允许丢弃）"
    )
    # AIMD 自适应调度参数
    STATS_FLUSH_MIN_INTERVAL: float = Field(
        default=1.0,
        description="Stats flush 最小间隔（秒），高峰期 AIMD 可收敛至此"
    )
    STATS_FLUSH_MAX_INTERVAL: float = Field(
        default=30.0,
        description="Stats flush 最大间隔（秒），空闲期 AIMD 可减至此"
    )
    STATS_FLUSH_AIMD_INCREMENT: float = Field(
        default=5.0,
        description="AIMD 加法增量（秒），空闲时每轮延长"
    )
    STATS_FLUSH_AIMD_MULTIPLIER: float = Field(
        default=0.5,
        description="AIMD 乘法因子，高峰时每轮缩短"
    )

    UFB_ENABLED: bool = Field(default=False)
    
    # === 数据库健康检查 ===
    ENABLE_DB_HEALTH_CHECK: bool = Field(
        default=True,
        description="是否在启动时检查数据库完整性"
    )
    ENABLE_DB_AUTO_REPAIR: bool = Field(
        default=True,
        description="检测到损坏时是否尝试自动修复 (VACUUM)"
    )
    
    # === Security / JWT Config ===
    SECRET_KEY: str = Field(
        default_factory=lambda: secrets.token_hex(32),
        description="JWT 密钥"
    )
    JWT_ALGORITHM: str = Field(default="HS256")
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=30)
    REFRESH_TOKEN_EXPIRE_DAYS: int = Field(default=7)
    MAX_ACTIVE_SESSIONS: int = Field(
        default=10,
        description="每个用户最大允许的活跃会话数"
    )

    # === 通知配置 ===
    ADMIN_IDS: Union[List[int], str] = Field(
        default=[],
        description="管理员 Telegram ID 列表，用于接收系统通知"
    )
    
    # === Worker 动态池配置 ===
    WORKER_MIN_CONCURRENCY: int = Field(
        default=1,
        description="Worker 最小并发数"
    )
    WORKER_MAX_CONCURRENCY: int = Field(
        default=8,
        description="Worker 最大并发数"
    )
    
    # === TaskDispatcher & 队列优化 ===
    TASK_DISPATCHER_BATCH_SIZE: int = Field(
        default=10,
        description="Dispatcher 每次拉取任务的批次大小"
    )
    TASK_FETCH_GROUP_EXPANSION_MAX: int = Field(
        default=20,
        description="fetch_next 扩展同一 grouped_id 时最多锁定的任务数，防止异常媒体组造成内存尖峰"
    )
    WORKER_QUEUE_SIZE: int = Field(
        default=30,
        description="内存任务队列的最大容量 (配合 Dispatcher 使用)"
    )
    TASK_DISPATCHER_SLEEP_BASE: float = Field(
        default=1.0,
        description="Dispatcher 无任务时的基础休眠时间"
    )
    TASK_DISPATCHER_MAX_SLEEP: float = Field(
        default=30.0,
        description="Dispatcher 最大休眠时间"
    )
    
    # === 资源监控与熔断阈值 ===
    MEMORY_WARNING_THRESHOLD_MB: int = Field(
        default=384,
        description="内存预警阈值 (MB)"
    )
    MEMORY_CRITICAL_THRESHOLD_MB: int = Field(
        default=768,
        description="内存熔断阈值 (MB)"
    )
    LOOP_LAG_THRESHOLD_MS: int = Field(
        default=200,
        description="事件循环延迟警告阈值 (毫秒)"
    )

    # 模型配置 - Pydantic v2 语法
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        populate_by_name=True,
        extra="ignore",
        frozen=False,  # 允许在运行时修改配置
        title="应用配置",
        json_schema_extra={
            "example": {
                "APP_ENV": "development",
                "DEBUG": True,
                "LOG_LEVEL": "INFO"
            }
        }
    )


    @field_validator(
        "CLEANUP_CRON_TIMES",
        "GC_TEMP_DIRS",
        "ADMIN_IDS",
        "LOG_MUTE_LOGGERS",
        "LOG_MUTE_CATEGORIES",
        "WEB_CORS_ALLOWED_ORIGINS",
        mode="before"
    )
    @classmethod
    def parse_list_fields(cls, v: Any) -> List[Any]:
        if isinstance(v, str):
            import json
            try:
                # 尝试 JSON 解析
                return list(json.loads(v))
            except json.JSONDecodeError:
                # 逗号分隔回退
                return [t.strip() for t in v.split(",") if t.strip()]
        return list(v)

    @field_validator(
        "BASE_DIR", "DATA_ROOT", "DOWNLOAD_DIR", "SESSION_DIR", 
        "TEMP_DIR", "HOT_DIR", "LOG_DIR", "DB_DIR", "BACKUP_DIR", "FORWARD_RECORDER_DIR",
        "UPDATE_LOCK_FILE",
        mode="after"
    )
    @classmethod
    def ensure_absolute_path(cls, v: Path) -> Path:
        """确保所有路径都是绝对路径"""
        return v.resolve()

    @field_validator(
        "SMART_BUFFER_MAX_BATCH",
        "FORWARD_BATCH_CHUNK_SIZE",
        mode="after",
    )
    @classmethod
    def clamp_batch_sizes(cls, v: int, info) -> int:
        """批大小必须落在 1..100：0 会造成永不发车/ZeroDivision，>100 会被 Telegram 整批 400。

        收身而不是抛错 —— 启动期 ValidationError 比「配置写错但仍能跑」危害大得多。
        """
        try:
            n = int(v)
        except (TypeError, ValueError):
            n = 10
        if n < 1:
            logger.warning(f"{info.field_name}={v} 非法（<1），收敛为 1")
            return 1
        if n > 100:
            logger.warning(f"{info.field_name}={v} 超过 Telegram 单请求 100 id 上限，收敛为 100")
            return 100
        return n

    @field_validator(
        "HISTORY_BACKPRESSURE_MAX_PENDING",
        "HISTORY_BACKPRESSURE_CHECK_INTERVAL",
        mode="after",
    )
    @classmethod
    def floor_positive_ints(cls, v: int, info) -> int:
        """背压的两个整数参数必须有地板：check_interval=0 会让 `% 0` 直接 ZeroDivisionError。"""
        try:
            n = int(v)
        except (TypeError, ValueError):
            return 1
        if n < 1:
            logger.warning(f"{info.field_name}={v} 非法（<1），收敛为 1")
            return 1
        return n

    @field_validator(
        "HISTORY_BACKPRESSURE_PAUSE_THRESHOLD",
        "HISTORY_BACKPRESSURE_RESUME_THRESHOLD",
        mode="after",
    )
    @classmethod
    def normalize_thresholds(cls, v: float) -> float:
        """阈值收敛到 (0, 1]。resume >= pause 的组合在 BackpressureController 里会算出负等待。"""
        try:
            f = float(v)
        except (TypeError, ValueError):
            return 0.5
        if f <= 0:
            return 0.1
        if f > 1:
            return 1.0
        return f

    @field_validator("ARCHIVE_ROOT", "BLOOM_ROOT", mode="after")
    @classmethod
    def ensure_absolute_str_path(cls, v: str) -> str:
        """确保字符串格式的存储路径（可能包含 S3）若是本地路径则转为绝对路径"""
        if "://" not in v:
            return str(Path(v).resolve())
        return v
    
    def validate_required(self) -> None:
        """验证极其重要的配置项，若缺失则系统无法基本运行"""
        missing = []
        if not self.API_ID:
            missing.append("API_ID")
        if not self.API_HASH:
            missing.append("API_HASH")
        if not self.BOT_TOKEN:
            missing.append("BOT_TOKEN")
        if not self.PHONE_NUMBER:
            missing.append("PHONE_NUMBER")
        if not self.USER_ID:
            missing.append("USER_ID")
            
        if missing:
            logger.error(
                f"缺少核心环境变量: {', '.join(missing)}。请在 .env 中配置后重新启动。"
            )
            # 在某些 CI 环境下可能不需要立即退出，但对于生产环境必须退出
            if self.APP_ENV == "production":
                raise SystemExit(1)
            else:
                logger.warning("当前非生产环境，尝试降级启动...")
    


# 单例模式获取配置 - 使用lru_cache确保全局只有一个实例
@lru_cache()
def get_settings() -> Settings:
    """获取配置实例，使用lru_cache实现单例模式"""
    return Settings()

# 全局配置实例，方便直接导入使用
settings = get_settings()
