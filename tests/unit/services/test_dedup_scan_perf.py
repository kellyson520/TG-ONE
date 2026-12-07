"""去重扫描（/dedup_scan）的性能与输出回归测试。

覆盖三件事：
1. SimHash 64 位快路径必须与逐位累加的参考实现逐字节一致（指纹进库、进 bloom，
   算法一旦漂移就是静默的去重失效）。
2. scan_duplicate_messages 的分组语义：只记录「首次之后」的重复 id。
3. 扫描报告在大结果集下不再撞 Telegram 4096 字上限。
"""
import hashlib
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.algorithms.simhash import SimHash, compute_simhash
from services.session_service import SessionService


# --------------------------------------------------------------------------- 1
def _reference_simhash(text: str, f: int = 64) -> int:
    """优化前的逐位实现，作为等价性基准（不做任何缓存/打包）。"""
    if not text:
        return 0
    import re

    cleaned = re.sub(r"[^\w\s]", "", text.lower())
    tokens = cleaned.split()
    features = {}
    for token in tokens:
        features[token] = features.get(token, 0) + 1
    for i in range(len(tokens) - 1):
        gram = " ".join(tokens[i:i + 2])
        features[gram] = features.get(gram, 0) + 1

    v = [0] * f
    for feature, weight in features.items():
        digest = hashlib.md5(feature.encode("utf-8")).digest()
        h = int(digest.hex(), 16) & ((1 << f) - 1)
        for i in range(f):
            v[i] += weight if (h >> i) & 1 else -weight

    fingerprint = 0
    for i in range(f):
        if v[i] > 0:
            fingerprint |= 1 << i
    return fingerprint


CORPUS = [
    "",
    " ",
    "今晚八点老地方见 记得带上东西",
    "限时秒杀 全场五折 点击链接 https://example.com/a 立即抢购",
    "hello world this is a mixed message with 中文 and 123 numbers",
    "转发抽奖 关注我 免费领取 三个名额 先到先得 私信我",
    "!!!。。。@@@",
    "a",
    "重复重复重复重复重复",
    "这是很长的一段文本 " * 20,
]


def test_simhash_fast_path_matches_reference():
    for text in CORPUS:
        assert compute_simhash(text) == _reference_simhash(text), "指纹漂移: %r" % text[:40]


def test_simhash_other_widths_match_reference():
    for f in (16, 32, 128):
        sh = SimHash(f)
        for text in CORPUS:
            assert sh.build_fingerprint(text) == _reference_simhash(text, f), "f=%d %r" % (f, text[:40])


def test_simhash_is_stable_across_repeated_calls():
    """走缓存后重复调用必须给出同一个值（缓存不能改语义）。"""
    text = "今晚八点老地方见"
    first = compute_simhash(text)
    for _ in range(50):
        assert compute_simhash(text) == first


# --------------------------------------------------------------------------- 2
@pytest.fixture
def session_service():
    SessionService._instance = None
    service = SessionService()
    service.user_sessions = {}
    return service


def _photo_msg(msg_id, photo_id, date):
    msg = MagicMock()
    msg.id = msg_id
    msg.date = date
    msg.message = ""
    msg.text = ""
    photo = MagicMock()
    photo.id = photo_id
    msg.photo = photo
    msg.document = None
    msg.video = None
    return msg


@pytest.mark.asyncio
async def test_scan_records_only_repeats(session_service):
    chat_id = 12345
    event = MagicMock()
    event.chat_id = chat_id
    event.sender_id = 999

    msgs = [
        _photo_msg(101, 555, datetime(2026, 1, 1, tzinfo=timezone.utc)),
        _photo_msg(102, 555, datetime(2026, 1, 2, tzinfo=timezone.utc)),
        _photo_msg(103, 555, datetime(2026, 1, 3, tzinfo=timezone.utc)),
        _photo_msg(104, 777, datetime(2026, 1, 4, tzinfo=timezone.utc)),
    ]

    async def fake_iter(*args, **kwargs):
        for m in msgs:
            yield m

    with patch("services.session_dedup.container") as mock_container:
        mock_container.user_client.iter_messages = fake_iter
        duplicates = await session_service.scan_duplicate_messages(event)

    assert len(duplicates) == 1
    only_group = next(iter(duplicates.values()))
    assert only_group == [102, 103], "首次出现的那条不能被记进删除列表"


# --------------------------------------------------------------------------- 3
@pytest.mark.asyncio
async def test_dedup_scan_report_never_exceeds_telegram_limit():
    from handlers.commands import system_commands

    groups = {"sig%03d" % i: [1, 2, 3] for i in range(200)}
    edited = {}

    msg = MagicMock()
    msg.edit = AsyncMock(side_effect=lambda text, **kw: edited.setdefault("text", text))
    event = MagicMock()
    event.respond = AsyncMock(return_value=msg)
    event.chat_id = 1

    fake_manager = MagicMock()
    fake_manager.scan_duplicate_messages = AsyncMock(return_value=groups)

    with patch("services.session_service.session_manager", fake_manager):
        await system_commands.handle_dedup_scan_command(event, None)

    text = edited["text"]
    assert len(text) <= 4096, "超过 Telegram 单条消息上限: %d" % len(text)
    # 30 组明细 + 一行「另有 N 组」
    assert text.count("- `") == 30
    assert "另有 170 组未列出" in text
    assert "合计 600 条重复，共 200 组" in text
