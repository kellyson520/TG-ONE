"""批量转发相关的配置契约测试。

线上 .env 写的是历史键 `FORWARD_ENABLE_BATCH_API`，而代码读的是 `ENABLE_BATCH_FORWARD_API`：
早期 extra='ignore' 把它静默丢弃（凑巧 default=True 才没出事）。这里锁死兼容行为与收敛规则。
"""
import importlib
import os
import sys

import pytest


def _fresh_settings(**env):
    """在干净的 env 上构造 Settings（不吃仓库 .env，避免本地环境污染用例）。"""
    from core.config import Settings

    keys = [
        "ENABLE_BATCH_FORWARD_API", "FORWARD_ENABLE_BATCH_API",
        "SMART_BUFFER_MAX_BATCH", "FORWARD_BATCH_CHUNK_SIZE",
        "HISTORY_BACKPRESSURE_MAX_PENDING", "HISTORY_BACKPRESSURE_CHECK_INTERVAL",
        "HISTORY_BACKPRESSURE_PAUSE_THRESHOLD", "HISTORY_BACKPRESSURE_RESUME_THRESHOLD",
    ]
    backup = {k: os.environ.get(k) for k in keys}
    try:
        for k in keys:
            os.environ.pop(k, None)
        for k, v in env.items():
            os.environ[k] = str(v)
        return Settings(_env_file=None)
    finally:
        for k, v in backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_batch_forward_api_default_true():
    assert _fresh_settings().ENABLE_BATCH_FORWARD_API is True


def test_legacy_key_still_works():
    assert _fresh_settings(FORWARD_ENABLE_BATCH_API="false").ENABLE_BATCH_FORWARD_API is False


def test_canonical_key_works():
    assert _fresh_settings(ENABLE_BATCH_FORWARD_API="false").ENABLE_BATCH_FORWARD_API is False


def test_canonical_key_wins_when_both_present():
    s = _fresh_settings(ENABLE_BATCH_FORWARD_API="false", FORWARD_ENABLE_BATCH_API="true")
    assert s.ENABLE_BATCH_FORWARD_API is False


def test_kwarg_by_field_name_still_accepted():
    from core.config import Settings
    assert Settings(_env_file=None, ENABLE_BATCH_FORWARD_API=False).ENABLE_BATCH_FORWARD_API is False


@pytest.mark.parametrize("value,expected", [("0", 1), ("1000", 100), ("100", 100), ("25", 25)])
def test_smart_buffer_max_batch_clamped(value, expected):
    assert _fresh_settings(SMART_BUFFER_MAX_BATCH=value).SMART_BUFFER_MAX_BATCH == expected


@pytest.mark.parametrize("value,expected", [("0", 1), ("250", 100), ("50", 50)])
def test_chunk_size_clamped(value, expected):
    assert _fresh_settings(FORWARD_BATCH_CHUNK_SIZE=value).FORWARD_BATCH_CHUNK_SIZE == expected


def test_history_backpressure_defaults_match_legacy():
    s = _fresh_settings()
    assert s.HISTORY_BACKPRESSURE_MAX_PENDING == 1000
    assert s.HISTORY_BACKPRESSURE_CHECK_INTERVAL == 100
    assert s.HISTORY_BACKPRESSURE_PAUSE_THRESHOLD == 0.8
    assert s.HISTORY_BACKPRESSURE_RESUME_THRESHOLD == 0.5


def test_history_backpressure_floors():
    s = _fresh_settings(
        HISTORY_BACKPRESSURE_CHECK_INTERVAL="0",
        HISTORY_BACKPRESSURE_MAX_PENDING="-5",
    )
    assert s.HISTORY_BACKPRESSURE_CHECK_INTERVAL == 1
    assert s.HISTORY_BACKPRESSURE_MAX_PENDING == 1


def test_settings_construct_without_env_file():
    from core.config import Settings
    assert Settings(_env_file=None).APP_ENV is not None
