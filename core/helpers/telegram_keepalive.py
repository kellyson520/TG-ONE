"""Telegram 连接的保活包：把 Telethon 自带的 keepalive 换成 ping_delay_disconnect。

背景（线上实测，2.5MB app.log / 13 天）：

    1269 条 [WARNING][telethon.network.connection.connection]
    Server closed the connection: 0 bytes read on a total of 8 expected bytes

时间戳间隔恒为 90.002 s，且每条之间没有任何业务日志——就是空闲 90 秒被 Telegram 端
掐断、Telethon 静默重连、90 秒后再被掐断的循环。重连窗口里所有 API 调用都失败，队列里
的任务被重排（`task_rescheduled`），实机上表现为「机器人偶尔不回 / 转发偶发延迟」。

根因：Telethon 的 `MTProtoSender._keepalive_ping()` 发的是 `PingRequest`
(ping#7abe77ec)，服务端不会因为普通 ping 重置空闲断开计时；协议里真正用来告诉服务端
「我还在，disconnect_delay 秒内别断」的是 `PingDelayDisconnectRequest`
(ping_delay_disconnect#a920bd7a)。

这里只替换发出的请求类型，断线判定的簿记（`_ping` / `_start_reconnect`）完全沿用
Telethon 原实现，避免自己再造一套状态机。
"""
import logging

logger = logging.getLogger(__name__)


def install_keepalive_ping(client, disconnect_delay: int = 120) -> bool:
    """让 `client` 的 keepalive 改发 ping_delay_disconnect。

    幂等；返回 True 表示已装上（或本来就装着）。幂等判断放在 sender 上，
    重连换不掉它，但进程重启会重装一次——两次都不出错。

    disconnect_delay 默认 120：`_keepalive_loop` 名义 60s 一轮，循环体里还串着
    状态落盘，75 只剩 15s 余量，卡一次就又断。
    """
    sender = getattr(client, "_sender", None)
    if sender is None:
        logger.warning("[Keepalive] 客户端没有 _sender，跳过 ping_delay_disconnect 替换")
        return False
    if getattr(sender, "_keepalive_ping_is_delay", False):
        return True

    try:
        from telethon.tl.functions import PingDelayDisconnectRequest
    except Exception as e:  # 版本不支持就保持 Telethon 原样，别把启动带崩
        logger.warning("[Keepalive] 当前 Telethon 没有 PingDelayDisconnectRequest，保持原样: %s", e)
        return False

    def _keepalive_ping(rnd_id):
        # 与 MTProtoSender._keepalive_ping 同构，只有请求类型不同。
        if sender._ping is None:
            sender._ping = rnd_id
            sender.send(PingDelayDisconnectRequest(rnd_id, disconnect_delay))
        else:
            sender._start_reconnect(None)

    sender._keepalive_ping = _keepalive_ping
    sender._keepalive_ping_is_delay = True
    logger.info("[Keepalive] keepalive 已切换为 ping_delay_disconnect(disconnect_delay=%ss)", disconnect_delay)
    return True
