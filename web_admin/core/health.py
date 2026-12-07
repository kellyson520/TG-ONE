"""健康检查用的小工具（刻意不 import app / container，方便单测）。"""
import inspect
import logging

logger = logging.getLogger(__name__)


async def resolve_telegram_status(client) -> str:
    """把 bot 客户端的连接状态翻成 connected / disconnected / unknown。

    不能直接 `await client.is_connected()`：不同 Telethon 版本里它可能是普通方法
    返回 bool（线上就是），`await bool` 会抛
    `TypeError: object bool can't be used in 'await' expression`，被外层 except
    吞掉后健康检查永远报 unknown —— 看起来「机器人状态未知」，其实是这段代码崩了。
    """
    if client is None:
        return "unknown"
    try:
        state = client.is_connected()
        if inspect.isawaitable(state):
            state = await state
        return "connected" if state else "disconnected"
    except Exception as exc:
        logger.debug("查询 Telegram 连接状态失败: %s", exc)
        return "unknown"
