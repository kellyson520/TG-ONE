"""内存上限读数 + SQLite 档位快照的测试（不依赖真容器）。"""
import builtins

import pytest

from core.helpers import memory_info as mi


@pytest.fixture
def fake_fs(monkeypatch, tmp_path):
    """把 cgroup / meminfo 路径指到临时文件，模拟不同环境"""
    def make(**files):
        for name, content in files.items():
            path = tmp_path / name
            path.write_text(content, encoding="utf-8")
            monkeypatch.setattr(mi, "_" + name.upper(), str(path))

    return make


class TestReadMemoryInfo:
    def test_cgroup_v2_limit_wins_over_host_total(self, monkeypatch, tmp_path):
        (tmp_path / "max").write_text("12884901888\n")      # 12GB
        (tmp_path / "cur").write_text("419430400\n")        # 400MB
        (tmp_path / "meminfo").write_text("MemTotal:       65871904 kB\nMemAvailable:  20000000 kB\n")
        monkeypatch.setattr(mi, "_CGROUP_V2_MAX", str(tmp_path / "max"))
        monkeypatch.setattr(mi, "_CGROUP_V2_CURRENT", str(tmp_path / "cur"))
        monkeypatch.setattr(mi, "_PROC_MEMINFO", str(tmp_path / "meminfo"))

        info = mi.read_memory_info()
        assert info["source"] == "cgroup_v2"
        assert info["limit_mb"] == 12288.0, "必须报容器真上限，不能报宿主 64GB"
        assert info["used_mb"] == 400.0
        assert info["host_total_mb"] == 64328.0
        # 12GB × 0.4 = 4915，但硬上限 4GB —— 缓存预算不能把机器吃穿
        assert info["suggested_cache_budget_mb"] == 4096

    def test_unlimited_max_falls_back(self, monkeypatch, tmp_path):
        """/sys/fs/cgroup/memory.max 是 'max'（无限制）→ 退回 v1 或 meminfo"""
        (tmp_path / "max").write_text("max\n")
        (tmp_path / "meminfo").write_text("MemTotal:        3690000 kB\n")
        monkeypatch.setattr(mi, "_CGROUP_V2_MAX", str(tmp_path / "max"))
        monkeypatch.setattr(mi, "_CGROUP_V1_MAX", str(tmp_path / "nope"))
        monkeypatch.setattr(mi, "_PROC_MEMINFO", str(tmp_path / "meminfo"))

        info = mi.read_memory_info()
        assert info["source"] == "meminfo"
        assert info["limit_mb"] == pytest.approx(3690000 / 1024, rel=1e-3)

    def test_missing_files_do_not_raise(self, monkeypatch, tmp_path):
        for attr in ("_CGROUP_V2_MAX", "_CGROUP_V2_CURRENT", "_CGROUP_V1_MAX",
                     "_CGROUP_V1_USAGE", "_PROC_MEMINFO"):
            monkeypatch.setattr(mi, attr, str(tmp_path / "missing"))
        info = mi.read_memory_info()
        assert info["limit_mb"] is None
        assert info["suggested_cache_budget_mb"] == 0

    def test_cache_budget_is_capped(self, monkeypatch, tmp_path):
        """64GB 的机器也只建议 4GB 缓存预算，别把整机吃掉"""
        (tmp_path / "max").write_text(str(64 * 1024**3))
        monkeypatch.setattr(mi, "_CGROUP_V2_MAX", str(tmp_path / "max"))
        monkeypatch.setattr(mi, "_CGROUP_V2_CURRENT", str(tmp_path / "nope"))
        monkeypatch.setattr(mi, "_PROC_MEMINFO", str(tmp_path / "nope"))
        assert mi.read_memory_info()["suggested_cache_budget_mb"] == 4096


class TestSqlitePragmaSnapshot:
    def test_reads_negative_cache_size_as_kb(self, monkeypatch):
        """cache_size 负数 = KB；-30720 必须报 30.0MB，不能报 0.03MB"""
        class FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, *a, **k):
                class R:
                    def fetchone(self):
                        return (-30720, 256901120, "2", "wal")
                return R()

        class FakeEngine:
            def connect(self):
                return FakeConn()

        snap = mi._snapshot_engine(FakeEngine())
        assert snap["cache_mb"] == 30.0
        assert snap["mmap_mb"] == 245.0
        assert snap["temp_store"] == "MEMORY"
        assert snap["journal_mode"] == "WAL"

    def test_engine_error_is_reported_not_faked(self):
        class Boom:
            def connect(self):
                raise RuntimeError("db gone")

        snap = mi._snapshot_engine(Boom())
        assert "error" in snap and "db gone" in snap["error"]
