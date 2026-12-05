"""「面板不许有 Unknown」的回归测试。

线上现象（用户视角）：
    ⚙️ 系统设置中心
      ✅ 数据库状态: 正常
      • 存储占用: Unknown      ← 黑箱
      ✅ 核心引擎: 运行中

根因全是同一类：**渲染层读一个数据层从来不提供的键**，默认值把缺失静默吞掉。
- render_system_hub 读 data['db_size'] —— 从未提供
- render_db_performance_monitor 读 data['rw_ratio'] —— 控制器只传了 {'dashboard': ...}
- 性能面板把 metrics 的缺失值当 0 显示（看起来像真数据，比 Unknown 更危险）

修法：真实测量（services/storage_stats.py）+ 缺数据时显示**具体原因**。
"""
import json
from pathlib import Path

import pytest

from services.storage_stats import (
    _human,
    clear_cache,
    format_storage_summary,
    get_storage_snapshot,
)
from repositories.db_monitor import QueryProfiler
from ui.renderers.admin_renderer import AdminRenderer


# ---------------------------------------------------------------- 存储统计
def test_human_never_returns_unknown():
    assert _human(None) == "0 B"
    assert _human(0) == "0 B"
    assert _human(1536) == "1.5 KB"
    assert _human(1024 * 1024 * 3) == "3.0 MB"
    assert "GB" in _human(1024 ** 3 * 2)


@pytest.mark.asyncio
async def test_snapshot_measures_real_files(tmp_path):
    clear_cache()
    (tmp_path / "a.bin").write_bytes(b"x" * 2048)
    sub = tmp_path / "nested"
    sub.mkdir()
    (sub / "b.bin").write_bytes(b"y" * 1024)

    snap = await get_storage_snapshot(tmp_path, ttl_seconds=0)

    assert snap["data_bytes"] >= 3072
    assert snap["data_files"] >= 2
    assert snap["data_human"].endswith(("KB", "MB"))
    assert isinstance(snap["errors"], list)


@pytest.mark.asyncio
async def test_snapshot_reports_missing_dir_instead_of_unknown(tmp_path):
    clear_cache()
    missing = tmp_path / "does-not-exist"
    snap = await get_storage_snapshot(missing, ttl_seconds=0)

    assert snap["data_bytes"] == 0
    assert any("路径不存在" in e for e in snap["errors"]), "目录不存在必须如实上报原因"


@pytest.mark.asyncio
async def test_snapshot_is_cached(tmp_path):
    clear_cache()
    (tmp_path / "f.bin").write_bytes(b"z" * 512)
    first = await get_storage_snapshot(tmp_path, ttl_seconds=60)
    (tmp_path / "g.bin").write_bytes(b"z" * 512)
    second = await get_storage_snapshot(tmp_path, ttl_seconds=60)

    assert first["measured_at"] == second["measured_at"], "TTL 内应命中缓存"


def test_summary_line_includes_db_and_free_space():
    snap = {
        "data_bytes": 1024 * 1024 * 3,
        "data_human": "3.0 MB",
        "db_bytes": 1024 * 1024,
        "db_human": "1.0 MB",
        "disk_free_bytes": 1024 ** 3,
        "disk_free_human": "1.0 GB",
        "errors": [],
    }
    line = format_storage_summary(snap)
    assert "3.0 MB" in line and "DB 1.0 MB" in line and "剩余 1.0 GB" in line
    assert "Unknown" not in line


def test_summary_line_surfaces_errors():
    snap = {"data_human": "1.0 MB", "db_human": "1.0 MB", "disk_free_bytes": None, "errors": ["x", "y"]}
    line = format_storage_summary(snap)
    assert "2 项读取失败" in line


# ---------------------------------------------------------------- 渲染层
def test_system_hub_shows_real_storage_not_unknown():
    renderer = AdminRenderer()
    view = renderer.render_system_hub(
        {
            "storage_summary": "1.2 GB（DB 800.0 MB）· 剩余 8.3 GB",
            "system_resources": {"total_size_mb": 1200},
        }
    )
    text = view.text
    assert "存储占用" in text
    assert "Unknown" not in text


def test_system_hub_falls_back_to_total_size_mb():
    renderer = AdminRenderer()
    view = renderer.render_system_hub({"system_resources": {"total_size_mb": 256.5}})
    text = view.text
    assert "256.5 MB" in text
    assert "Unknown" not in text


def test_system_hub_explains_missing_storage():
    """连 total_size_mb 都没有时，给出的必须是原因，不是 Unknown。"""
    renderer = AdminRenderer()
    view = renderer.render_system_hub({})
    text = view.text
    assert "读取失败" in text
    assert "Unknown" not in text


def test_performance_panel_uses_query_metrics_ratio():
    renderer = AdminRenderer()
    view = renderer.render_db_performance_monitor(
        {
            "dashboard": {
                "query_metrics": {"reads": 124, "writes": 10, "rw_ratio": "12.40 : 1", "slow_queries": [1, 2]},
                "system_metrics": {
                    "cpu_usage": {"avg": 12.34},
                    "memory_usage": {"avg": 45.6},
                    "connection_count": {"avg": 3},
                },
            }
        }
    )
    text = view.text
    assert "12.40 : 1" in text
    assert "12.3%" in text and "45.6%" in text
    assert "N/A" not in text


def test_performance_panel_marks_missing_metrics_explicitly():
    renderer = AdminRenderer()
    view = renderer.render_db_performance_monitor({"dashboard": {}})
    text = view.text
    assert "未采集" in text
    assert "N/A" not in text


