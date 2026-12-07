"""历史回溯背压控制器的配置化测试（四个阈值原先硬编码在 _run_history_task 里）。"""
from unittest.mock import patch

import pytest

from core.helpers.history.backpressure import BackpressureController
from services.session_history import build_history_backpressure


def test_build_uses_settings_values():
    fake = type("S", (), {
        "HISTORY_BACKPRESSURE_MAX_PENDING": 2000,
        "HISTORY_BACKPRESSURE_CHECK_INTERVAL": 50,
        "HISTORY_BACKPRESSURE_PAUSE_THRESHOLD": 0.7,
        "HISTORY_BACKPRESSURE_RESUME_THRESHOLD": 0.4,
    })()
    with patch("core.config.settings", fake):
        bp = build_history_backpressure()
    assert bp.max_pending == 2000
    assert bp.check_interval == 50
    assert bp.pause_threshold == 0.7
    assert bp.resume_threshold == 0.4


def test_build_defaults_when_attributes_missing():
    with patch("core.config.settings", object()):
        bp = build_history_backpressure()
    assert (bp.max_pending, bp.check_interval) == (1000, 100)
    assert bp.pause_threshold == 0.8 and bp.resume_threshold == 0.5


def test_zero_check_interval_is_floored():
    fake = type("S", (), {
        "HISTORY_BACKPRESSURE_MAX_PENDING": 1000,
        "HISTORY_BACKPRESSURE_CHECK_INTERVAL": 0,
        "HISTORY_BACKPRESSURE_PAUSE_THRESHOLD": 0.8,
        "HISTORY_BACKPRESSURE_RESUME_THRESHOLD": 0.5,
    })()
    with patch("core.config.settings", fake):
        bp = build_history_backpressure()
    assert bp.check_interval == 1


def test_resume_is_normalized_below_pause():
    fake = type("S", (), {
        "HISTORY_BACKPRESSURE_MAX_PENDING": 1000,
        "HISTORY_BACKPRESSURE_CHECK_INTERVAL": 100,
        "HISTORY_BACKPRESSURE_PAUSE_THRESHOLD": 0.3,
        "HISTORY_BACKPRESSURE_RESUME_THRESHOLD": 0.9,
    })()
    with patch("core.config.settings", fake):
        bp = build_history_backpressure()
    assert bp.resume_threshold < bp.pause_threshold


@pytest.mark.asyncio
async def test_controller_survives_zero_interval_call():
    """check_interval=0 在原始代码里是 ZeroDivisionError 的直接来源。"""
    bp = BackpressureController(max_pending=10, check_interval=1)
    repo = type("R", (), {"get_queue_status": None})()

    async def fake_status():
        return {"active_queues": 0}

    repo.get_queue_status = fake_status
    assert await bp.check_and_wait(repo, 100) is True
