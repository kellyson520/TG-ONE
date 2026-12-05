"""发送通道抽象层 —— 为「未来多通道 / 多账号」铺路。

背景（为什么要有这一层）
------------------------
当前所有发送都直接调 `ctx.client`，限流键也只用 `target_chat_id`。这带来两个天花板：

1. **容量天花板**：一个 user session 对同一个 chat 的 flood 上限是硬的（实测 20~25 条/分）。
   想再往上只有加第二条通道（第二个账号 / bot），但现有代码里通道这个概念根本不存在，
   加通道要动 sender 的每一条发送路径 —— 那是把业务代码和通道绑定，改一次痛一次。

2. **隔离天花板**：限流键不带通道维度。一旦出现两条通道，A 通道吃到的 FloodWait 会把
   B 通道一起冻住（`_done_wait_until` 共用一份 key），吞吐不升反降。

所以这一层的职责就是：把「用哪条通道发」变成**一个可插拔的决策**，让未来加通道只是
注册一个 `SendChannel`，而不是改发送逻辑。

设计要点
--------
* **默认零行为变化**：`SEND_CHANNEL_MODE=user_only`（默认）时 `pick_channel()` 恒返回
  `user`，`scope("user", key)` 原样返回 → 与没有这层之前字节级一致。
* **决策单位是「单元」（相册或单条），不是 ctx**：相册必须整组走同一条通道，否则会
  被拆成两条消息 / 顺序错乱。
* **稳定哈希而非轮转**：轮转在重试（retry_manager / worker requeue）重入时会推进计数器，
  同一条消息第二次就换通道了 —— 而 Telegram 的 random_id 去重是**按账号隔离**的，
  跨账号拦不住 → 同一条消息落两份。稳定哈希对同一 (rule, 单元) 恒等，重试不迁移。
* **粘性优先**：`ctx.metadata['send_channel']` 一旦写入就不再改变，重启/重排队也走同一条。

用法
----
    from services.send_channel import send_channels, pick_channel, scope, client_for

    send_channels.register(SendChannel(name="bot", client=bot_client, weight=3,
                                       sources={"-1001234567890"}))
    ch = pick_channel(rule.id, unit_key, source_chat_id)
    client = client_for(ch, ctx)          # user 通道回落到 ctx.client（零行为变化）
    key = scope(ch, str(target_id))       # 限流键按通道隔离
"""
from __future__ import annotations

import hashlib
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set

logger = logging.getLogger(__name__)

CHANNEL_USER = "user"
CHANNEL_BOT = "bot"

MODE_USER_ONLY = "user_only"
MODE_SPLIT = "split"
MODE_BOT_ONLY = "bot_only"
VALID_MODES = (MODE_USER_ONLY, MODE_SPLIT, MODE_BOT_ONLY)


@dataclass
class SendChannel:
    """一条可发送通道。"""

    name: str
    client: Any
    weight: int = 1
    caps: frozenset = frozenset({"forward", "copy"})
    # 允许本条通道负责的源 chat_id；空集合 = 不限（由 pick_channel 的白名单再收紧）
    sources: frozenset = frozenset()

    def supports(self, mode: str) -> bool:
        return mode in self.caps

    def allows_source(self, source_chat_id: Optional[int]) -> bool:
        if not self.sources:
            return True
        if source_chat_id is None:
            return False
        return str(source_chat_id) in self.sources


class ChannelRegistry:
    """进程内通道注册表（线程安全，注册发生在启动期）。"""

    def __init__(self) -> None:
        self._channels: Dict[str, SendChannel] = {}
        self._lock = threading.Lock()
        self._counters: Dict[str, Dict[str, int]] = {}

    # -- 注册 ---------------------------------------------------------
    def register(self, channel: SendChannel) -> None:
        with self._lock:
            self._channels[channel.name] = channel
        self._counters.setdefault(channel.name, {"ok": 0, "error": 0})

    def unregister(self, name: str) -> None:
        with self._lock:
            self._channels.pop(name, None)

    def reset(self) -> None:
        """仅用于测试 / 热重载。"""
        with self._lock:
            self._channels.clear()
            self._counters.clear()

    # -- 查询 ---------------------------------------------------------
    def has(self, name: str) -> bool:
        return name in self._channels

    def get(self, name: str) -> Optional[SendChannel]:
        return self._channels.get(name)

    def client(self, name: str) -> Any:
        ch = self._channels.get(name)
        if ch is None:
            raise KeyError(f"发送通道未注册: {name}")
        return ch.client

    def weight(self, name: str) -> int:
        ch = self._channels.get(name)
        return max(0, int(ch.weight)) if ch else 0

    def names(self) -> List[str]:
        return list(self._channels)

    def is_multi(self) -> bool:
        """是否真的有多条可发送通道（只有 user 时等于没开）。"""
        return len([n for n in self._channels if n != CHANNEL_USER]) > 0

    def describe(self) -> str:
        if not self._channels:
            return "channels=none"
        return "channels=" + ",".join(
            f"{n}(w={self._channels[n].weight})" for n in sorted(self._channels)
        )

    # -- 观测 ---------------------------------------------------------
    def note(self, channel: str, ok: bool) -> None:
        c = self._counters.setdefault(channel, {"ok": 0, "error": 0})
        c["ok" if ok else "error"] += 1

    def snapshot(self) -> Dict[str, Dict[str, int]]:
        return {k: dict(v) for k, v in self._counters.items()}


send_channels = ChannelRegistry()


# ----------------------------------------------------------------------
# 配置读取（延迟 import，避免 config ↔ service 循环依赖）
# ----------------------------------------------------------------------
def _settings() -> Any:
    from core.config import settings
    return settings


