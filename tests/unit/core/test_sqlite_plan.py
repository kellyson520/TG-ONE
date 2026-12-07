"""SQLite 内存档位规划的纯函数测试（不需要真实库文件）。"""
from core.helpers.sqlite_plan import (
    MAX_CACHE_KB,
    MIN_CACHE_KB,
    MIN_MMAP_BYTES,
    plan_pragmas,
)

MB = 1024 * 1024


class TestPlanPragmas:
    def test_small_db_gets_floor_values(self):
        """12MB 的 forward.db：页缓存落 8MB 下限，mmap 仍是库的两倍（24MB）"""
        plan = plan_pragmas(12 * MB)
        assert plan.cache_kb == MIN_CACHE_KB == 8 * 1024
        assert plan.mmap_bytes == 24 * MB
        assert plan.temp_store == "MEMORY"

    def test_tiny_db_gets_mmap_floor(self):
        """库很小（<8MB）时 mmap 也要有 16MB 下限，别退化成 0"""
        plan = plan_pragmas(2 * MB)
        assert plan.mmap_bytes == MIN_MMAP_BYTES == 16 * MB

    def test_large_db_scales_with_file_size(self):
        """122MB 的热词库：页缓存按 25% 走，mmap 吃两倍但封顶 256MB"""
        plan = plan_pragmas(122 * MB)
        assert 30 * 1024 <= plan.cache_kb <= 31 * 1024, plan.cache_kb
        assert plan.mmap_bytes == 244 * MB

    def test_cache_is_capped(self):
        """10GB 的库也不会把 cache 撑到无限"""
        plan = plan_pragmas(10 * 1024 * MB)
        assert plan.cache_kb == MAX_CACHE_KB

    def test_mmap_is_capped(self):
        plan = plan_pragmas(10 * 1024 * MB, mmap_max_bytes=256 * MB)
        assert plan.mmap_bytes == 256 * MB

    def test_unknown_size_is_safe(self):
        """库还不存在（首次启动）→ 退化到下限，不能抛"""
        for size in (None, 0):
            plan = plan_pragmas(size)
            assert plan.cache_kb == MIN_CACHE_KB
            assert plan.mmap_bytes == MIN_MMAP_BYTES >= 16 * MB

    def test_ram_budget_presses_cache_down_per_connection(self):
        """给了总预算就按连接数均分，避免 池大小 × cache 把预算吃穿"""
        plan = plan_pragmas(500 * MB, ram_budget_mb=512, connections=20)
        assert plan.cache_kb * 20 <= 512 * 1024

    def test_temp_store_normalization(self):
        assert plan_pragmas(10 * MB, temp_store="memory").temp_store == "MEMORY"
        assert plan_pragmas(10 * MB, temp_store="FILE").temp_store == "FILE"
        assert plan_pragmas(10 * MB, temp_store="").temp_store == "FILE"

    def test_sql_statements_use_kb_negative_form(self):
        """SQLite 的 cache_size 负数 = KB，写错成负字节就变成 8KB 缓存"""
        sql = plan_pragmas(122 * MB).to_sql()
        assert any(s.startswith("PRAGMA cache_size=-") for s in sql)
        cache_stmt = [s for s in sql if s.startswith("PRAGMA cache_size")][0]
        assert int(cache_stmt.split("=")[1].lstrip("-")) == plan_pragmas(122 * MB).cache_kb
        assert any(s.startswith("PRAGMA mmap_size=") and "33554432" not in s for s in sql)
        assert any(s == "PRAGMA temp_store=MEMORY" for s in sql)
