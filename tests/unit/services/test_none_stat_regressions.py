"""两个线上 None 事故的回归测试。

事故 1（CSV 导出）：
    Export logs to CSV failed: unsupported operand type(s) for /: 'NoneType' and 'int'
    f"{log.get('processing_time', 0)/1000:.3f}s"
根因：`dict.get(k, 0)` 只在**键不存在**时给默认值。键存在但值是 None（rule_logs 允许
processing_time 为空）时原样返回 None，除法当场炸，整个导出失败。

事故 2（规则详情）：
    AttributeError: 'NoneType' object has no attribute 'get_by_id'
根因：RuleCRUDService 是模块级单例，依赖由 Container 的 property 懒注入。只要有代码在
Container 首次被访问之前直接 import 那个单例来调用，_rule_repo 就是 None。
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.analytics_service import _as_number, _format_latency_ms
from services.rule.crud import RuleCRUDService


# ---------------------------------------------------------------- 事故 1
@pytest.mark.parametrize(
    "value,expected",
    [
        (None, 0.0),        # ← 线上就是这个
        (0, 0.0),
        (1500, 1500.0),
        ("2700", 2700.0),
        ("", 0.0),
        ("not-a-number", 0.0),
        ({"weird": 1}, 0.0),
    ],
)
def test_as_number_never_raises(value, expected):
    assert _as_number(value) == expected


def test_format_latency_handles_none():
    assert _format_latency_ms(None) == "0.000s"
    assert _format_latency_ms(1234) == "1.234s"
    assert _format_latency_ms("2000") == "2.000s"


def test_bool_is_not_treated_as_missing():
    assert _as_number(True) == 1.0
    assert _as_number(False) == 0.0


# ---------------------------------------------------------------- 事故 2
@pytest.mark.asyncio
async def test_crud_without_injection_resolves_repo_from_container():
    """未注入时（模块级单例被提前使用）必须能从 Container 补齐，而不是 None.get_by_id。"""
    svc = RuleCRUDService()
    assert svc._rule_repo is None

    fake_repo = MagicMock()
    fake_repo.get_by_id = AsyncMock(return_value=None)
    fake_container = MagicMock()
    fake_container.rule_repo = fake_repo
    fake_container.db = MagicMock()

    with patch("core.container.get_container", return_value=fake_container):
        result = await svc.get_rule_detail(1)

    assert svc._rule_repo is fake_repo, "必须补上 repo，否则下一次调用还会炸"
    assert result["success"] is False  # repo 返回 None → 规则不存在（而非 AttributeError）


def test_crud_keeps_injected_repo():
    """两项依赖都齐了就不碰 Container（懒注入只补空的）。"""
    svc = RuleCRUDService()
    injected_repo, injected_db = MagicMock(), MagicMock()
    svc.set_rule_repo(injected_repo)
    svc.set_db(injected_db)
    with patch("core.container.get_container") as getter:
        svc._ensure_deps()
    getter.assert_not_called()
    assert svc._rule_repo is injected_repo


def test_crud_fills_only_the_missing_dependency():
    """只有 repo 齐、db 缺时，只补 db，不覆盖已注入的 repo。"""
    svc = RuleCRUDService()
    injected_repo = MagicMock()
    svc.set_rule_repo(injected_repo)

    fake_container = MagicMock()
    fake_container.db = MagicMock()
    with patch("core.container.get_container", return_value=fake_container):
        svc._ensure_deps()

    assert svc._rule_repo is injected_repo, "已注入的 repo 被覆盖了"
    assert svc._db is fake_container.db


def test_crud_raises_clear_error_when_container_unavailable():
    svc = RuleCRUDService()
    with patch("core.container.get_container", side_effect=RuntimeError("container not ready")):
        with pytest.raises(RuntimeError) as exc:
            svc._ensure_deps()
    assert "无法从 Container 补齐" in str(exc.value)


# ---------------------------------------------------------------- 事故 3
# services.system_service
#     Failed to get DB PRAGMA info: 'NoneType' object has no attribute 'get_session'
# 关联ID 070e1324-669a-4e1a-bc42-d551f1a20295
# 根因同事故 2：SystemService / GuardService 都是模块级单例，set_db() 只注入到
# Container 自己那份实例上；web_admin、handler、admin_controller 直接 import 单例来用，
# _db 就一直是 None（GuardService 更彻底 —— 连 _db 都没初始化过），失败又被
# try/except 接住降级成「假配置」，只剩一行没堆栈的 ERROR。
def _fake_db(pragma_values):
    """构造一个能 async with get_session() 的假 DatabaseManager。"""
    session = MagicMock()
    results = []
    for value in pragma_values:
        res = MagicMock()
        res.scalar = MagicMock(return_value=value)
        results.append(res)
    session.execute = AsyncMock(side_effect=results)

    db = MagicMock()
    ctx = db.get_session.return_value
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return db


@pytest.mark.asyncio
async def test_system_service_pragma_resolves_db_from_container():
    from services.system_service import SystemService

    svc = SystemService()
    assert svc._db is None

    fake_db = _fake_db([2, "wal", 1, 268435456])  # auto_vacuum / journal_mode / synchronous / mmap_size
    fake_container = MagicMock()
    fake_container.db = fake_db

    with patch("core.container.get_container", return_value=fake_container), \
            patch("services.system_service.logger.error") as error:
        info = await svc.get_db_pragma_info()

    error.assert_not_called()
    assert svc._db is fake_db, "必须把 db 补上并缓存，否则下一次调用还会炸"
    assert info["auto_vacuum"] is True
    assert info["wal_mode"] is True
    assert info["sync_mode"] == "NORMAL"
    assert info["mmap_size"] == "256MB"


@pytest.mark.asyncio
async def test_system_service_keeps_injected_db():
    from services.system_service import SystemService

    svc = SystemService()
    injected = _fake_db([0, "delete", 2, 0])
    svc.set_db(injected)

    with patch("core.container.get_container") as getter:
        info = await svc.get_db_pragma_info()

    getter.assert_not_called()
    assert info["wal_mode"] is False
    assert info["auto_vacuum"] is False, "auto_vacuum=0 必须读成 OFF"


@pytest.mark.asyncio
async def test_system_service_reports_wiring_error_not_none_type():
    """容器都拿不到时，日志里必须是「补齐失败」，而不是 NoneType.get_session。"""
    from services.system_service import SystemService

    svc = SystemService()
    with patch("core.container.get_container", side_effect=RuntimeError("container not ready")), \
            patch("services.system_service.logger.error") as error:
        info = await svc.get_db_pragma_info()

    assert info == {"auto_vacuum": False, "wal_mode": False,
                    "sync_mode": "Unknown", "mmap_size": "Unknown"}
    logged = str(error.call_args[0][0])
    assert "补齐" in logged and "NoneType" not in logged


@pytest.mark.asyncio
async def test_guard_service_db_health_without_injection():
    """GuardService 原先连 self._db 都没有，get_db_health() 直接 AttributeError。"""
    from services.system_service import GuardService

    svc = GuardService()
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    db = MagicMock()
    ctx = db.get_session.return_value
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)

    fake_container = MagicMock()
    fake_container.db = db
    with patch("core.container.get_container", return_value=fake_container), \
            patch("services.system_service.logger.error") as error:
        health = await svc.get_db_health()

    error.assert_not_called()
    assert health == {"connected": True, "status": "healthy"}
    assert svc._db is db