def _get(name: str, default: Any) -> Any:
    try:
        value = getattr(_settings(), name, default)
    except Exception:  # pragma: no cover - 配置不可用时按默认走
        return default
    return default if value is None else value


def channel_mode() -> str:
    mode = str(_get("SEND_CHANNEL_MODE", MODE_USER_ONLY) or MODE_USER_ONLY).strip().lower()
    return mode if mode in VALID_MODES else MODE_USER_ONLY


def split_weights() -> tuple:
    """解析 'user:bot' 权重，如 '2:3'。非法值回落到 (2, 3)。"""
    raw = str(_get("SEND_CHANNEL_SPLIT_WEIGHTS", "2:3") or "2:3")
    try:
        left, right = raw.replace("：", ":").split(":", 1)
        wu, wb = int(left), int(right)
        if wu < 0 or wb < 0:
            raise ValueError
        return wu, wb
    except Exception:
        logger.warning("SEND_CHANNEL_SPLIT_WEIGHTS 非法(%r)，回落到 2:3", raw)
        return 2, 3


def bot_source_whitelist() -> Set[str]:
    raw = str(_get("SEND_CHANNEL_BOT_SOURCES", "") or "")
    return {s.strip() for s in raw.split(",") if s.strip()}


def failover_enabled() -> bool:
    return bool(_get("SEND_CHANNEL_FAILOVER", False))


def is_enabled() -> bool:
    """是否启用了多通道（默认 False = 与没有这一层完全一致）。"""
    return channel_mode() != MODE_USER_ONLY and send_channels.is_multi()


# ----------------------------------------------------------------------
# 决策
# ----------------------------------------------------------------------
def _stable_bucket(rule_id: Any, unit_key: Any, modulo: int) -> int:
    key = f"{rule_id}:{unit_key}"
    digest = hashlib.blake2b(key.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") % max(1, modulo)


def pick_channel(
    rule_id: Any,
    unit_key: Any,
    source_chat_id: Optional[int] = None,
    sticky: Optional[str] = None,
) -> str:
    """为「一个发送单元」（相册整体 / 单条消息）选通道。

    Args:
        rule_id: 规则 ID（参与哈希，保证规则之间分布独立）
        unit_key: 单元键（相册取 (chat_id, grouped_id)，单条取 (chat_id, 'msg', msg_id)）
        source_chat_id: 源 chat，用于 bot 白名单过滤（bot 只能转发它看得见的源）
        sticky: ctx 上已记录的通道；一旦写过就不再变（重试 / 重启不动摇）

    Returns:
        "user" 或已注册的其它通道名
    """
    mode = channel_mode()
    if mode == MODE_USER_ONLY:
        return CHANNEL_USER
    if sticky and send_channels.has(sticky):
        return sticky

    has_bot = send_channels.has(CHANNEL_BOT)
    if not has_bot:
        return CHANNEL_USER

    # bot 通道只能处理它看得见的源（频道需 admin、群需成员）
    bot_channel = send_channels.get(CHANNEL_BOT)
    if bot_channel is not None and not bot_channel.allows_source(source_chat_id):
        return CHANNEL_USER
    whitelist = bot_source_whitelist()
    if whitelist and str(source_chat_id) not in whitelist:
        return CHANNEL_USER

    if mode == MODE_BOT_ONLY:
        return CHANNEL_BOT

    candidates = _weighted_candidates(source_chat_id)
    if len(candidates) <= 1:
        return CHANNEL_USER
    total = sum(w for _, w in candidates)
    if total <= 0:
        return CHANNEL_USER
    bucket = _stable_bucket(rule_id, unit_key, total)
    upto = 0
    for name, weight in candidates:
        upto += weight
        if bucket < upto:
            return name
    return candidates[-1][0]


def _weighted_candidates(source_chat_id: Optional[int]) -> list:
    """回答「这个源可以用哪些通道、各占多少权重」。

    顺序固定（user 在前，其余按名字排序）—— 保证同一个 key 在任何进程、任何重启后都
    落进同一个桶。这也是为什么不能用 dict 迭代顺序或注册顺序。
    """
    wu, _ = split_weights()
    candidates = [(CHANNEL_USER, max(0, wu))]
    for name in sorted(send_channels.names()):
        if name == CHANNEL_USER:
            continue
        channel = send_channels.get(name)
        if channel is None or not channel.allows_source(source_chat_id):
            continue
        if name == CHANNEL_BOT:
            whitelist = bot_source_whitelist()
            if whitelist and str(source_chat_id) not in whitelist:
                continue
        weight = max(0, int(channel.weight))
        if weight > 0:
            candidates.append((name, weight))
    return candidates


def scope(channel: str, key: str) -> str:
    """把限流键按通道隔离。

    user 通道**原样返回** —— 这是「默认零行为变化」的关键：没有多通道时，
    所有限流键与历史实现逐字相同。
    """
    if channel in (None, "", CHANNEL_USER):
        return key
    return f"{channel}|{key}"


def client_for(channel: str, ctx: Any) -> Any:
    """取通道对应的 client。

    user 通道回落到 `ctx.client`（每个 ctx 自带它进来时用的 client），
    保证「默认关闭」时与旧代码完全一致。
    """
    if channel in (None, "", CHANNEL_USER):
        return getattr(ctx, "client", None)
    return send_channels.client(channel)


def random_id_tag(channel: str) -> str:
    """random_id 派生用的通道标签。

    user 通道返回空串 —— 老的 random_id 派生式保持原样，历史消息的幂等性不受影响。
    """
    return "" if channel in (None, "", CHANNEL_USER) else str(channel)


def reset_for_tests() -> None:
    send_channels.reset()
