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
