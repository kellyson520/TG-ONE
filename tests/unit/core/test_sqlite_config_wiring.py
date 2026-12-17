"""接线测试：`setup_sqlite_performance` 的监听器真的把 plan 的三条 PRAGMA 设进了新连接。

test_sqlite_plan.py 只验纯函数算术，test_db_factory_pragma_order.py 只是源码字符串比对——
这条缝漏过一次漂移（live 已执行 plan.to_sql()，main 还是写死的 8MB/32MB/FILE），所以这里
起一个真 engine，再读回连接上的 PRAGMA 现值。
"""
import pytest
from sqlalchemy import create_engine, text

from core.helpers.sqlite_config import build_pragma_plan, setup_sqlite_performance

# SQLite 里 PRAGMA temp_store 的数字取值
TEMP_STORE_CODE = {"FILE": 1, "MEMORY": 2}


@pytest.fixture()
def sqlite_engine(tmp_path):
    e = create_engine(f"sqlite:///{tmp_path / 'wiring.db'}")
    setup_sqlite_performance(e)
    try:
        yield e
    finally:
        e.dispose()


def test_new_connection_gets_planned_pragmas(sqlite_engine):
    plan = build_pragma_plan(sqlite_engine)

    with sqlite_engine.connect() as conn:
        assert conn.execute(text("PRAGMA cache_size")).scalar() == -plan.cache_kb
        assert conn.execute(text("PRAGMA mmap_size")).scalar() == plan.mmap_bytes
        assert conn.execute(text("PRAGMA temp_store")).scalar() == TEMP_STORE_CODE[plan.temp_store]
        assert str(conn.execute(text("PRAGMA journal_mode")).scalar()).lower() == "wal"


def test_empty_db_falls_to_floor_values(sqlite_engine):
    """空库（size=0）必须落到下限，别退化成 0 / 2MB。"""
    plan = build_pragma_plan(sqlite_engine)

    assert plan.cache_kb == 8 * 1024
    assert plan.mmap_bytes == 16 * 1024 * 1024
