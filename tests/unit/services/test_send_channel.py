"""发送通道抽象层的单元测试。

这一层的存在理由：未来的大业务要靠「加通道」扩容（第二个账号 / bot），而不是改发送逻辑。
所以这些用例守的是三条不变量，而不是某个功能点：

  1. 默认模式（user_only）零行为变化 —— pick_channel 恒 user、scope 恒等；
  2. 决策稳定 —— 同一个 (rule, 单元) 永远得到同一个通道（重试不会换号重发）；
  3. 隔离 —— bot 通道的限流键与 user 通道互不相干。
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from services import send_channel as sc


class _S:
    """最小 settings 替身。"""

    def __init__(self, **kw):
        self.SEND_CHANNEL_MODE = kw.get("mode", "user_only")
        self.SEND_CHANNEL_SPLIT_WEIGHTS = kw.get("weights", "2:3")
        self.SEND_CHANNEL_BOT_SOURCES = kw.get("sources", "")
        self.SEND_CHANNEL_FAILOVER = kw.get("failover", False)


@pytest.fixture(autouse=True)
def _clean():
    sc.send_channels.reset()
    yield
    sc.send_channels.reset()


def _register_bot(weight=3, sources=()):
    sc.send_channels.register(
        sc.SendChannel(name="bot", client=object(), weight=weight, sources=frozenset(sources))
    )


# ---------------------------------------------------------------- 不变量 1
def test_default_mode_is_user_only_zero_change():
    with patch.object(sc, "_settings", return_value=_S()):
        assert sc.channel_mode() == sc.MODE_USER_ONLY
        for key in (("k",), ("x", "msg", 1), ("a", "b")):
            assert sc.pick_channel(7, key, source_chat_id=123) == sc.CHANNEL_USER
        assert sc.scope("user", "-100123") == "-100123"
        assert sc.scope("", "abc") == "abc"
        assert sc.random_id_tag("user") == ""


def test_user_scope_is_identity_for_every_key():
    """user 通道的键必须与历史实现逐字相同，否则老限流状态全部失效。"""
    for key in ("-1001234567890", "1->2", "nosource->-100", "any:weird|key"):
        assert sc.scope(sc.CHANNEL_USER, key) == key


# ---------------------------------------------------------------- 不变量 2
def test_pick_is_stable_across_calls():
    with patch.object(sc, "_settings", return_value=_S(mode="split")):
        _register_bot()
        picks = {sc.pick_channel(6, ("-1001", "msg", 42), source_chat_id=-1001) for _ in range(50)}
        assert len(picks) == 1, "同一 (rule, 单元) 必须恒等，否则重试会换账号重发"


def test_split_respects_weights():
    with patch.object(sc, "_settings", return_value=_S(mode="split", weights="2:3")):
        _register_bot()
        total = 2000
        bot = sum(
            1
            for i in range(total)
            if sc.pick_channel(6, ("-1001", "msg", i), source_chat_id=-1001) == "bot"
        )
        ratio = bot / total
        assert 0.55 <= ratio <= 0.65, f"2:3 应约 60% 走 bot，实测 {ratio:.2%}"


def test_zero_bot_weight_falls_back_to_user():
    with patch.object(sc, "_settings", return_value=_S(mode="split", weights="5:0")):
        _register_bot()
        assert sc.pick_channel(6, ("-1001", "msg", 1), source_chat_id=-1001) == sc.CHANNEL_USER


def test_sticky_channel_never_changes():
    """一旦 ctx 上落了通道，即使权重换了也必须沿用 —— 否则重试就变成第二次发送。"""
    with patch.object(sc, "_settings", return_value=_S(mode="split", weights="2:3")):
        _register_bot()
        assert sc.pick_channel(6, ("-1001", "msg", 1), source_chat_id=-1001, sticky="bot") == "bot"
        assert sc.pick_channel(6, ("-1001", "msg", 1), source_chat_id=-1001, sticky="user") == "user"


# ---------------------------------------------------------------- 白名单
def test_bot_sources_whitelist_blocks_other_sources():
    with patch.object(sc, "_settings", return_value=_S(mode="split", sources="-1001")):
        _register_bot()
        for i in range(50):
            assert sc.pick_channel(6, ("-9999", "msg", i), source_chat_id=-9999) == sc.CHANNEL_USER


def test_channel_level_source_restriction():
    """通道自身声明的 sources 也要生效（双重保险）。"""
    with patch.object(sc, "_settings", return_value=_S(mode="split")):
        _register_bot(sources=("-1001",))
        assert sc.pick_channel(6, ("-1001", "msg", 1), source_chat_id=-1001) in ("user", "bot")
        for i in range(30):
            assert sc.pick_channel(6, ("-2002", "msg", i), source_chat_id=-2002) == sc.CHANNEL_USER


# ---------------------------------------------------------------- 未注册通道
def test_no_bot_channel_means_user_even_in_split_mode():
    with patch.object(sc, "_settings", return_value=_S(mode="split")):
        assert sc.pick_channel(6, ("-1001", "msg", 1), source_chat_id=-1001) == sc.CHANNEL_USER
        assert sc.is_enabled() is False


# ---------------------------------------------------------------- 不变量 3
def test_scope_isolation_per_channel():
    assert sc.scope("bot", "-100") != sc.scope("user", "-100")
    assert sc.scope("bot", "1->2") == "bot|1->2"


def test_weights_parser_tolerates_garbage():
    with patch.object(sc, "_settings", return_value=_S(weights="拆吧")):
        assert sc.split_weights() == (2, 3)
    with patch.object(sc, "_settings", return_value=_S(weights="1：4")):
        assert sc.split_weights() == (1, 4)


# ---------------------------------------------------------------- 记分
def test_counters_track_per_channel():
    sc.send_channels.note("user", True)
    sc.send_channels.note("bot", False)
    snap = sc.send_channels.snapshot()
    assert snap["user"] == {"ok": 1, "error": 0}
    assert snap["bot"] == {"ok": 0, "error": 1}


def test_client_for_user_falls_back_to_ctx_client():
    """user 通道必须回落到 ctx 自带的 client —— 这是「零行为变化」的落点。"""
    ctx = SimpleNamespace(client="ctx-client")
    assert sc.client_for("user", ctx) == "ctx-client"
    sc.send_channels.register(sc.SendChannel(name="bot", client="bot-client", weight=1))
    assert sc.client_for("bot", ctx) == "bot-client"


# ---------------------------------------------------------------- 多账号（N 通道）
def test_third_channel_is_used_automatically():
    """未来加第二个 user 账号：注册即生效，不用改 pick 逻辑。"""
    with patch.object(sc, "_settings", return_value=_S(mode="split", weights="1:1")):
        _register_bot(weight=1)
        sc.send_channels.register(sc.SendChannel(name="user2", client=object(), weight=2))
        seen = {
            sc.pick_channel(6, ("-1001", "msg", i), source_chat_id=-1001)
            for i in range(400)
        }
    assert seen == {"user", "bot", "user2"}, f"三通道都应被用到，实际 {seen}"


def test_n_channel_distribution_follows_weights():
    with patch.object(sc, "_settings", return_value=_S(mode="split", weights="1:0")):
        _register_bot(weight=1)
        sc.send_channels.register(sc.SendChannel(name="user2", client=object(), weight=3))
        counts = {}
        for i in range(2000):
            ch = sc.pick_channel(6, ("-1001", "msg", i), source_chat_id=-1001)
            counts[ch] = counts.get(ch, 0) + 1
    total = sum(counts.values())
    # user:1 user2:3 bot:1 → 20% / 60% / 20%
    assert abs(counts.get("user2", 0) / total - 0.6) < 0.05, counts
    assert abs(counts.get("user", 0) / total - 0.2) < 0.05, counts


def test_candidate_order_is_deterministic_regardless_of_registration_order():
    """同 key 必须落同桶：注册顺序不能影响结果。"""
    with patch.object(sc, "_settings", return_value=_S(mode="split", weights="1:1")):
        _register_bot(weight=2)
        sc.send_channels.register(sc.SendChannel(name="user2", client=object(), weight=2))
        first = [sc.pick_channel(9, ("-7", "msg", i), source_chat_id=-7) for i in range(40)]

    sc.send_channels.reset()
    with patch.object(sc, "_settings", return_value=_S(mode="split", weights="1:1")):
        sc.send_channels.register(sc.SendChannel(name="user2", client=object(), weight=2))
        _register_bot(weight=2)
        second = [sc.pick_channel(9, ("-7", "msg", i), source_chat_id=-7) for i in range(40)]

    assert first == second, "注册顺序影响了分流结果 —— 说明候选排序不稳定"
