"""主库引擎建池顺序：PRAGMA 监听器必须先注册，再借第一条连接。

否则那条预热连接会带着 SQLite 默认档位（cache 2MB / mmap 0 / temp DEFAULT）回到连接池，
之后被谁复用谁就按默认档位跑 —— 线上 `/healthz` 的 pragma 探针抓到过这个
（探针报 `cache_mb: 2.0, mmap_mb: 0.0, temp_store: DEFAULT`）。

断言源码顺序而不是运行时行为：测试环境的 conftest 会把 create_engine 换成共享内存库，
运行时断言在不同环境下不可靠（这条教训已经踩过一次）。
"""
import pathlib

SQLITE_CONFIG_CALL = "setup_sqlite_performance(_engine)"
FIRST_CONNECT = "with _engine.connect() as conn:"


def _get_engine_source() -> str:
    path = pathlib.Path(__file__).resolve().parents[3] / "core" / "db_factory.py"
    assert path.exists(), f"找不到 {path}"
    source = path.read_text(encoding="utf-8")
    start = source.index("def get_engine(cls)")
    end = source.index("def get_async_engine", start)
    return source[start:end]


class TestPragmaOrder:
    def test_setup_runs_before_first_connect(self):
        body = _get_engine_source()
        assert SQLITE_CONFIG_CALL in body, "get_engine 里没注册 PRAGMA 监听器"
        assert FIRST_CONNECT in body, "get_engine 结构变了，请同步更新本测试"
        assert body.index(SQLITE_CONFIG_CALL) < body.index(FIRST_CONNECT), (
            "顺序反了：先借连接、后注册 PRAGMA 监听器，"
            "那条预热连接会带着默认档位（2MB cache / 0 mmap）回到池里"
        )

    def test_hotword_engine_registers_pragma_before_use(self):
        """热词引擎同理：setup 必须在返回引擎之前调用"""
        path = pathlib.Path(__file__).resolve().parents[3] / "core" / "db_factory.py"
        source = path.read_text(encoding="utf-8")
        start = source.index("def get_hotword_async_engine")
        body = source[start:start + 1200]
        assert "setup_sqlite_performance(cls._hot_async_engine)" in body
        assert body.index("setup_sqlite_performance(cls._hot_async_engine)") < body.index("return cls._hot_async_engine")
