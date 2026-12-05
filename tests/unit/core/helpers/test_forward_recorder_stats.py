"""转发统计并发写入的回归测试。

线上事故（2026-12-05）：
    更新统计失败: [Errno 2] No such file or directory:
      '.../2026-12_stats.json.tmp' -> '.../2026-12_stats.json'

两个转发同时落地时：
1. tmp 文件名固定 → 先完成的 os.replace 把 tmp 移走，后一个 replace 找不到源（本事故）
2. 两线程可能交错写同一个 tmp → JSON 损坏
3. 读-改-写没串行化 → 两个 +1 基于同一份旧数据，后写覆盖前写（lost update）

修复：唯一 tmp 名 + fsync + 每文件线程锁 + 读改写整体在锁内。
"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests._real_modules import ensure_real

# 必须先取回真实模块：同进程里 handlers/conftest.py 会把 core.helpers.forward_recorder
# 换成 MagicMock 且不恢复，那样下面的函数全是 no-op（调用不报错、什么都不做），
# 表现为「单跑全绿、和 handlers 同 worker 跑全红」。
_fr = ensure_real("core.helpers.forward_recorder")
_apply_forward_to_stats = _fr._apply_forward_to_stats
_atomic_write_json = _fr._atomic_write_json
_new_day_stats = _fr._new_day_stats
_update_stats_file = _fr._update_stats_file


def _record(msg_type="text", rule_id=6, user_id=42, size=10, duration=1.5, target=-1001234):
    return {
        "message_info": {
            "type": msg_type,
            "sender_info": {"user_id": user_id},
            "size_bytes": size,
            "duration_seconds": duration,
        },
        "forward_info": {"rule_id": rule_id},
        "chat_info": {"target_chat_id": target},
    }


def test_apply_forward_counts_every_dimension():
    stats = {}
    _apply_forward_to_stats(stats, _record(), "2026-12-05")

    day = stats["2026-12-05"]
    assert day["total_forwards"] == 1
    assert day["types"]["text"] == 1
    assert day["rules"]["6"] == 1
    assert day["chats"]["-1001234"] == 1
    assert day["users"]["42"] == 1
    assert day["total_size_bytes"] == 10
    assert day["total_duration_seconds"] == 1.5


def test_apply_forward_tolerates_missing_optional_fields():
    """sender_info 没有 user_id、forward_info 没有 rule_id 时不应该炸。"""
    rec = _record()
    rec["message_info"]["sender_info"].pop("user_id")
    rec["forward_info"].pop("rule_id")
    rec["message_info"]["size_bytes"] = None  # 线上出现过 None

    stats = {}
    _apply_forward_to_stats(stats, rec, "2026-12-05")

    day = stats["2026-12-05"]
    assert day["total_forwards"] == 1
    assert day["rules"] == {}
    assert day["users"] == {}
    assert day["total_size_bytes"] == 0


def test_apply_forward_repairs_legacy_partial_day_stats():
    """老文件里缺字段的 day_stats 要能自愈，而不是 KeyError。"""
    stats = {"2026-12-05": {"total_forwards": 3}}
    _apply_forward_to_stats(stats, _record(), "2026-12-05")
    day = stats["2026-12-05"]
    assert day["total_forwards"] == 4
    assert day["types"]["text"] == 1


def test_atomic_write_leaves_no_tmp_file(tmp_path):
    target = tmp_path / "2026-12_stats.json"
    _atomic_write_json(target, {"a": 1})

    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1}
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == [], f"留下了临时文件: {leftovers}"


def test_atomic_write_uses_unique_tmp_names(tmp_path, monkeypatch):
    """核心回归：tmp 名必须唯一，否则并发时互相踩（本事故的直接原因）。"""
    target = tmp_path / "2026-12_stats.json"
    names = []
    real_open = open

    def spy_open(path, *args, **kwargs):
        names.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", spy_open)
    _atomic_write_json(target, {"a": 1})
    _atomic_write_json(target, {"a": 2})

    tmp_names = [n for n in names if n.endswith(".tmp")]
    assert len(tmp_names) == 2
    assert tmp_names[0] != tmp_names[1], "两次写入用了同一个 tmp 名 —— 并发时会 FileNotFoundError"


def test_concurrent_updates_do_not_lose_any_increment(tmp_path):
    """32 个并发写入 → total_forwards 必须是 32（旧实现会少算）。"""
    stats_file = tmp_path / "2026-12_stats.json"
    record = _record()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: _update_stats_file(stats_file, record, "2026-12-05"), range(32)))

    data = json.loads(stats_file.read_text(encoding="utf-8"))
    assert data["2026-12-05"]["total_forwards"] == 32


def test_concurrent_updates_never_raise_file_not_found(tmp_path):
    """把线上那个异常原样复现成回归：并发写不许抛 FileNotFoundError。"""
    stats_file = tmp_path / "2026-12_stats.json"
    errors = []

    def worker(i):
        try:
            _update_stats_file(stats_file, _record(msg_type=f"t{i % 3}"), "2026-12-05")
        except Exception as e:  # noqa: BLE001 - 就是要把任何异常抓出来
            errors.append(repr(e))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(24)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == [], f"并发写入抛异常了: {errors[:3]}"
    assert json.loads(stats_file.read_text(encoding="utf-8"))["2026-12-05"]["total_forwards"] == 24


def test_update_handles_corrupted_stats_file(tmp_path):
    """统计文件被写坏时按空统计重来，而不是把转发流程一起带崩。"""
    stats_file = tmp_path / "2026-12_stats.json"
    stats_file.write_text("{ this is not json", encoding="utf-8")

    _update_stats_file(stats_file, _record(), "2026-12-05")

    data = json.loads(stats_file.read_text(encoding="utf-8"))
    assert data["2026-12-05"]["total_forwards"] == 1