# ---------------------------------------------------------------- 查询分类
@pytest.mark.parametrize(
    "sql,expected",
    [
        ("SELECT * FROM forward_rules", "read"),
        ("  select 1", "read"),
        ("INSERT INTO task_queue (id) VALUES (1)", "write"),
        ("update forward_rules set enable_rule=1", "write"),
        ("DELETE FROM rule_logs", "write"),
        ("PRAGMA journal_mode=WAL", "write"),
        ("", "read"),
    ],
)
def test_classify_sql(sql, expected):
    assert QueryProfiler.classify_sql(sql) == expected


def test_rw_ratio_counts_records():
    profiler = QueryProfiler()
    for _ in range(8):
        profiler.record_query("SELECT 1", 0.001)
    for _ in range(2):
        profiler.record_query("INSERT INTO t VALUES (1)", 0.002)

    assert profiler.read_count == 8
    assert profiler.write_count == 2
    assert profiler.get_rw_ratio() == "4.00 : 1"


def test_rw_ratio_states_read_only_explicitly():
    profiler = QueryProfiler()
    profiler.record_query("SELECT 1", 0.001)
    assert "只读" in profiler.get_rw_ratio()


def test_rw_ratio_states_no_data_explicitly():
    profiler = QueryProfiler()
    assert "未采集" in profiler.get_rw_ratio()


# ---------------------------------------------------------------- 假 0 也是黑箱
def test_metric_helper_reports_missing_field():
    text = AdminRenderer._m({}, "cpu_percent", source_name="system_resources")
    assert text == "未采集（system_resources.cpu_percent 缺失）"


def test_metric_helper_formats_real_value():
    assert AdminRenderer._m({"cpu_percent": 12.34}, "cpu_percent", unit="%", digits=1) == "12.3%"
    assert AdminRenderer._m({"n": 5}, "n") == "5"


def test_metric_helper_reports_garbage_when_numeric_expected():
    """要数字时给了垃圾才报读取失败；纯文本字段应当原样返回。"""
    assert "读取失败" in AdminRenderer._m({"x": "abc"}, "x", unit="%")


def test_metric_helper_passes_text_through():
    """线上 bug：最热门类型显示成「读取失败: 'text'」—— 因为把字符串当数字强转了。"""
    assert AdminRenderer._m({"type": "text"}, "type", source_name="top_type") == "text"


def test_top_type_renders_text_not_error():
    view = AdminRenderer().render_analytics_hub(
        {"overview": {"trend": {"text": "稳步增长", "percentage": 43.5}},
         "top_type": {"type": "text", "count": 466, "percentage": 29.7}}
    )
    assert "最热门类型: text (466次)" in view.text
    assert "读取失败" not in view.text


def test_performance_panel_reports_no_samples_instead_of_zero():
    view = AdminRenderer().render_db_performance_monitor(
        {"dashboard": {"query_metrics": {}, "system_metrics": {"sample_count": 0}}}
    )
    assert "尚无样本" in view.text
    assert "0.0%" not in view.text


def test_performance_panel_shows_live_resources():
    view = AdminRenderer().render_db_performance_monitor(
        {"dashboard": {
            "query_metrics": {"slow_queries": [], "reads": 3, "writes": 1, "rw_ratio": "3.00 : 1"},
            "system_metrics": {"sample_count": 12, "cpu_usage": {"avg": 20.0},
                               "memory_usage": {"avg": 60.0}, "connection_count": {"avg": 2},
                               "database_size": {"current": 1048576}},
            "live_resources": {"cpu_percent": 24.1, "memory_percent": 69.4, "uptime_hours": 3.2},
        }}
    )
    assert "进程 CPU: 24.1%" in view.text
    assert "监控采样: 12 个/1h" in view.text
    assert "数据库体积: 1.0 MB" in view.text
    assert "暂无数据" not in view.text


def test_analysis_panel_does_not_fake_zero():
    """缺指标时必须说缺什么，不能显示 0.0%（看起来像真数据）。"""
    view = AdminRenderer().render_performance_analysis({})
    assert "未采集" in view.text
    assert "0.0%" not in view.text
    assert "N/A" not in view.text


def test_analysis_hub_does_not_fake_zero():
    view = AdminRenderer().render_analytics_hub({"overview": {}, "top_type": {}})
    assert "未采集" in view.text
    assert "N/A" not in view.text
    assert "Unknown" not in view.text


# ---------------------------------------------------------------- 自愈式采样
@pytest.mark.asyncio
async def test_sample_now_appends_one_point():
    """面板打开时若历史为空，必须能立刻采到一个点。"""
    from repositories.db_monitor import DatabaseMonitor

    monitor = DatabaseMonitor()
    assert monitor.get_metrics_summary() == {}

    point = monitor.sample_now()

    assert point is not None
    summary = monitor.get_metrics_summary()
    assert summary.get("sample_count") == 1
    assert "cpu_usage" in summary and "connection_count" in summary


def test_start_database_monitoring_is_idempotent():
    """重复调用不该起第二个后台任务（面板兜底启动靠这个前提）。"""
    import asyncio

    from repositories import db_monitor as dbm

    async def scenario():
        await dbm.start_database_monitoring()
        first = dbm._monitoring_task
        await dbm.start_database_monitoring()
        second = dbm._monitoring_task
        await dbm.stop_database_monitoring()
        return first, second

    first, second = asyncio.new_event_loop().run_until_complete(scenario())
    assert first is second
