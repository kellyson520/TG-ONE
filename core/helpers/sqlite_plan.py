"""SQLite PRAGMA 规划的纯函数（无 IO 副作用，方便单测）。

背景：`setup_sqlite_performance` 里的 cache_size/mmap_size 是写死的「1G RAM VPS」档位
（8MB / 32MB）。线上容器实际 12GB、hotwords.db 122MB —— 8MB 页缓存只能覆盖 6% 的库，
热词榜这类查询基本等于每次都读盘。

这里改成「按库文件大小 + 内存预算」自动规划：
* 页缓存 = 库大小的 fraction（默认 25%），夹在 [MIN, MAX] 之间
* mmap = 库大小的 2 倍，夹在 [MIN, MAX]（mmap 页在进程间共享，成本远低于同尺寸 cache）
* 库很小（< 8MB）时给足下限，避免小库也吃满预算
"""
from dataclasses import dataclass
from typing import Optional

# 单位：KB
MIN_CACHE_KB = 8 * 1024
MAX_CACHE_KB = 64 * 1024
# 单位：字节
MIN_MMAP_BYTES = 16 * 1024 * 1024
MAX_MMAP_BYTES = 256 * 1024 * 1024


@dataclass(frozen=True)
class PragmaPlan:
    cache_kb: int          # 负值写法在 SQL 里表示 KB，这里存绝对值
    mmap_bytes: int
    temp_store: str        # "MEMORY" / "FILE"
    db_size_bytes: int

    @property
    def cache_bytes(self) -> int:
        return self.cache_kb * 1024

    def to_sql(self) -> list:
        return [
            "PRAGMA cache_size=-%d" % self.cache_kb,   # 负数 = KB
            "PRAGMA mmap_size=%d" % self.mmap_bytes,
            "PRAGMA temp_store=%s" % self.temp_store,
        ]


def plan_pragmas(
    db_size_bytes: Optional[int],
    *,
    cache_fraction: float = 0.25,
    cache_max_kb: int = MAX_CACHE_KB,
    mmap_max_bytes: int = MAX_MMAP_BYTES,
    temp_store: str = "MEMORY",
    ram_budget_mb: Optional[int] = None,
    connections: int = 1,
) -> PragmaPlan:
    """算出这套库该用多大的 cache/mmap。

    db_size_bytes 取不到（库还不存在 / 权限问题）时按 0 处理 → 落到下限，
    与旧行为（固定 8MB/32MB）等价或更好。
    """
    size = max(int(db_size_bytes or 0), 0)

    # 1. 页缓存：库大小的 fraction，夹在 [MIN, MAX]
    cache_kb = int(size / 1024 * cache_fraction)
    cache_kb = max(MIN_CACHE_KB, min(cache_kb, cache_max_kb))

    # 2. 有显式内存预算时，按「连接数 × 页缓存」回压，别让池子把预算吃穿
    if ram_budget_mb and connections > 1:
        per_conn_kb = int(ram_budget_mb * 1024 * 0.5) // max(connections, 1)
        cache_kb = max(MIN_CACHE_KB, min(cache_kb, max(per_conn_kb, MIN_CACHE_KB)))
        cache_kb = min(cache_kb, cache_max_kb)

    # 3. mmap：库的两倍，夹在 [MIN, MAX]；库不存在时给下限
    mmap_bytes = int(size * 2) if size else MIN_MMAP_BYTES
    mmap_bytes = max(MIN_MMAP_BYTES, min(mmap_bytes, mmap_max_bytes))

    normalized_temp = "MEMORY" if str(temp_store).strip().upper() == "MEMORY" else "FILE"
    return PragmaPlan(cache_kb=cache_kb, mmap_bytes=mmap_bytes,
                      temp_store=normalized_temp, db_size_bytes=size)
