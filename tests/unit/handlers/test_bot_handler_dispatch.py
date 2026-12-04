"""bot 命令分发表的回归测试。

线上真实报错（/hot）：

    File "handlers/bot_handler.py", line 153, in <lambda>
        "hot": lambda: handle_hotword_command(event, message.text),
    NameError: name 'message' is not defined

根因：_build_command_handlers 的局部作用域里没有 message，三个别名却闭包引用了
`message.text` —— 只要用户敲 /hot、/hotword、/hw 就必炸。而 handle_hotword_command
要的是**原始命令文本**（它自己剥 "/hot xxx" 的参数），所以正确的做法是把 text 显式传进
分发表构建函数。

这里有两层防护：
1. 点名断言三个别名把原始文本原样传下去；
2. 全量扫描 —— 遍历分发里每一个别名都调用一次，任何一个别名引用了不存在的名字
   都会当场 NameError。以后再加别名忘了传参，这个用例会先炸。
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from handlers import bot_handler as bh


def _fake_event(text="/hot"):
    event = MagicMock()
    event.message = MagicMock()
    event.message.text = text
    event.respond = AsyncMock()
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["hot", "hotword", "hw"])
async def test_hotword_aliases_forward_raw_text(alias):
    """/hot、/hotword、/hw 必须把原始文本（含参数）传给 handle_hotword_command。"""
    event = _fake_event("/hot day")
    handlers = bh._build_command_handlers(event, MagicMock(), ["/hot", "day"], "hot", "/hot day")

    with patch.object(bh, "handle_hotword_command", AsyncMock()) as fake:
        await handlers[alias]()

    fake.assert_awaited_once_with(event, "/hot day")


@pytest.mark.asyncio
async def test_every_alias_is_callable_without_name_error():
    """全量扫描：分发表里每个别名都要能被调用，不允许 NameError。"""
    event = _fake_event("/list_keyword")
    handlers = bh._build_command_handlers(
        event, MagicMock(), ["/list_keyword"], "list_keyword", "/list_keyword"
    )

    patch_map = {
        name: patch.object(bh, name, AsyncMock())
        for name in dir(bh)
        if name.startswith("handle_") and callable(getattr(bh, name, None))
    }
    for p in patch_map.values():
        p.start()

    broken = []
    try:
        for alias, handler in handlers.items():
            try:
                await handler()
            except NameError as e:          # 正是线上那类错误
                broken.append("%s -> %s" % (alias, e))
            except Exception:
                pass                        # 别的错（参数不匹配/网络 mock 缺失）不归本用例管
    finally:
        for p in patch_map.values():
            p.stop()

    assert not broken, "这些命令别名引用了不存在的名字: %s" % broken


@pytest.mark.asyncio
async def test_handle_command_passes_text_to_dispatcher():
    """接线检查：handle_command 必须把 message.text 传给分发表构建函数。"""
    event = _fake_event("/hot day")
    ctx = {"message": event.message, "user_id": 1, "chat_id": 2, "bot_user_id": 3}

    with patch.object(bh, "_resolve_command_context", AsyncMock(return_value=ctx)), \
         patch.object(bh, "_handle_non_command_input", AsyncMock(return_value=False)), \
         patch.object(bh, "_build_command_handlers", MagicMock(return_value={})) as build, \
         patch.object(bh, "is_admin", AsyncMock(return_value=True), create=True):
        await bh.handle_command(MagicMock(), event)

    assert build.call_count == 1
    args, kwargs = build.call_args
    assert args[4] == "/hot day", "第 5 个参数必须是原始消息文本"
