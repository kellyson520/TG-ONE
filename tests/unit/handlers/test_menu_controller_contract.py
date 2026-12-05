"""策略层 ↔ MenuController 的接口契约测试。

线上事故（2026-12-05）：
    Error in HistoryMenuStrategy handling action 'history_task_list':
    'MenuController' object has no attribute 'show_history_task_list'

用户点「历史任务列表」就炸 —— 策略层调了一个 MenuController 上根本不存在的方法。
共同根因是**没有契约守护**：strategies/*.py 里所有 `mc.xxx()` 调用都是字符串式的动态
调用，改名/漏实现时 Python 只在真实点击的那一刻才报错，单元测试全绿也没用。

这个文件把契约钉死：静态扫描所有 `mc.<name>(`，逐个校验 MenuController 上存在同名方法。
"""
import pathlib
import re
from unittest.mock import AsyncMock, MagicMock

import pytest

from controllers.menu_controller import MenuController

STRATEGY_DIR = pathlib.Path(__file__).resolve().parents[3] / "handlers" / "button" / "strategies"


def _mc_calls():
    """产出 (文件, 行号, 方法名) —— 只抓字面量 `mc.xxx(`。"""
    assert STRATEGY_DIR.is_dir(), f"策略目录不存在: {STRATEGY_DIR}"
    for path in sorted(STRATEGY_DIR.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"\bmc\.([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", text):
            yield path.name, text[: match.start()].count("\n") + 1, match.group(1)


def test_strategy_dir_is_scanned():
    calls = list(_mc_calls())
    assert len(calls) > 50, f"扫描到的 mc.* 调用只有 {len(calls)} 处，路径可能不对"


def test_every_mc_call_exists_on_menu_controller():
    missing = [
        f"{name}:{lineno} -> mc.{method}"
        for name, lineno, method in _mc_calls()
        if not hasattr(MenuController, method)
    ]
    assert not missing, (
        "策略层调用了 MenuController 上不存在的方法（用户在按钮上点一下就会 AttributeError）:\n  "
        + "\n  ".join(missing)
    )


@pytest.mark.asyncio
async def test_show_history_task_list_delegates_to_media_controller():
    """回归用例：这个方法必须真的把 page 透传给 MediaController。"""
    mc = MenuController.__new__(MenuController)  # 跳过 __init__ 的重依赖
    media = MagicMock()
    media.show_history_task_list = AsyncMock()
    mc.container = MagicMock(media_controller=media)

    event = MagicMock()
    await mc.show_history_task_list(event, page=3)

    media.show_history_task_list.assert_awaited_once_with(event, page=3)


@pytest.mark.asyncio
async def test_show_history_task_list_defaults_to_first_page():
    mc = MenuController.__new__(MenuController)
    media = MagicMock()
    media.show_history_task_list = AsyncMock()
    mc.container = MagicMock(media_controller=media)

    await mc.show_history_task_list(MagicMock())

    assert media.show_history_task_list.await_args.kwargs["page"] == 1
